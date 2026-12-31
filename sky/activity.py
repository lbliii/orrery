"""Eligibility, worker evidence and public projection for resolve activity."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import threading
import time
from collections import Counter
from collections.abc import Callable
from contextlib import suppress
from contextvars import ContextVar
from dataclasses import dataclass
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from sky.activity_storage import DAY, GRACE, MAX_WORKERS, ActivityStorage, PublicationActivity

if TYPE_CHECKING:
    from collections.abc import Mapping

    from chirp.http.request import Request

    from catalog.models import ResolveRecord

_ID = re.compile(r"[A-Za-z0-9_-]{1,96}")
WorkerInterval = tuple[str, float, float]
Clock = Callable[[], float]
MAX_LEASE_SECONDS = 15


def _day(timestamp: float) -> int:
    return math.floor(timestamp / DAY) * DAY


def _valid_id(value: str) -> bool:
    return isinstance(value, str) and _ID.fullmatch(value) is not None and value != "bad"


@dataclass(frozen=True, slots=True)
class ServingEvidence:
    """Deployment-authored traffic inventory and built-in publication history."""

    reporting_since: float
    workers: frozenset[str]
    closed_days: Mapping[int, tuple[WorkerInterval, ...]]
    builtins: Mapping[str, PublicationActivity]
    coverage_verified: bool = True

    def intervals(self, day: int) -> tuple[WorkerInterval, ...]:
        intervals = self.closed_days.get(day, ())
        if not 0 < len(intervals) <= MAX_WORKERS:
            return ()
        if len({worker for worker, _, _ in intervals}) != len(intervals):
            return ()
        covered = day
        for worker, since, until in sorted(intervals, key=lambda interval: interval[1]):
            if not _valid_id(worker) or not day <= since < until <= day + DAY or since > covered:
                return ()
            covered = max(covered, until)
        return intervals if covered == day + DAY else ()


def read_serving_evidence(path: Path, *, clock: Clock = time.time) -> ServingEvidence:
    # The ingress controller writes this trusted local file with atomic rename.
    with path.open() as stream:
        raw = json.loads(stream.read(256 * 1024 + 1))
    verified = raw.get("coverage_verified", True)
    if type(verified) is not bool or (not verified and raw["closed_days"]):
        raise ValueError("invalid coverage status")
    if "as_of" in raw or "expires_at" in raw:
        observed, expires = raw.get("as_of"), raw.get("expires_at")
        if (
            type(observed) not in (float, int)
            or type(expires) not in (float, int)
            or not 0 <= observed <= clock() < expires <= observed + MAX_LEASE_SECONDS
        ):
            raise ValueError("stale or invalid serving lease")
    workers = frozenset(raw["workers"])
    start = float(raw["reporting_since"])
    if len(workers) > MAX_WORKERS or not all(map(_valid_id, workers)) or not math.isfinite(start):
        raise ValueError("invalid serving evidence")
    builtin = {}
    for name, data in raw["builtins"].items():
        generation, since = data
        if not _valid_id(generation) or not math.isfinite(since):
            raise ValueError("invalid public publication evidence")
        builtin[name] = PublicationActivity(name, generation, since)
    if len({item.generation for item in builtin.values()}) != len(builtin):
        raise ValueError("duplicate public publication generation")
    return ServingEvidence(
        start,
        workers,
        {int(day): tuple(map(tuple, intervals)) for day, intervals in raw["closed_days"].items()},
        builtin,
        verified,
    )


@dataclass(frozen=True, slots=True)
class WeeklyTotal:
    state: Literal["complete", "unknown", "gap", "suppressed", "quarantined"]
    count: int | None = None


@dataclass(frozen=True, slots=True)
class WeeklyActivity:
    recent: WeeklyTotal
    previous: WeeklyTotal

    @property
    def delta(self) -> int | None:
        if self.recent.count is None or self.previous.count is None:
            return None
        return self.recent.count - self.previous.count


_UNKNOWN = WeeklyTotal("unknown")
_GAP = WeeklyTotal("gap")


@dataclass(frozen=True, slots=True)
class Completion:
    record: ResolveRecord
    at: float
    observed: ServingEvidence | None


class ResolveActivity:
    def __init__(
        self,
        storage: ActivityStorage,
        catalog: Callable[[], tuple[ResolveRecord, ...]],
        evidence: Callable[[], ServingEvidence],
        worker: str,
        *,
        clock: Clock = time.time,
        monotonic: Clock = time.monotonic,
    ) -> None:
        self.storage = storage
        self._catalog = catalog
        self._evidence = evidence
        self._worker = worker
        self._clock = clock
        self._monotonic = monotonic
        self._lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending: dict[int, float] = {}
        self._clock_fault = threading.Event()
        self._admitted = False
        self._started: float | None = None
        self._last_time: tuple[float, float] | None = None
        self._days: dict[int, str] = {}
        self._watermarks: dict[int, float] = {}
        self._uncertain: set[int] = set()
        self._task: asyncio.Task | None = None

    @classmethod
    def from_env(cls, catalog: Callable[[], tuple[ResolveRecord, ...]]) -> ResolveActivity | None:
        if os.environ.get("ORRERY_PUBLIC_RESOLVE_ACTIVITY") != "1":
            return None
        url = os.environ.get("REDIS_URL", "").strip()
        evidence_path = os.environ.get("ORRERY_ACTIVITY_SERVING_EVIDENCE", "").strip()
        worker = os.environ.get("ORRERY_ACTIVITY_WORKER", "").strip()
        if not url or not evidence_path or not _valid_id(worker):
            return None
        try:
            storage = ActivityStorage.connect(url)
        except TypeError, ValueError:
            return None
        return cls(storage, catalog, lambda: read_serving_evidence(Path(evidence_path)), worker)

    def _active(self, evidence: ServingEvidence) -> dict[str, PublicationActivity]:
        active = {}
        for record in self._catalog():
            if not _eligible(record):
                continue
            if record.index_tier == "project":
                if record.publication_activity is not None:
                    generation, since = record.publication_activity
                    active[record.name] = PublicationActivity(
                        record.name, generation, since.timestamp()
                    )
            elif record.name in evidence.builtins:
                active[record.name] = evidence.builtins[record.name]
        return active

    def _nonce(self, day: int) -> str:
        nonce = self._days.get(day)
        if nonce is None:
            nonce = self.storage.begin(day, create=True)
            if nonce is None:
                raise RuntimeError("unable to establish activity day")
            self._days[day] = nonce
        return nonce

    def _mark_uncertain(self, day: int) -> None:
        self._uncertain.add(day)
        with suppress(Exception):
            nonce = self._days.get(day) or self.storage.begin(day, create=False)
            if nonce is not None:
                self.storage.invalidate(day, nonce)

    def _now(self) -> float:
        now = self._clock()
        steady = self._monotonic()
        if not math.isfinite(now) or not math.isfinite(steady):
            self._clock_fault.set()
            raise ValueError("invalid activity clock")
        previous = self._last_time
        self._last_time = now, steady
        if self._clock_fault.is_set():
            self._clock_fault.clear()
            if previous is not None:
                self._mark_uncertain(_day(previous[0]))
            self._mark_uncertain(_day(now))
        if previous is not None:
            wall_step, steady_step = now - previous[0], steady - previous[1]
            if wall_step < 0 or steady_step < 0 or abs(wall_step - steady_step) >= 2:
                self._mark_uncertain(_day(previous[0]))
                self._mark_uncertain(_day(now))
        return now

    def observe(self) -> ServingEvidence | None:
        try:
            return self._evidence()
        except Exception:
            return None

    def capture(self, record: ResolveRecord, observed: ServingEvidence | None) -> Completion | None:
        if not _eligible(record):
            return None
        with self._pending_lock:
            try:
                item = Completion(record, self._clock(), observed)
                if not math.isfinite(item.at):
                    raise ValueError("invalid activity clock")
            except Exception:
                self._clock_fault.set()
                return None
            self._pending[id(item)] = item.at
        return item

    def completed(self, record: ResolveRecord) -> None:
        if (item := self.capture(record, self.observe())) is not None:
            self.flush([item])

    def flush(self, items: list[Completion]) -> None:
        for item in items:
            try:
                self._commit(item)
            finally:
                with self._pending_lock:
                    self._pending.pop(id(item), None)

    def _commit(self, item: Completion) -> None:
        record, timestamp, observed = item.record, item.at, item.observed
        day = _day(timestamp)
        with self._lock:
            try:
                now = self._now()
                evidence = self._evidence()
                if self._started is None or timestamp < evidence.reporting_since:
                    return
                if observed is None or (
                    self._worker not in evidence.workers or self._worker not in observed.workers
                ):
                    self._mark_uncertain(day)
                    return
                self._admitted = True
                if not timestamp <= now <= day + DAY + GRACE:
                    self._mark_uncertain(day)
                    return
                active = self._active(evidence).get(record.name)
                if active is None and record.index_tier is None:
                    self._mark_uncertain(day)
                    return
                if active is None or timestamp < active.since:
                    return
                if record.index_tier is None and active != observed.builtins.get(record.name):
                    self._mark_uncertain(day)
                    return
                if record.index_tier == "project" and (
                    record.publication_activity is None
                    or active.generation != record.publication_activity[0]
                ):
                    return
                if not self.storage.record(day, self._nonce(day), active, timestamp):
                    self._mark_uncertain(day)
            except Exception:
                # A write may have succeeded. Invalidate its evidence and never retry it.
                self._mark_uncertain(day)

    def start(self) -> None:
        with self._lock:
            self._started = self._now()
            self._admitted = False
        self.checkpoint()

    def checkpoint(self, *, final: bool = False) -> None:
        with self._lock:
            if self._started is None:
                return
            try:
                now = self._now()
                today = _day(now)
                evidence = self._evidence()
            except Exception:
                if self._last_time is not None:
                    self._mark_uncertain(_day(self._last_time[0]))
                return
            cutoff = now if final else math.floor(now / 60) * 60
            with self._pending_lock:
                if self._pending:
                    cutoff = min(cutoff, math.floor(min(self._pending.values()) / 60) * 60)
            try:
                if self._worker in evidence.workers:
                    self._admitted = True
                elif not (final and self._admitted):
                    return
                for day in (today - DAY, today):
                    since = max(self._started, day, evidence.reporting_since)
                    through = min(cutoff, day + DAY)
                    if (
                        now > day + DAY + GRACE
                        or since > through
                        or through <= self._watermarks.get(day, -1)
                    ):
                        continue
                    nonce = self._nonce(day)
                    if day in self._uncertain:
                        self.storage.invalidate(day, nonce)
                        continue
                    if not self.storage.checkpoint(day, nonce, self._worker, since, through):
                        self._mark_uncertain(day)
                        continue
                    self._watermarks[day] = through
                self._finalize(evidence, today - DAY, now)
                if final:
                    self._started = None
                self._forget_closed_days(today)
            except Exception:
                self._mark_uncertain(today)
                if now <= today + GRACE:
                    self._mark_uncertain(today - DAY)

    def _finalize(self, evidence: ServingEvidence, day: int, now: float) -> None:
        if not day + DAY <= now <= day + DAY + GRACE or day < evidence.reporting_since:
            return
        intervals = evidence.intervals(day)
        if intervals and (nonce := self.storage.begin(day, create=False)):
            self.storage.certify(day, nonce, intervals)

    def _forget_closed_days(self, today: int) -> None:
        for day in tuple(self._days):
            if day < today - DAY:
                del self._days[day]
                self._watermarks.pop(day, None)
                self._uncertain.discard(day)

    def purge_revoked(self) -> None:
        try:
            now = self._clock()
            tracked = self.storage.tracked(now)
            active = self._active(self._evidence())
            for field in tracked:
                generation, _, name = field.partition(":")
                current = active.get(name)
                if current is None or current.generation != generation:
                    self.storage.revoke(now, PublicationActivity(name, generation, 0))
        except Exception:
            # Treat failed catalog reads as unknown, including during purges.
            return

    async def startup(self) -> None:
        with suppress(Exception):
            await asyncio.to_thread(self.start)
        self._task = asyncio.create_task(self._maintain())

    async def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        with suppress(Exception):
            await asyncio.to_thread(self.checkpoint, final=True)

    async def _maintain(self) -> None:
        while True:
            await asyncio.sleep(10)
            with suppress(Exception):
                if self._started is None:
                    await asyncio.to_thread(self.start)
                else:
                    await asyncio.to_thread(self.checkpoint)
                await asyncio.to_thread(self.purge_revoked)

    def _verified_refresh(self, previous: ServingEvidence) -> dict[str, PublicationActivity]:
        current = self._evidence()
        if (
            not current.coverage_verified
            or self._worker not in current.workers
            or current.reporting_since != previous.reporting_since
        ):
            return {}
        return self._active(current)

    def top_resolved(self) -> list[dict[str, str | int]] | None:
        try:
            now = self._clock()
            evidence = self._evidence()
            if not evidence.coverage_verified or self._worker not in evidence.workers:
                return None
            active = self._active(evidence)
            events = self.storage.legacy(now, since=evidence.reporting_since)
            if not events:
                return None
            today = _day(now)
            days = [today - index * DAY for index in range(8)]
            publications = tuple(active.values())
            rows = self.storage.read_days(days, publications)
            excluded = {
                (day, item.name)
                for day, row in zip(days, rows, strict=True)
                for index, item in enumerate(publications)
                if row[1] or row[3 + index * 2]
            }
            latest = self._verified_refresh(evidence)
            counts: Counter[str] = Counter()
            withheld = {name for _day_start, name in excluded}
            for name, generation, day in events:
                if (
                    name in active
                    and active[name] == latest.get(name)
                    and active[name].generation == generation
                ):
                    if rows[days.index(day)][-1] is None:
                        withheld.add(name)
                    else:
                        counts[name] += 1
            ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
            return [
                {"name": name, "resolves": count}
                for name, count in ordered
                if count >= 3 and name not in withheld
            ][:5] or None
        except Exception:
            return None

    def weekly(self, names: set[str]) -> dict[str, WeeklyActivity]:
        result = {name: WeeklyActivity(_UNKNOWN, _UNKNOWN) for name in names}
        try:
            now = self._clock()
            today = _day(now)
            evidence = self._evidence()
            if not evidence.coverage_verified or self._worker not in evidence.workers:
                return result
            active = self._active(evidence)
            publications = tuple(active[name] for name in sorted(names & active.keys()))
            days = list(range(today - 14 * DAY, today, DAY))
            rows = self.storage.read_days(days, publications)
            latest = self._verified_refresh(evidence)
            for index, item in enumerate(publications):
                if item != latest.get(item.name):
                    continue
                start = max(item.since, evidence.reporting_since)
                result[item.name] = WeeklyActivity(
                    self._total(days[7:], rows[7:], index, start, now),
                    self._total(days[:7], rows[:7], index, start, now),
                )
        except Exception:
            pass
        return result

    @staticmethod
    def _total(
        days: list[int], rows: list[list[str | None]], index: int, start: float, now: float
    ) -> WeeklyTotal:
        if days[0] < start or now < days[-1] + DAY + GRACE:
            return _UNKNOWN
        count = 0
        for row in rows:
            if row[0] != "complete" or row[1]:
                return _GAP
            if row[3 + index * 2]:
                return WeeklyTotal("quarantined")
            count += int(row[2 + index * 2] or 0)
        if 0 < count < 3:
            return WeeklyTotal("suppressed")
        return WeeklyTotal("complete", count)


def _eligible(record: ResolveRecord) -> bool:
    return (
        record.kind == "star"
        and record.visibility == "public"
        and record.index_tier in (None, "project")
    )


@dataclass(slots=True)
class PublicRequest:
    activity: ResolveActivity
    evidence: ServingEvidence | None
    completed: list[Completion]
    candidate: ResolveRecord | None = None


_public_transport: ContextVar[PublicRequest | None] = ContextVar(
    "public_resolve_activity_transport", default=None
)


def note_resolve_candidate(record: ResolveRecord) -> None:
    request = _public_transport.get()
    if request is not None:
        request.candidate = record


def track_resolve_completion(handler: Callable[..., dict]) -> Callable[..., dict]:
    """Capture once after the structured tool succeeds, including its signed result."""

    @wraps(handler)
    def wrapped(*args, **kwargs):
        request = _public_transport.get()
        if request is None:
            return handler(*args, **kwargs)
        request.candidate = None
        try:
            result = handler(*args, **kwargs)
            record = request.candidate
            payload = result.get("payload")
            if (
                record is not None
                and result.get("status") == "ok"
                and isinstance(payload, dict)
                and payload.get("status") == "resolved"
                and payload.get("name") == record.name
            ):
                with suppress(Exception):
                    item = request.activity.capture(record, request.evidence)
                    if item is not None:
                        request.completed.append(item)
            return result
        finally:
            request.candidate = None

    return wrapped


class PublicResolveTransport:
    def __init__(self, activity: Callable[[], ResolveActivity | None]) -> None:
        self._activity = activity

    async def __call__(self, request: Request, next_handler):
        if request.path != "/mcp" or request.method != "POST":
            return await next_handler(request)
        activity = self._activity()
        if activity is None:
            return await next_handler(request)
        evidence = await asyncio.to_thread(activity.observe)
        public_request = PublicRequest(activity, evidence, [])
        token = _public_transport.set(public_request)
        try:
            return await next_handler(request)
        finally:
            _public_transport.reset(token)
            if public_request.completed:
                with suppress(Exception):
                    flush = asyncio.to_thread(activity.flush, public_request.completed)
                    await asyncio.shield(flush)
