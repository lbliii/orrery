"""Publish controller-authored evidence for public resolve activity."""

from __future__ import annotations

import json
import math
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

from namespaces.validation import is_valid_slug
from sky.activity import MAX_LEASE_SECONDS, ServingEvidence, WorkerInterval, _valid_id
from sky.activity_storage import DAY, MAX_WORKERS, PublicationActivity

# Keep the complete document within the serving evidence reader's read limit.
_MAX_BYTES = 256 * 1024


@dataclass(frozen=True, slots=True, kw_only=True)
class ControllerSnapshot:
    """Controller inputs as of one instant, with times in UTC Unix epoch seconds.

    The controller supplies the allowlist independently of publication metadata.
    Omit any day for which the controller cannot establish a complete inventory.
    """

    as_of: float
    reporting_since: float
    workers: Sequence[str]
    closed_days: Mapping[int, Sequence[WorkerInterval]]
    builtins: Mapping[str, PublicationActivity]
    eligible_builtins: frozenset[str]
    expires_at: float | None = None
    coverage_verified: bool = True


def _timestamp(value: float) -> float:
    if type(value) in (int, float):
        try:
            normalized = float(value)
        except OverflowError:
            pass
        else:
            if math.isfinite(normalized) and normalized == value:
                return normalized
    raise ValueError("expected a finite UTC Unix timestamp")


def _sequence(value: object) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray))


def _validate_workers(workers: Sequence[str]) -> frozenset[str]:
    if not _sequence(workers) or len(workers) > MAX_WORKERS:
        raise ValueError("invalid serving worker roster")
    if not all(map(_valid_id, workers)) or len(set(workers)) != len(workers):
        raise ValueError("serving worker IDs must be valid and unique")
    return frozenset(workers)


def _validate_days(
    closed_days: Mapping[int, Sequence[WorkerInterval]], reporting_since: float, as_of: float
) -> dict[int, tuple[WorkerInterval, ...]]:
    if not isinstance(closed_days, Mapping):
        raise ValueError("invalid closed-day inventory")
    validated = {}
    for day, intervals in closed_days.items():
        if type(day) is not int or day % DAY or day < reporting_since or day + DAY > as_of:
            raise ValueError("closed day must be a UTC day within the reporting period")
        if not _sequence(intervals) or not 0 < len(intervals) <= MAX_WORKERS:
            raise ValueError("invalid closed-day worker inventory")
        normalized = []
        for interval in intervals:
            if not _sequence(interval) or len(interval) != 3:
                raise ValueError("invalid closed-day worker interval")
            worker, start, end = interval
            if not _valid_id(worker):
                raise ValueError("invalid closed-day worker ID")
            normalized.append((worker, _timestamp(start), _timestamp(end)))
        validated[day] = tuple(normalized)
    return validated


def _is_builtin_name(name: str) -> bool:
    if not isinstance(name, str):
        return False
    namespace, _, slug = name.partition("/")
    return namespace == "orrery" and is_valid_slug(slug)


def _validate_builtins(
    builtins: Mapping[str, PublicationActivity], eligible_builtins: frozenset[str], as_of: float
) -> dict[str, PublicationActivity]:
    if not isinstance(eligible_builtins, frozenset) or not all(
        map(_is_builtin_name, eligible_builtins)
    ):
        raise ValueError("eligible built-ins must have canonical public names")
    if not isinstance(builtins, Mapping) or builtins.keys() != eligible_builtins:
        raise ValueError("publication evidence must match the eligible built-ins")
    validated = {}
    generations = set()
    for name, publication in builtins.items():
        if not isinstance(publication, PublicationActivity) or publication.name != name:
            raise ValueError("invalid built-in publication")
        generation = publication.generation
        if not _valid_id(generation) or generation in generations:
            raise ValueError("built-in publication generation IDs must be valid and distinct")
        since = _timestamp(publication.since)
        if since > as_of:
            raise ValueError("built-in publication starts after the snapshot time")
        validated[name] = PublicationActivity(name, generation, since)
        generations.add(generation)
    return validated


def _encode(snapshot: ControllerSnapshot) -> bytes:
    if not isinstance(snapshot, ControllerSnapshot):
        raise ValueError("expected a controller snapshot")
    as_of = _timestamp(snapshot.as_of)
    reporting_since = _timestamp(snapshot.reporting_since)
    if reporting_since > as_of:
        raise ValueError("reporting starts after the snapshot time")
    workers = _validate_workers(snapshot.workers)
    closed_days = _validate_days(snapshot.closed_days, reporting_since, as_of)
    builtins = _validate_builtins(snapshot.builtins, snapshot.eligible_builtins, as_of)
    evidence = ServingEvidence(reporting_since, workers, closed_days, builtins)
    if any(not evidence.intervals(day) for day in closed_days):
        raise ValueError("closed-day intervals must cover the entire day with unique worker IDs")

    payload = {
        "reporting_since": reporting_since,
        "workers": sorted(workers),
        "closed_days": closed_days,
        "builtins": {name: (item.generation, item.since) for name, item in builtins.items()},
    }
    if type(snapshot.coverage_verified) is not bool:
        raise ValueError("invalid coverage status")
    if not snapshot.coverage_verified:
        if closed_days:
            raise ValueError("unverified coverage cannot close a day")
        payload["coverage_verified"] = False
    if snapshot.expires_at is not None:
        expires = _timestamp(snapshot.expires_at)
        if not as_of < expires <= as_of + MAX_LEASE_SECONDS:
            raise ValueError("invalid serving lease")
        payload.update(as_of=as_of, expires_at=expires)
    encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False).encode("utf-8")
    if len(encoded) > _MAX_BYTES:
        raise ValueError("serving evidence exceeds the 256 KiB limit")
    return encoded


def publish_serving_evidence(path: Path, snapshot: ControllerSnapshot) -> None:
    """Validate the snapshot and atomically replace the trusted local file.

    Validation and filesystem failures propagate to the controller for coverage
    invalidation. The controller must keep publication order and hold authority
    over the destination directory.
    """
    encoded = _encode(snapshot)
    temporary = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, prefix=".activity-evidence-", delete=False
        ) as file:
            temporary = Path(file.name)
            os.fchmod(file.fileno(), 0o600)
            file.write(encoded)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
