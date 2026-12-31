"""Coordinate process admission and independent parent observations across deployments."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import psycopg
from psycopg import Connection
from psycopg.types.json import Jsonb

from catalog.models import ResolveRecord
from scripts.activity_evidence import ControllerSnapshot, publish_serving_evidence
from serving.ledger import DAY, GRACE, MAX_WORKERS, RETENTION, ServingLedger
from serving.publications import ServingPublications
from sky.activity import MAX_LEASE_SECONDS, _valid_id
from sky.activity_storage import PublicationActivity

_STARTUP_GRACE = 60.0
_CLOCK_TOLERANCE = 5.0
_TOKEN = re.compile(r"[a-f0-9]{32}")
_LOCK = """SELECT pg_advisory_xact_lock(
    hashtext('orrery-serving-controller-v1'), hashtext(current_schema())
)"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS serving_controller_state (
    singleton BOOLEAN PRIMARY KEY CHECK (singleton),
    revision BIGINT,
    epoch DOUBLE PRECISION,
    expected JSONB NOT NULL DEFAULT '{}',
    builtins JSONB NOT NULL DEFAULT '{}',
    failed BOOLEAN NOT NULL DEFAULT FALSE,
    last_now DOUBLE PRECISION NOT NULL DEFAULT 0
);
INSERT INTO serving_controller_state (singleton) VALUES (TRUE) ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS serving_controller_parents (
    deployment TEXT PRIMARY KEY,
    declared_at DOUBLE PRECISION NOT NULL,
    owner TEXT,
    tick_at DOUBLE PRECISION,
    complete_at DOUBLE PRECISION,
    ever_complete BOOLEAN NOT NULL DEFAULT FALSE,
    drained BOOLEAN NOT NULL DEFAULT FALSE,
    retired BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE TABLE IF NOT EXISTS serving_controller_slots (
    deployment TEXT REFERENCES serving_controller_parents(deployment) ON DELETE CASCADE,
    slot INTEGER NOT NULL,
    token TEXT NOT NULL UNIQUE,
    reserved_at DOUBLE PRECISION NOT NULL,
    worker TEXT UNIQUE,
    ready_at DOUBLE PRECISION,
    observed BOOLEAN NOT NULL DEFAULT FALSE,
    released_at DOUBLE PRECISION,
    absent BOOLEAN NOT NULL DEFAULT FALSE,
    PRIMARY KEY (deployment, slot)
);
"""


class ControllerError(RuntimeError):
    """The controller cannot establish coverage for a serving process."""


@dataclass(slots=True)
class _State:
    revision: int | None
    epoch: float | None
    expected: dict[str, int]
    builtins: dict[str, tuple[str, float]]
    failed: bool
    now: float

    def require_epoch(self) -> float:
        if self.epoch is None:
            raise ControllerError("no exclusive serving fleet plan")
        return self.epoch


@dataclass(slots=True)
class _Slot:
    slot: int
    token: str
    reserved_at: float
    worker: str | None
    ready_at: float | None
    observed: bool
    released_at: float | None
    absent: bool


class ServingController:
    """A parent-owned controller whose children may use their own reservation.

    The operator declares exclusive routing separately using plan(). The same
    parent instance reserves spawn tokens and repeatedly reports observed
    listeners. No PostgreSQL connection or in-process lock is inherited.
    """

    def __init__(
        self,
        database_url: str,
        deployment: str,
        path: Path,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if not _valid_id(deployment):
            raise ControllerError("invalid serving deployment")
        self._database_url = database_url
        self._deployment = deployment
        self._path = path
        self._clock = clock
        self._owner = uuid4().hex
        self._ledger = ServingLedger(database_url, clock=clock)
        self._publications = ServingPublications(database_url)
        self._initialized = False
        self._faulted = False

    @contextmanager
    def _transaction(self) -> Iterator[Connection]:
        with psycopg.connect(self._database_url, connect_timeout=2) as conn:
            conn.execute("SET LOCAL statement_timeout = '700ms'")
            conn.execute("SET LOCAL lock_timeout = '500ms'")
            yield conn

    def _initialize(self) -> None:
        if self._initialized:
            return
        self._ledger.initialize()
        self._publications.initialize()
        with self._transaction() as conn:
            conn.execute(_LOCK)
            conn.execute(_SCHEMA)
        self._initialized = True

    def _read_state(self, conn: Connection) -> _State:
        revision, epoch, expected, builtins, failed, last_now = conn.execute(
            """SELECT revision, epoch, expected, builtins, failed, last_now
               FROM serving_controller_state"""
        ).fetchone()
        db_now = conn.execute(
            "SELECT extract(epoch FROM clock_timestamp())::float8"
        ).fetchone()[0]
        now = self._clock() if self._clock is not None else db_now
        if (
            not 0 <= now <= 253_402_300_799
            or now < last_now
            or (self._clock is None and abs(time.time() - db_now) > _CLOCK_TOLERANCE)
        ):
            raise ControllerError("serving controller clock disagreement")
        return _State(revision, epoch, expected, builtins, failed, now)

    def _verify_authority(self, conn: Connection, state: _State) -> None:
        revision = conn.execute(
            "SELECT revision, active IS NOT NULL FROM serving_publication_state"
        ).fetchone()
        ledger_epoch = conn.execute(
            "SELECT reporting_since FROM serving_ledger_state"
        ).fetchone()[0]
        if self._faulted or (
            state.epoch is not None
            and (revision != (state.revision, True) or ledger_epoch != state.epoch)
        ):
            self._fence(conn, state)
        self._check_deadlines(conn, state)

    @contextmanager
    def _operation(self, *, planning: bool = False) -> Iterator[tuple[Connection, _State]]:
        rejected = None
        try:
            self._initialize()
            with self._transaction() as conn:
                conn.execute(_LOCK)
                try:
                    with conn.transaction():
                        state = self._read_state(conn)
                        if not planning:
                            self._verify_authority(conn, state)
                        yield conn, state
                        conn.execute(
                            "UPDATE serving_controller_state SET last_now = %s", (state.now,)
                        )
                except _StalePlan:
                    raise
                except Exception as error:
                    # Roll back the attempted state update, but keep the outer
                    # advisory lock until the fence is visible to other parents.
                    self._withdraw()
                    conn.execute("UPDATE serving_controller_state SET failed = TRUE")
                    rejected = error
            self._faulted = False
        except _StalePlan:
            raise
        except Exception:
            self._withdraw_and_fence()
            raise
        if rejected is not None:
            raise rejected

    def _withdraw_and_fence(self) -> None:
        self._faulted = True
        self._withdraw()
        try:
            with self._transaction() as conn:
                conn.execute(_LOCK)
                conn.execute("UPDATE serving_controller_state SET failed = TRUE")
            self._faulted = False
        except psycopg.Error:
            # The next surviving observer detects expired or missing evidence.
            pass

    def _withdraw(self) -> None:
        # Existing snapshots also have a bounded lifetime.
        with suppress(OSError):
            self._path.unlink(missing_ok=True)

    def fail(self) -> None:
        """Withdraw local evidence and fence a lost or ambiguous serving interval."""
        self._withdraw_and_fence()

    @staticmethod
    def _fence(conn: Connection, state: _State) -> None:
        if not state.failed:
            state.failed = True
            conn.execute("UPDATE serving_controller_state SET failed = TRUE")

    def _check_deadlines(self, conn: Connection, state: _State) -> None:
        overdue = conn.execute(
            """SELECT 1 FROM serving_controller_parents AS p
               WHERE NOT p.retired AND NOT p.drained AND (
                   p.tick_at <= %s OR (NOT p.ever_complete AND p.declared_at < %s)
               )
               UNION ALL
               SELECT 1 FROM serving_controller_slots AS s
               WHERE NOT s.observed AND NOT s.absent AND s.reserved_at < %s
               LIMIT 1""",
            (
                state.now - MAX_LEASE_SECONDS,
                state.now - _STARTUP_GRACE,
                state.now - _STARTUP_GRACE,
            ),
        ).fetchone()
        if overdue:
            self._fence(conn, state)

    def plan(
        self,
        expected: dict[str, int],
        *,
        revision: int,
        records: Sequence[ResolveRecord] | None,
        expected_builtins: frozenset[str],
        exclusive: bool,
    ) -> float:
        """Attest the complete routing plan before admitting its deployments.

        Healthy revisions can add deployments and retire positively drained
        deployments. A fenced epoch can only restart under a newer revision.
        """
        with self._operation(planning=True) as (conn, state):
            if state.revision is not None and type(revision) is int and revision < state.revision:
                raise _StalePlan("stale serving fleet revision")
            if (
                exclusive is not True
                or type(revision) is not int
                or not 0 < revision < 2**63
                or not isinstance(expected, dict)
                or not expected
                or not all(_valid_id(name) and type(count) is int and count > 0
                           for name, count in expected.items())
                or sum(expected.values()) > MAX_WORKERS
            ):
                raise ControllerError("invalid or nonexclusive serving fleet plan")
            if revision == state.revision and expected != state.expected:
                raise ControllerError("conflicting serving fleet revision")
            self._check_deadlines(conn, state)
            ledger_epoch = conn.execute(
                "SELECT reporting_since FROM serving_ledger_state"
            ).fetchone()[0]
            if ledger_epoch != state.epoch:
                self._fence(conn, state)
            builtins = self._publications.observe(
                revision,
                records=records,
                expected_builtins=expected_builtins,
                complete=True,
                baseline=True,
            )
            if revision == state.revision:
                return state.require_epoch()
            epoch = state.epoch
            if epoch is None or state.failed:
                epoch = self._ledger.start_epoch(replaces=ledger_epoch)
                conn.execute("DELETE FROM serving_controller_slots")
                conn.execute("UPDATE serving_controller_parents SET retired = TRUE")
                existing = {}
            else:
                existing = state.expected
                self._retire(conn, existing, expected)
            for deployment in expected.keys() - existing.keys():
                conn.execute(
                    """INSERT INTO serving_controller_parents (deployment, declared_at)
                       VALUES (%s, %s)
                       ON CONFLICT (deployment) DO UPDATE SET
                           declared_at = EXCLUDED.declared_at, owner = NULL, tick_at = NULL,
                           complete_at = NULL, ever_complete = FALSE, drained = FALSE,
                           retired = FALSE""",
                    (deployment, state.now),
                )
            conn.execute(
                """UPDATE serving_controller_state
                   SET revision = %s, epoch = %s, expected = %s, builtins = %s, failed = FALSE""",
                (
                    revision, epoch, Jsonb(expected),
                    Jsonb({name: (item.generation, item.since) for name, item in builtins.items()}),
                ),
            )
            return epoch

    @staticmethod
    def _retire(conn: Connection, old: dict[str, int], new: dict[str, int]) -> None:
        for deployment, count in old.items():
            remaining = new.get(deployment)
            if remaining is None:
                drained = conn.execute(
                    """SELECT count(*) FROM serving_controller_slots
                       WHERE deployment = %s AND released_at IS NOT NULL AND absent""",
                    (deployment,),
                ).fetchone()[0]
                if drained != count:
                    raise ControllerError("cannot omit a deployment without confirmed drains")
                conn.execute(
                    "UPDATE serving_controller_parents SET retired = TRUE WHERE deployment = %s",
                    (deployment,),
                )
                conn.execute(
                    "DELETE FROM serving_controller_slots WHERE deployment = %s", (deployment,)
                )
            elif remaining != count:
                raise ControllerError("a serving deployment's slot count is fixed")

    def _parent(self, conn: Connection, state: _State, *, claim: bool = False) -> int:
        state.require_epoch()
        count = state.expected.get(self._deployment)
        if count is None:
            raise ControllerError("deployment is missing from the serving fleet plan")
        owner = conn.execute(
            "SELECT owner FROM serving_controller_parents WHERE deployment = %s",
            (self._deployment,),
        ).fetchone()[0]
        if owner is None and claim:
            conn.execute(
                "UPDATE serving_controller_parents SET owner = %s WHERE deployment = %s",
                (self._owner, self._deployment),
            )
        elif owner != self._owner:
            raise ControllerError("serving deployment belongs to a different parent")
        return count

    def _slots(self, conn: Connection) -> list[_Slot]:
        return [
            _Slot(*row)
            for row in conn.execute(
                """SELECT slot, token, reserved_at, worker, ready_at, observed, released_at, absent
                   FROM serving_controller_slots WHERE deployment = %s ORDER BY slot""",
                (self._deployment,),
            ).fetchall()
        ]

    def reserve(self, slot: int, token: str) -> None:
        """Reserve the generation before the parent starts a process in its slot."""
        with self._operation() as (conn, state):
            count = self._parent(conn, state, claim=True)
            if type(slot) is not int or not 0 <= slot < count or not _TOKEN.fullmatch(token):
                raise ControllerError("invalid serving slot or reservation token")
            previous = next((item for item in self._slots(conn) if item.slot == slot), None)
            if previous is not None:
                if previous.token == token:
                    raise ControllerError("serving reservation was already used")
                if previous.released_at is None and not previous.absent:
                    self._lose_slot(conn, state, previous)
            conn.execute(
                """UPDATE serving_controller_parents SET complete_at = NULL, drained = FALSE
                   WHERE deployment = %s""",
                (self._deployment,),
            )
            conn.execute(
                """INSERT INTO serving_controller_slots (deployment, slot, token, reserved_at)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (deployment, slot) DO UPDATE SET
                       token = EXCLUDED.token, reserved_at = EXCLUDED.reserved_at,
                       worker = NULL, ready_at = NULL, observed = FALSE,
                       released_at = NULL, absent = FALSE""",
                (self._deployment, slot, token, state.now),
            )

    def _reservation(self, conn: Connection, state: _State, token: str) -> _Slot:
        self._parent(conn, state)
        item = next((slot for slot in self._slots(conn) if slot.token == token), None)
        if item is None or item.absent or item.released_at is not None:
            raise ControllerError("unknown or retired serving reservation")
        return item

    def admit(self, token: str, worker_id: str) -> bool:
        """Publish membership before returning a grant to a reserved child."""
        try:
            with self._operation() as (conn, state):
                item = self._reservation(conn, state, token)
                if not _valid_id(worker_id) or item.worker is not None:
                    raise ControllerError("invalid or duplicate worker admission")
                conn.execute(
                    "UPDATE serving_controller_slots SET worker = %s WHERE token = %s",
                    (worker_id, token),
                )
                self._publish(conn, state)
            return True
        except (ControllerError, OSError, ValueError, psycopg.Error):
            return False

    def ready(self, token: str, worker_id: str) -> None:
        """Record readiness before listen. A later parent observation is still required."""
        with self._operation() as (conn, state):
            item = self._reservation(conn, state, token)
            if item.worker is None or item.worker != worker_id or item.ready_at is not None:
                raise ControllerError("ambiguous recorder readiness")
            self._ledger.admit(state.require_epoch(), worker_id, state.now)
            conn.execute(
                "UPDATE serving_controller_slots SET ready_at = %s WHERE token = %s",
                (state.now, token),
            )

    def release(self, token: str, worker_id: str, drained_at: float) -> None:
        """Close an incarnation only after its recorder's final covered drain."""
        with self._operation() as (conn, state):
            item = self._reservation(conn, state, token)
            if (
                item.worker != worker_id or item.ready_at is None or not item.observed
                or type(drained_at) not in (int, float)
                or not item.ready_at < drained_at <= state.now
                or drained_at < state.now - MAX_LEASE_SECONDS
            ):
                raise ControllerError("unconfirmed serving drain")
            self._ledger.drain(state.require_epoch(), worker_id, drained_at)
            conn.execute(
                "UPDATE serving_controller_slots SET released_at = %s WHERE token = %s",
                (drained_at, token),
            )
            self._publish(conn, state)

    def _lose_slot(self, conn: Connection, state: _State, item: _Slot) -> None:
        self._fence(conn, state)
        if (
            item.worker is not None and item.ready_at is not None and item.released_at is None
            and item.ready_at < state.now
        ):
            self._ledger.mark_uncertain(
                state.require_epoch(), item.worker, state.now, since=item.ready_at
            )
        conn.execute(
            "UPDATE serving_controller_slots SET absent = TRUE WHERE token = %s", (item.token,)
        )

    def tick(self, live: dict[int, str]) -> None:
        """Reconcile only this parent's independently observed slot generations."""
        with self._operation() as (conn, state):
            if self._deployment not in state.expected and not live:
                retired = conn.execute(
                    """SELECT 1 FROM serving_controller_parents
                       WHERE deployment = %s AND retired AND owner = %s""",
                    (self._deployment, self._owner),
                ).fetchone()
                if retired:
                    self._withdraw()
                    return
            count = self._parent(conn, state, claim=True)
            slots = self._slots(conn)
            current = {item.slot: item.token for item in slots if not item.absent}
            if any(current.get(slot) != token for slot, token in live.items()):
                self._fence(conn, state)
            complete = len(slots) == count
            for item in slots:
                if live.get(item.slot) == item.token and not item.absent:
                    if item.ready_at is None:
                        self._fence(conn, state)
                        complete = False
                    elif not item.observed:
                        conn.execute(
                            "UPDATE serving_controller_slots SET observed = TRUE WHERE token = %s",
                            (item.token,),
                        )
                    continue
                if item.released_at is not None:
                    conn.execute(
                        "UPDATE serving_controller_slots SET absent = TRUE WHERE token = %s",
                        (item.token,),
                    )
                    continue
                complete = False
                overdue = state.now > item.reserved_at + _STARTUP_GRACE
                if not item.absent and (item.observed or overdue):
                    self._lose_slot(conn, state, item)
            drained = complete and not live
            conn.execute(
                """UPDATE serving_controller_parents SET tick_at = %s, complete_at = %s,
                       ever_complete = ever_complete OR %s, drained = %s
                   WHERE deployment = %s""",
                (state.now, state.now if complete else None, complete, drained, self._deployment),
            )
            self._seal(conn, state)
            self._publish(conn, state)

    @staticmethod
    def _complete(conn: Connection, state: _State, *, through: float) -> bool:
        if state.failed:
            return False
        count = conn.execute(
            """SELECT count(*) FROM serving_controller_parents
               WHERE NOT retired AND (drained OR complete_at >= %s)""",
            (through,),
        ).fetchone()[0]
        return count == len(state.expected)

    def _seal(self, conn: Connection, state: _State) -> None:
        # Give release timestamps their full accepted clock window before treating
        # a still-running incarnation as having recorded through midnight.
        end = int(state.now) // DAY * DAY
        day = end - DAY
        epoch = state.require_epoch()
        through = max(end + MAX_LEASE_SECONDS, state.now - MAX_LEASE_SECONDS)
        if (
            day < epoch or state.now > end + GRACE
            or not self._complete(conn, state, through=through)
            or conn.execute("SELECT 1 FROM serving_ledger_days WHERE day = %s", (day,)).fetchone()
        ):
            return
        for worker, in conn.execute(
            """SELECT worker_id FROM serving_ledger_workers
               WHERE epoch = %s AND admitted_at < %s AND ended_at IS NULL""",
            (epoch, end),
        ).fetchall():
            self._ledger.observe(epoch, worker, end)
        self._ledger.seal_day(epoch, day)

    def _publish(self, conn: Connection, state: _State) -> None:
        epoch = state.require_epoch()
        verified = self._complete(conn, state, through=state.now - MAX_LEASE_SECONDS)
        workers = [
            worker for worker, in conn.execute(
                """SELECT worker FROM serving_controller_slots
                   WHERE worker IS NOT NULL AND released_at IS NULL AND NOT absent"""
            ).fetchall()
        ]
        days = {}
        expires = state.now + MAX_LEASE_SECONDS
        if verified:
            oldest = conn.execute(
                """SELECT min(tick_at) FROM serving_controller_parents
                   WHERE NOT retired AND NOT drained"""
            ).fetchone()[0]
            if oldest is not None:
                expires = oldest + MAX_LEASE_SECONDS
            days = dict(conn.execute(
                """SELECT day, intervals FROM serving_ledger_days
                   WHERE day >= %s AND day > %s ORDER BY day""",
                (epoch, state.now - RETENTION - DAY),
            ).fetchall())
        builtins = {
            name: PublicationActivity(name, generation, since)
            for name, (generation, since) in state.builtins.items()
        }
        publish_serving_evidence(self._path, ControllerSnapshot(
            as_of=state.now,
            reporting_since=epoch,
            workers=workers,
            closed_days=days,
            builtins=builtins,
            eligible_builtins=frozenset(builtins),
            expires_at=expires,
            coverage_verified=verified,
        ))


class _StalePlan(ControllerError):
    """An operator retry raced a newer revision."""
