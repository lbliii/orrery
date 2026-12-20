"""PostgreSQL admission and drain evidence for a trusted serving controller."""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

# Match the public resolve activity evidence contract without importing Redis.
DAY = 86_400
GRACE = 300
RETENTION = 32 * DAY
MAX_WORKERS = 128
_MAX_TIMESTAMP = 253_402_300_799
_WORKER_ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
WorkerInterval = tuple[str, float, float]

_SCHEMA = """
CREATE TABLE IF NOT EXISTS serving_ledger_state (
    singleton BOOLEAN PRIMARY KEY CHECK (singleton),
    reporting_since DOUBLE PRECISION,
    last_now DOUBLE PRECISION NOT NULL DEFAULT 0
);
INSERT INTO serving_ledger_state (singleton) VALUES (TRUE) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS serving_ledger_workers (
    worker_id TEXT PRIMARY KEY,
    epoch DOUBLE PRECISION NOT NULL,
    admitted_at DOUBLE PRECISION NOT NULL,
    observed_through DOUBLE PRECISION NOT NULL,
    ended_at DOUBLE PRECISION,
    uncertain_since DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS serving_ledger_workers_epoch
    ON serving_ledger_workers (epoch, admitted_at);
CREATE INDEX IF NOT EXISTS serving_ledger_workers_ended
    ON serving_ledger_workers (ended_at) WHERE ended_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS serving_ledger_days (
    day BIGINT PRIMARY KEY,
    intervals JSONB NOT NULL
);
"""


class LedgerError(ValueError):
    """The observation cannot be accepted within the controller's authority."""


def _day(at: float) -> int:
    return int(at) // DAY * DAY


def _timestamp(value: float) -> float:
    if (
        type(value) not in (int, float)
        or not 0 <= value <= _MAX_TIMESTAMP
        or not math.isfinite(value)
    ):
        raise LedgerError("expected a finite UTC epoch timestamp")
    return float(value)


def _worker_id(worker: str) -> None:
    if not isinstance(worker, str) or not _WORKER_ID.fullmatch(worker) or worker == "bad":
        raise LedgerError("invalid worker incarnation ID")


class ServingLedger:
    """One reporting authority shared by all controller instances in a schema.

    Report admissions before allowing traffic, use a fresh ID per incarnation
    and report only positively observed intervals. A failed or ambiguous write
    needs controller reconciliation before making further coverage claims.
    Each call uses a separate PostgreSQL transaction. The optional clock is
    for tests; controllers use PostgreSQL's clock.
    """

    def __init__(self, database_url: str, *, clock: Callable[[], float] | None = None) -> None:
        self._database_url = database_url
        self._clock = clock
        self._initialized = False

    @contextmanager
    def _transaction(self) -> Iterator[psycopg.Connection[Any]]:
        with psycopg.connect(self._database_url, connect_timeout=5) as conn:
            # READ COMMITTED reads the winning update after waiting for the row lock.
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            conn.execute("SET LOCAL statement_timeout = '5s'")
            yield conn

    def initialize(self) -> None:
        with self._transaction() as conn:
            conn.execute(
                """SELECT pg_advisory_xact_lock(
                    hashtext('orrery-serving-ledger-v1'), hashtext(current_schema())
                )"""
            )
            conn.execute(_SCHEMA)
        self._initialized = True

    @contextmanager
    def _locked(self) -> Iterator[tuple[psycopg.Connection[Any], float, float | None]]:
        if not self._initialized:
            self.initialize()
        with self._transaction() as conn:
            state = conn.execute(
                "SELECT reporting_since, last_now FROM serving_ledger_state FOR UPDATE"
            ).fetchone()
            if state is None:
                raise LedgerError("serving ledger state is missing")
            epoch, last_now = state
            # Read time after acquiring the lock so a waiter cannot use an expired window.
            raw_now = (
                self._clock()
                if self._clock is not None
                else conn.execute(
                    "SELECT extract(epoch FROM clock_timestamp())::float8"
                ).fetchone()[0]
            )
            now = _timestamp(raw_now)
            if now < last_now:
                raise LedgerError("serving ledger clock moved backward")
            conn.execute("UPDATE serving_ledger_state SET last_now = %s", (now,))
            conn.execute(
                "DELETE FROM serving_ledger_days WHERE day <= %s", (now - RETENTION - DAY,)
            )
            conn.execute(
                "DELETE FROM serving_ledger_workers WHERE ended_at <= %s",
                (_day(now - RETENTION),),
            )
            yield conn, now, epoch

    def start_epoch(self, *, replaces: float | None = None) -> float:
        """Start trusted reporting at the database clock, with no historical backfill.

        Replacing a lost or partial epoch requires its exact token. Admit
        fresh incarnations when restoring authority.
        """
        with self._locked() as (conn, now, epoch):
            if replaces is not None:
                replaces = _timestamp(replaces)
            if replaces != epoch or (epoch is not None and now <= epoch):
                raise LedgerError("reporting epoch changed or has not advanced")
            if epoch is not None:
                conn.execute(
                    """UPDATE serving_ledger_workers
                       SET ended_at = %s, uncertain_since = observed_through
                       WHERE epoch = %s AND ended_at IS NULL""",
                    (now, epoch),
                )
            conn.execute("UPDATE serving_ledger_state SET reporting_since = %s", (now,))
            return now

    @staticmethod
    def _require_epoch(expected: float, current: float | None) -> None:
        if _timestamp(expected) != current:
            raise LedgerError("reporting epoch is inactive or has changed")

    @staticmethod
    def _require_time(at: float, now: float, *, end: bool = False) -> None:
        day_end = _day(at) + DAY
        if end and at == day_end - DAY:
            day_end -= DAY
        if at > now or now > day_end + GRACE:
            raise LedgerError("observation is future-dated or past the closing window")

    def admit(self, epoch: float, worker: str, at: float) -> None:
        """Record a controller-authorized admission. Admission supplies no coverage."""
        _worker_id(worker)
        at = _timestamp(at)
        with self._locked() as (conn, now, current):
            self._require_epoch(epoch, current)
            row = conn.execute(
                """SELECT epoch, admitted_at, ended_at
                   FROM serving_ledger_workers WHERE worker_id = %s""",
                (worker,),
            ).fetchone()
            if row is not None:
                if row == (epoch, at, None):
                    return
                raise LedgerError("conflicting worker incarnation")
            self._require_time(at, now)
            if at < epoch:
                raise LedgerError("admission predates the reporting epoch")
            day = _day(at)
            if conn.execute("SELECT 1 FROM serving_ledger_days WHERE day = %s", (day,)).fetchone():
                raise LedgerError("admission overlaps a sealed day")
            for affected_day in sorted({day, _day(now)}):
                count = conn.execute(
                    """SELECT count(*) FROM serving_ledger_workers
                       WHERE epoch = %s AND admitted_at < %s
                         AND (ended_at IS NULL OR ended_at > %s)""",
                    (epoch, affected_day + DAY, affected_day),
                ).fetchone()[0]
                if count >= MAX_WORKERS:
                    raise LedgerError("too many worker incarnations for one UTC day")
            conn.execute(
                """INSERT INTO serving_ledger_workers (worker_id, epoch, admitted_at,
                                                       observed_through)
                   VALUES (%s, %s, %s, %s)""",
                (worker, epoch, at, at),
            )

    def observe(self, epoch: float, worker: str, through: float) -> None:
        """Report positive, continuous service coverage through an exclusive endpoint."""
        self._update(epoch, worker, through, close=False, uncertain_from=None)

    def drain(self, epoch: float, worker: str, at: float) -> None:
        """Report a clean, observed drain with continuous coverage up to the endpoint."""
        self._update(epoch, worker, at, close=True, uncertain_from=None)

    def mark_uncertain(self, epoch: float, worker: str, fenced_at: float, *, since: float) -> None:
        """Fence an incarnation and withhold days touched by uncertain coverage.

        The gap starts no later than the worker's last known coverage. The
        controller must know the worker could no longer serve from fenced_at.
        """
        self._update(epoch, worker, fenced_at, close=True, uncertain_from=_timestamp(since))

    def _update(
        self, epoch: float, worker: str, at: float, *, close: bool, uncertain_from: float | None
    ) -> None:
        _worker_id(worker)
        at = _timestamp(at)
        with self._locked() as (conn, now, current):
            self._require_epoch(epoch, current)
            row = conn.execute(
                """SELECT admitted_at, observed_through, ended_at, uncertain_since
                   FROM serving_ledger_workers WHERE worker_id = %s AND epoch = %s""",
                (worker, epoch),
            ).fetchone()
            if row is None:
                raise LedgerError("worker has no admission in this epoch")
            admitted, through, ended, uncertain = row
            if uncertain_from is not None:
                if not admitted <= uncertain_from < at:
                    raise LedgerError("invalid uncertainty interval")
                uncertain_from = min(uncertain_from, through)
            if ended is not None:
                if close and ended == at and uncertain == uncertain_from:
                    return
                if ended != at or uncertain is not None or uncertain_from is None:
                    raise LedgerError("worker incarnation has already ended")
                # New information can invalidate an as-yet unsealed clean drain.
            if at < through or at <= admitted:
                raise LedgerError("out-of-order or empty worker observation")
            if not close and at == through:
                return
            self._require_time(at, now, end=True)
            conn.execute(
                """UPDATE serving_ledger_workers
                   SET observed_through = %s, ended_at = %s, uncertain_since = %s
                   WHERE worker_id = %s""",
                (
                    at if uncertain_from is None else through,
                    at if close else None,
                    uncertain_from,
                    worker,
                ),
            )

    def seal_day(self, epoch: float, day: int) -> tuple[WorkerInterval, ...]:
        """Return the immutable roster, or an empty tuple when evidence is insufficient.

        A complete roster can first be sealed from midnight through five minutes
        after midnight. Successful retries return the stored roster until it expires.
        """
        if type(day) is not int or _timestamp(day) % DAY:
            raise LedgerError("expected a UTC midnight")
        end = day + DAY
        with self._locked() as (conn, now, current):
            self._require_epoch(epoch, current)
            if day < epoch:
                return ()
            row = conn.execute(
                "SELECT intervals FROM serving_ledger_days WHERE day = %s", (day,)
            ).fetchone()
            if row is not None:
                return tuple(tuple(interval) for interval in row[0])
            if not end <= now <= end + GRACE:
                return ()
            rows = conn.execute(
                """SELECT worker_id, admitted_at, observed_through, ended_at, uncertain_since
                   FROM serving_ledger_workers
                   WHERE epoch = %s AND admitted_at < %s
                     AND (ended_at IS NULL OR ended_at > %s)
                   ORDER BY admitted_at, worker_id LIMIT %s""",
                (epoch, end, day, MAX_WORKERS + 1),
            ).fetchall()
            if not 0 < len(rows) <= MAX_WORKERS:
                return ()
            covered = day
            intervals = []
            for worker, admitted, through, ended, uncertain in rows:
                since = max(day, admitted)
                until = end if ended is None else min(end, ended)
                if not since < until <= through or since > covered:
                    return ()
                if uncertain is not None and uncertain < until:
                    return ()
                intervals.append((worker, since, until))
                covered = max(covered, until)
            if covered != end:
                return ()
            conn.execute(
                "INSERT INTO serving_ledger_days (day, intervals) VALUES (%s, %s)",
                (day, Jsonb(intervals)),
            )
            return tuple(intervals)
