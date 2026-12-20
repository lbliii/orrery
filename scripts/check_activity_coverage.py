"""Read-only operator checks for the independent serving and recording evidence."""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import stat
import time
from collections.abc import Callable, Mapping
from pathlib import Path

import psycopg
from redis import Redis

from scripts.activity_evidence import _is_builtin_name
from sky.activity import MAX_LEASE_SECONDS, ServingEvidence, _day, _valid_id
from sky.activity_storage import DAY, GRACE, MAX_WORKERS, PREFIX, RETENTION, ActivityStorage

_MAX_TIMESTAMP = 253_402_300_799
_EVIDENCE_BYTES = 256 * 1024
_HEX_ID = re.compile(r"[a-f0-9]{32}")
_FINGERPRINT = re.compile(r"[a-f0-9]{64}")
_TABLES = (
    "serving_controller_state",
    "serving_controller_parents",
    "serving_controller_slots",
    "serving_publication_state",
    "serving_ledger_state",
    "serving_ledger_workers",
    "serving_ledger_days",
)


class _InvalidEvidence(ValueError):
    pass


def _require(condition: object) -> None:
    if not condition:
        raise _InvalidEvidence


def _time(value: object) -> bool:
    return type(value) in (int, float) and 0 <= value <= _MAX_TIMESTAMP


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _read_lease(path: Path, now: float) -> dict:
    # Controller snapshots are atomically replaced, private files. Require an
    # actual bounded lease even though the runtime also supports static evidence.
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    with os.fdopen(descriptor, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        _require(stat.S_ISREG(metadata.st_mode) and not metadata.st_mode & 0o077)
        content = stream.read(_EVIDENCE_BYTES + 1)
    _require(len(content) <= _EVIDENCE_BYTES)
    lease = json.loads(content, object_pairs_hook=_unique_object)
    observed, expires = lease["as_of"], lease["expires_at"]
    _require(_time(observed) and _time(expires) and observed <= now < expires)
    _require(
        expires <= observed + MAX_LEASE_SECONDS and lease.get("coverage_verified", True) is True
    )
    return lease


def _check_redis(redis: Redis) -> None:
    config = redis.config_get("appendonly", "save", "maxmemory-policy")
    persistence = redis.info("persistence")
    _require(config["maxmemory-policy"] == "noeviction")
    _require(redis.info("replication")["role"] == "master")
    _require(persistence["loading"] == 0)
    _require(bool(config["save"].strip()) or config["appendonly"] == "yes")
    if config["save"].strip():
        _require(persistence["rdb_last_bgsave_status"] == "ok")
    if config["appendonly"] == "yes":
        _require(persistence["aof_enabled"] == 1)
        _require(persistence["aof_last_write_status"] == "ok")
        _require(persistence["aof_last_bgrewrite_status"] == "ok")


def _schema(conn: psycopg.Connection) -> int:
    return conn.execute(
        """SELECT count(*) FROM unnest(%s::text[]) AS name WHERE to_regclass(name) IS NOT NULL""",
        (list(_TABLES),),
    ).fetchone()[0]


def _plan(conn: psycopg.Connection, now: float, report: dict) -> tuple[dict, dict]:
    revision, epoch, expected, builtins, failed, last_now = conn.execute(
        """SELECT revision, epoch, expected, builtins, failed, last_now
           FROM serving_controller_state"""
    ).fetchone()
    _require(type(revision) is int and revision > 0)
    _require(_time(epoch) and _time(last_now) and epoch <= last_now <= now)
    report.update(revision=revision, reporting_since=epoch, reporting_age_seconds=now - epoch)
    _require(not failed and isinstance(expected, dict) and expected)
    _require(
        all(
            _valid_id(name) and type(count) is int and count > 0 for name, count in expected.items()
        )
    )
    _require(sum(expected.values()) <= MAX_WORKERS)
    report.update(expected_deployments=len(expected), expected_slots=sum(expected.values()))

    publishing_revision, active = conn.execute(
        "SELECT revision, active FROM serving_publication_state"
    ).fetchone()
    _require(publishing_revision == revision and isinstance(active, dict))
    generations = {}
    for name, item in active.items():
        generation, since = item["generation"], item["since"]
        _require(
            _FINGERPRINT.fullmatch(item["source"]) and _FINGERPRINT.fullmatch(item["fingerprint"])
        )
        _require(_is_builtin_name(name) and _valid_id(generation) and _time(since) and since <= now)
        generations[name] = [generation, since]
    _require(
        generations == builtins and len({item[0] for item in generations.values()}) == len(active)
    )
    report["active_public_generations"] = len(active)
    ledger_epoch, ledger_now = conn.execute(
        "SELECT reporting_since, last_now FROM serving_ledger_state"
    ).fetchone()
    _require(ledger_epoch == epoch and _time(ledger_now) and epoch <= ledger_now <= now)
    return expected, generations


def _roster(
    conn: psycopg.Connection, expected: dict, deployment: str, now: float, report: dict
) -> tuple[dict, set, float]:
    rows = conn.execute(
        """SELECT deployment, owner, tick_at, complete_at, ever_complete, drained
           FROM serving_controller_parents WHERE NOT retired"""
    ).fetchall()
    _require({row[0] for row in rows} == expected.keys())
    oldest = now
    drained = set()
    ticks = {}
    fresh = 0
    for parent, owner, tick, complete, ever_complete, is_drained in rows:
        _require(_valid_id(owner) and ever_complete and _time(tick) and complete == tick <= now)
        ticks[parent] = tick
        if is_drained:
            drained.add(parent)
        else:
            oldest = min(oldest, tick)
            fresh += tick > now - MAX_LEASE_SECONDS
    report.update(observed_deployments=fresh, drained_deployments=len(drained))
    _require(deployment in expected.keys() - drained and fresh + len(drained) == len(expected))

    rows = conn.execute(
        """SELECT deployment, slot, worker, ready_at, observed, released_at, absent
           FROM serving_controller_slots"""
    ).fetchall()
    slots = {(parent, slot) for parent, slot, *_ in rows}
    _require(slots == {(parent, slot) for parent, size in expected.items() for slot in range(size)})
    active = set()
    roster = {}
    epoch = report["reporting_since"]
    for parent, _, worker, ready, observed, released, absent in rows:
        _require(
            _valid_id(worker)
            and worker not in roster
            and _time(ready)
            and epoch <= ready <= ticks[parent]
            and observed
        )
        if released is None:
            _require(not absent and parent not in drained)
            active.add(worker)
        else:
            _require(_time(released) and ready < released <= now)
            _require(parent not in drained or absent)
        roster[worker] = (ready, released)
    _require(active)
    report.update(observed_workers=len(active), drained_slots=len(roster) - len(active))
    return roster, active, oldest


def _ledger(
    conn: psycopg.Connection, roster: dict, epoch: float, now: float
) -> tuple[dict, dict, dict]:
    rows = conn.execute(
        """SELECT worker_id, admitted_at, observed_through, ended_at, uncertain_since
           FROM serving_ledger_workers WHERE epoch = %s""",
        (epoch,),
    ).fetchall()
    workers = {}
    for worker, admitted, through, ended, uncertain in rows:
        _require(_valid_id(worker) and _time(admitted) and _time(through))
        _require(epoch <= admitted <= through <= now and uncertain is None)
        _require(ended is None or (ended == through and admitted < ended))
        workers[worker] = (admitted, ended)
    _require(all(workers.get(worker) == interval for worker, interval in roster.items()))
    _require(
        {worker for worker, (_, ended) in workers.items() if ended is None}
        == {worker for worker, (_, ended) in roster.items() if ended is None}
    )
    days = dict(
        conn.execute(
            """SELECT day, intervals FROM serving_ledger_days
           WHERE day >= %s AND day > %s""",
            (epoch, now - RETENTION - DAY),
        ).fetchall()
    )
    for day, intervals in days.items():
        _require(day % DAY == 0 and day + DAY <= now)
        verified = ServingEvidence(epoch, frozenset(), {day: intervals}, {}).intervals(day)
        _require(verified)
        expected = {
            (worker, max(day, start), min(day + DAY, end or day + DAY))
            for worker, (start, end) in workers.items()
            if start < day + DAY and (end is None or end > day)
        }
        # Old worker rows may expire shortly before their last retained day.
        if day >= _day(now - RETENTION):
            _require(set(map(tuple, verified)) == expected)
    previous = {}
    if epoch % DAY and _day(epoch) >= _day(now) - DAY:
        # Resetting at a non-midnight epoch can leave old Redis checkpoints in
        # the shared partial-day hash. They do not prove the new epoch's coverage.
        for worker, start, end in conn.execute(
            """SELECT worker_id, admitted_at, ended_at FROM serving_ledger_workers
               WHERE epoch < %s AND admitted_at < %s AND ended_at > %s""",
            (epoch, epoch, _day(epoch)),
        ):
            _require(_valid_id(worker) and _time(start) and _time(end) and start < end <= epoch)
            previous[worker] = (start, end)
    return workers, days, previous


def _recorder_day(redis: Redis, day: int) -> tuple[dict, dict]:
    key = ActivityStorage._day(day)
    row = redis.hgetall(key)
    if not row:
        return {}, {}
    _require(_HEX_ID.fullmatch(row["nonce"]) and redis.ttl(key) > 0)
    _require(row.get("uncertain") in (None, "1"))
    _require(row.get("certificate") in (None, "complete"))
    workers = {}
    for field, value in row.items():
        kind, _, identity = field.partition(":")
        if kind == "w":
            _require(_valid_id(identity))
            span = json.loads(value)
            _require(
                isinstance(span, list) and len(span) == 2 and all(isinstance(v, str) for v in span)
            )
            since, through = map(float, span)
            _require(day <= since <= through <= day + DAY)
            workers[identity] = (since, through)
        elif kind == "c":
            _require(value.isascii() and value.isdecimal() and 0 < int(value) <= 2**31 - 1)
        elif kind == "q":
            _require(value == "1")
        else:
            _require(field in {"nonce", "workers", "certificate", "uncertain"})
    _require(row["workers"] == str(len(workers)) and len(workers) <= MAX_WORKERS)
    return row, workers


def _revocations(redis: Redis, generations: dict, report: dict) -> set[str]:
    revoked = {
        key.removeprefix(PREFIX + "revoked:") for key in redis.scan_iter(match=PREFIX + "revoked:*")
    }
    report["revoked_generations"] = len(revoked)
    for generation in revoked:
        key = ActivityStorage._revoked(generation)
        _require(_valid_id(generation) and redis.get(key) == "1" and redis.ttl(key) > 0)

    active = {name: item[0] for name, item in generations.items()}
    active_keys = [ActivityStorage._revoked(item) for item in active.values()]
    _require(not active_keys or redis.exists(*active_keys) == 0)
    pending = 0
    for identity, last_resolve in redis.zscan_iter(PREFIX + "tracked"):
        generation, _, name = identity.partition(":")
        _require(_valid_id(generation) and name and _time(last_resolve))
        if generation in revoked or (
            _is_builtin_name(name) and generations.get(name, [None])[0] != generation
        ):
            pending += 1
    report["pending_revocations"] = pending
    _require(not pending)
    return revoked


def _check_days(
    redis: Redis,
    workers: dict,
    ledger_days: dict,
    previous: dict,
    revoked: set[str],
    now: float,
    require_days: int,
    report: dict,
) -> None:
    today = _day(now)
    epoch = report["reporting_since"]
    first_full = math.ceil(epoch / DAY) * DAY
    first_retained = _day(now - RETENTION)
    # A full day is actionable once its closing window has passed.
    last_closed = today - DAY if now > today + GRACE else today - 2 * DAY
    first_closed = max(first_full, first_retained)
    closed = range(first_closed, last_closed + DAY, DAY)
    closing = today - DAY if now <= today + GRACE and today > epoch else None
    cutoff = math.floor((now - MAX_LEASE_SECONDS) / 60) * 60

    missing_days = missing_intervals = certified = uncertain_days = 0
    inspected = [*closed, today] if closing is None else [*closed, closing, today]
    known_workers = previous | workers
    for day in inspected:
        row, recorded = _recorder_day(redis, day)
        for worker, (since, through) in recorded.items():
            start, end = known_workers.get(worker, (None, None))
            _require(start is not None and start < day + DAY and (end is None or day < end))
            _require(since <= max(day, start) and through <= now)
        if row.get("uncertain"):
            uncertain_days += 1
        for field in row:
            kind, _, identity = field.partition(":")
            if kind in ("c", "q"):
                generation, _, name = identity.partition(":")
                _require(_valid_id(generation) and name and generation not in revoked)
        if day in closed:
            intervals = ledger_days.get(day, ())
        else:
            intervals = tuple(
                (worker, max(day, start), min(day + DAY, end if end is not None else cutoff))
                for worker, (start, end) in workers.items()
                if start < day + DAY and (end is None or end > day)
            )
        gaps = 0
        for worker, since, through in intervals:
            span = recorded.get(worker)
            if day == today and workers[worker][1] is None and span is None:
                # Before the first checkpoint there is no recorder proof, even
                # when the independent supervisor already observes a listener.
                gaps += 1
            elif since < through:
                gaps += span is None or span[0] > since or span[1] < through
        missing_intervals += gaps
        if day in closed:
            complete = (
                bool(intervals)
                and row.get("certificate") == "complete"
                and set(recorded) == {worker for worker, _, _ in intervals}
                and not gaps
                and not row.get("uncertain")
            )
            certified += complete
            missing_days += not complete

    report.update(
        certified_days=certified,
        missing_days=missing_days,
        missing_intervals=missing_intervals,
        uncertain_days=uncertain_days,
        closing_days=int(closing is not None),
        first_full_day=first_full,
        latest_closed_day=last_closed if closed else None,
    )
    _require(not (missing_days or missing_intervals or uncertain_days))
    if require_days:
        _require(today - require_days * DAY >= first_full and len(closed) >= require_days)
        _require(closing is None)
    report["status"] = "ready" if certified else "warming"


def check_coverage(
    environ: Mapping[str, str],
    *,
    require_days: int = 0,
    preflight: bool = False,
    clock: Callable[[], float] | None = None,
) -> dict:
    """Return safe aggregates. All evidence access uses read-only operations."""
    report = {"status": "failed", "coverage_verified": False, "required_days": require_days}
    phase = "configuration"
    try:
        dsn, redis_url, deployment, lease_path = (
            environ.get(key, "").strip()
            for key in (
                "DATABASE_URL",
                "REDIS_URL",
                "ORRERY_ACTIVITY_DEPLOYMENT",
                "ORRERY_ACTIVITY_SERVING_EVIDENCE",
            )
        )
        _require(dsn and redis_url and lease_path and _valid_id(deployment))
        path = Path(lease_path)
        if preflight:
            _require(path.parent.is_dir() and os.access(path.parent, os.W_OK | os.X_OK))
        phase = "postgresql"
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            conn.execute("SET LOCAL statement_timeout = '3s'")
            database_now = conn.execute(
                "SELECT extract(epoch FROM clock_timestamp())::float8"
            ).fetchone()[0]
            now = clock() if clock is not None else time.time()
            _require(_time(now) and (clock is not None or abs(now - database_now) <= 5))
            schema_tables = _schema(conn)
            report.update(postgresql="reachable", serving_tables=schema_tables)
            if preflight:
                report["plan_present"] = bool(
                    schema_tables == len(_TABLES)
                    and conn.execute("SELECT revision FROM serving_controller_state").fetchone()[0]
                    is not None
                )
            else:
                phase = "plan"
                _require(schema_tables == len(_TABLES))
                expected, generations = _plan(conn, now, report)
                phase = "supervisors"
                roster, active, oldest = _roster(conn, expected, deployment, now, report)
                phase = "ledger"
                workers, days, previous = _ledger(conn, roster, report["reporting_since"], now)

        if not preflight:
            phase = "lease"
            lease = _read_lease(path, now)
            worker_ids = lease["workers"]
            _require(
                isinstance(worker_ids, list)
                and len(worker_ids) == len(active)
                and set(worker_ids) == active
                and lease["builtins"] == generations
            )
            _require(lease["reporting_since"] == report["reporting_since"])
            _require(
                report["reporting_since"] <= lease["as_of"]
                and lease["expires_at"] <= oldest + MAX_LEASE_SECONDS
            )
            _require(
                lease["closed_days"] == {str(day): intervals for day, intervals in days.items()}
            )
            report.update(
                lease_age_seconds=now - lease["as_of"], lease_expires_at=lease["expires_at"]
            )

        phase = "redis"
        with ActivityStorage.connect(redis_url).redis as redis:
            _check_redis(redis)
            report["redis"] = "healthy"
            if preflight:
                report["status"] = "preflight"
            else:
                phase = "revocations"
                revoked = _revocations(redis, generations, report)
                phase = "recorder"
                _check_days(redis, workers, days, previous, revoked, now, require_days, report)
                phase = "lease"
                finished_at = clock() if clock is not None else time.time()
                _require(now <= finished_at < lease["expires_at"])
                report["coverage_verified"] = True
    except Exception:
        # Never print database/client exceptions, values from evidence, or arguments.
        report.update(status="failed", failure=phase)
    return report


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        self.exit(2, "invalid coverage check arguments; use --help\n")


def main(argv: list[str] | None = None) -> int:
    parser = _Parser(description=__doc__)
    options = parser.add_mutually_exclusive_group()
    options.add_argument(
        "--preflight",
        action="store_true",
        help="check settings and stores without asserting serving coverage",
    )
    options.add_argument(
        "--require-days",
        type=int,
        metavar="N",
        help="require N consecutive full UTC days after their closing window",
    )
    args = parser.parse_args(argv)
    if args.require_days is not None and not 1 <= args.require_days <= RETENTION // DAY:
        parser.error("invalid number of days")
    report = check_coverage(
        os.environ, preflight=args.preflight, require_days=args.require_days or 0
    )
    print(json.dumps(report, sort_keys=True))
    return int(report["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
