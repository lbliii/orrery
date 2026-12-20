"""Controller snapshot validation and atomic serving evidence publication."""

import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from stat import S_IMODE
from threading import Event

import pytest

from scripts.activity_evidence import ControllerSnapshot, publish_serving_evidence
from sky.activity import read_serving_evidence
from sky.activity_storage import DAY, MAX_WORKERS, PublicationActivity
from tests.test_resolve_activity import Clock, _activity, _record, activity_redis  # noqa: F401

pytestmark = pytest.mark.issue(627)

_DAY = 20_000 * DAY
_NOON = _DAY + DAY / 2
_NAME = "orrery/example-star"
_PUBLICATION = PublicationActivity(_NAME, "public-generation-1", _DAY - DAY)


@pytest.fixture
def snapshot():
    return ControllerSnapshot(
        as_of=_DAY + DAY + 120,
        reporting_since=_DAY,
        workers=("new-worker",),
        closed_days={
            _DAY: (
                ("new-worker", _NOON - 0.5, _DAY + DAY),
                ("old-worker", _DAY, _NOON),
            )
        },
        builtins={_NAME: _PUBLICATION},
        eligible_builtins=frozenset({_NAME}),
    )


def test_round_trip_and_replacement_permissions(tmp_path, snapshot):
    path = tmp_path / "evidence.json"
    publish_serving_evidence(path, snapshot)
    assert S_IMODE(path.stat().st_mode) == 0o600

    raw = json.loads(path.read_bytes())
    assert raw.keys() == {"reporting_since", "workers", "closed_days", "builtins"}
    evidence = read_serving_evidence(path)
    assert evidence.reporting_since == snapshot.reporting_since
    assert evidence.workers == frozenset(snapshot.workers)
    assert evidence.intervals(_DAY) == snapshot.closed_days[_DAY]
    assert evidence.builtins == snapshot.builtins

    path.chmod(0o644)
    publish_serving_evidence(path, replace(snapshot, workers=()))
    assert S_IMODE(path.stat().st_mode) == 0o600
    assert read_serving_evidence(path).workers == frozenset()
    assert list(tmp_path.iterdir()) == [path]


def test_absent_days_are_withheld(tmp_path, snapshot):
    path = tmp_path / "evidence.json"
    publish_serving_evidence(path, replace(snapshot, closed_days={}))
    assert read_serving_evidence(path).intervals(_DAY) == ()


def test_readers_see_whole_snapshots_during_replacement(tmp_path, snapshot, monkeypatch):
    path = tmp_path / "evidence.json"
    publish_serving_evidence(path, snapshot)
    new_publication = replace(_PUBLICATION, generation="public-generation-2", since=_DAY)
    replacement = replace(snapshot, workers=("replacement",), builtins={_NAME: new_publication})
    previous = read_serving_evidence(path)
    previous_bytes = path.read_bytes()
    before_replace = Event()
    allow_replace = Event()
    after_replace = Event()
    allow_return = Event()
    original_replace = os.replace

    def split_replace(source, target):
        assert source.parent == target.parent == tmp_path
        assert source != target
        assert S_IMODE(source.stat().st_mode) == 0o600
        assert read_serving_evidence(source).builtins == replacement.builtins
        before_replace.set()
        assert allow_replace.wait(5)
        original_replace(source, target)
        after_replace.set()
        assert allow_return.wait(5)

    monkeypatch.setattr(os, "replace", split_replace)
    with ThreadPoolExecutor(max_workers=1) as pool, path.open("rb") as previous_reader:
        future = pool.submit(publish_serving_evidence, path, replacement)
        try:
            assert before_replace.wait(5)
            assert read_serving_evidence(path) == previous
            allow_replace.set()
            assert after_replace.wait(5)
            evidence = read_serving_evidence(path)
            assert evidence.workers == frozenset(replacement.workers)
            assert evidence.builtins == replacement.builtins
            assert evidence.intervals(_DAY) == snapshot.closed_days[_DAY]
            assert previous_reader.read() == previous_bytes
        finally:
            allow_replace.set()
            allow_return.set()
        future.result(timeout=5)
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"workers": ("one", "one")}, "unique"),
        ({"workers": ("bad",)}, "valid"),
        ({"workers": ("non canonical",)}, "valid"),
        ({"workers": ("a" * 97,)}, "valid"),
        ({"workers": "one"}, "roster"),
        ({"workers": tuple(f"worker-{i}" for i in range(MAX_WORKERS + 1))}, "roster"),
        ({"as_of": float("nan")}, "finite"),
        ({"reporting_since": True}, "finite"),
        ({"reporting_since": str(_DAY)}, "finite"),
        ({"reporting_since": 10**500}, "finite"),
        ({"reporting_since": _DAY + DAY + 121}, "reporting starts after"),
        ({"reporting_since": _DAY + 1}, "within the reporting period"),
        ({"as_of": _DAY + DAY - 1}, "within the reporting period"),
        ({"closed_days": {str(_DAY): (("one", _DAY, _DAY + DAY),)}}, "UTC day"),
        ({"closed_days": {_DAY + 1: (("one", _DAY, _DAY + DAY),)}}, "UTC day"),
    ],
    ids=[
        "duplicate-worker",
        "reserved-worker",
        "malformed-worker",
        "long-worker",
        "scalar-roster",
        "excess-workers",
        "nonfinite-as-of",
        "boolean-reporting-start",
        "string-reporting-start",
        "unrepresentable-reporting-start",
        "future-reporting-start",
        "before-reporting-start",
        "day-still-open",
        "string-day",
        "unaligned-day",
    ],
)
def test_rejects_malformed_snapshot_before_replacement(tmp_path, snapshot, changes, error):
    path = tmp_path / "evidence.json"
    publish_serving_evidence(path, snapshot)
    previous = path.read_bytes()
    with pytest.raises(ValueError, match=error):
        publish_serving_evidence(path, replace(snapshot, **changes))
    assert path.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    ("intervals", "error"),
    [
        ((), "worker inventory"),
        ((("one", _DAY),), "worker interval"),
        ((([], _DAY, _DAY + DAY),), "worker ID"),
        ((("bad", _DAY, _DAY + DAY),), "worker ID"),
        ((("one", _DAY, float("inf")),), "finite"),
        ((("one", _DAY, _NOON), ("one", _NOON, _DAY + DAY)), "entire day"),
        ((("one", _DAY, _NOON), ("two", _NOON + 1, _DAY + DAY)), "entire day"),
        ((("one", _DAY + 1, _DAY + DAY),), "entire day"),
        ((("one", _DAY, _DAY + DAY - 1),), "entire day"),
        ((("one", _DAY - 1, _DAY + DAY),), "entire day"),
        ((("one", _DAY, _DAY + DAY + 1),), "entire day"),
        ((("one", _DAY, _DAY + DAY), ("two", _NOON, _NOON - 1)), "entire day"),
        (tuple((f"worker-{i}", _DAY, _DAY + DAY) for i in range(MAX_WORKERS + 1)), "inventory"),
    ],
    ids=[
        "empty-inventory",
        "malformed-interval",
        "unhashable-worker",
        "reserved-id",
        "nonfinite-end",
        "duplicate-worker",
        "interior-gap",
        "late-start",
        "early-end",
        "overruns-start",
        "overruns-end",
        "reversed",
        "excess-day-workers",
    ],
)
def test_rejects_ambiguous_closed_day(tmp_path, snapshot, intervals, error):
    with pytest.raises(ValueError, match=error):
        publish_serving_evidence(
            tmp_path / "evidence.json", replace(snapshot, closed_days={_DAY: intervals})
        )
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "name",
    (
        "example-star",
        "Orrery/example-star",
        "orrery/Example-Star",
        "orrery/star@v2",
        "project-example/listing",
        "private-example/star",
        "orrery/another/star",
    ),
)
def test_rejects_noncanonical_or_nonbuiltin_names_even_if_allowlisted(tmp_path, snapshot, name):
    bad = replace(
        snapshot,
        builtins={name: replace(_PUBLICATION, name=name)},
        eligible_builtins=frozenset({name}),
    )
    with pytest.raises(ValueError, match="canonical public names"):
        publish_serving_evidence(tmp_path / "evidence.json", bad)


@pytest.mark.parametrize(
    ("builtins", "eligible", "error"),
    [
        ({}, {_NAME}, "match the eligible"),
        ({_NAME: _PUBLICATION}, set(), "match the eligible"),
        ({_NAME: replace(_PUBLICATION, name="orrery/other-star")}, {_NAME}, "invalid built-in"),
        ({_NAME: replace(_PUBLICATION, generation="bad")}, {_NAME}, "distinct"),
        ({_NAME: replace(_PUBLICATION, generation="gen:1")}, {_NAME}, "distinct"),
        ({_NAME: replace(_PUBLICATION, since=float("nan"))}, {_NAME}, "finite"),
        ({_NAME: replace(_PUBLICATION, since=_DAY + DAY + 121)}, {_NAME}, "after the snapshot"),
        (
            {
                _NAME: _PUBLICATION,
                "orrery/other-star": replace(_PUBLICATION, name="orrery/other-star"),
            },
            {_NAME, "orrery/other-star"},
            "distinct",
        ),
    ],
    ids=[
        "missing",
        "extra",
        "wrong-name",
        "reserved-generation",
        "malformed-generation",
        "nonfinite-publication",
        "future-publication",
        "duplicate-generation",
    ],
)
def test_rejects_invalid_publication_evidence(tmp_path, snapshot, builtins, eligible, error):
    bad = replace(snapshot, builtins=builtins, eligible_builtins=frozenset(eligible))
    with pytest.raises(ValueError, match=error):
        publish_serving_evidence(tmp_path / "evidence.json", bad)


def test_rejects_oversized_valid_snapshot(tmp_path, snapshot):
    path = tmp_path / "evidence.json"
    publish_serving_evidence(path, snapshot)
    previous = path.read_bytes()
    workers = tuple(f"{i:03}-" + "w" * 92 for i in range(MAX_WORKERS))
    days = range(_DAY, _DAY + 20 * DAY, DAY)
    large = replace(
        snapshot,
        as_of=days.stop,
        workers=workers,
        closed_days={day: tuple((worker, day, day + DAY) for worker in workers) for day in days},
    )
    with pytest.raises(ValueError, match="256 KiB"):
        publish_serving_evidence(path, large)
    assert path.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("operation", ["fsync", "replace"])
def test_publication_failure_leaves_previous_file_and_removes_temp(
    tmp_path, snapshot, monkeypatch, operation
):
    path = tmp_path / "evidence.json"
    publish_serving_evidence(path, snapshot)
    previous = path.read_bytes()

    def fail(*args):
        if operation == "fsync":
            # The file must already be flushed to the OS before the sync call.
            assert os.fstat(args[0]).st_size > 0
        else:
            assert Path(args[0]).parent == tmp_path
        raise OSError(f"forced {operation} failure")

    monkeypatch.setattr(os, operation, fail)
    with pytest.raises(OSError, match=f"forced {operation} failure"):
        publish_serving_evidence(path, replace(snapshot, workers=("replacement",)))
    assert path.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.issue(629)
def test_lease_is_valid_only_during_the_observed_interval(tmp_path, snapshot):
    path = tmp_path / "snapshot"
    observed = snapshot.as_of
    publish_serving_evidence(path, replace(snapshot, expires_at=observed + 15))
    assert read_serving_evidence(path, clock=lambda: observed).coverage_verified
    for instant in (observed - 0.1, observed + 15):
        with pytest.raises(ValueError, match="lease"):
            read_serving_evidence(path, clock=lambda now=instant: now)
    for expires in (observed, observed + 16):
        with pytest.raises(ValueError, match="lease"):
            publish_serving_evidence(path, replace(snapshot, expires_at=expires))
    raw = json.loads(path.read_bytes())
    for key, value in (("as_of", None), ("expires_at", True), ("expires_at", observed + 16)):
        path.write_text(json.dumps({**raw, key: value}))
        with pytest.raises(ValueError, match="lease"):
            read_serving_evidence(path, clock=lambda: observed)


@pytest.mark.issue(629)
def test_unverified_roster_cannot_close_days(tmp_path, snapshot):
    path = tmp_path / "snapshot"
    with pytest.raises(ValueError, match="coverage"):
        publish_serving_evidence(path, replace(snapshot, coverage_verified=False))
    publish_serving_evidence(path, replace(snapshot, closed_days={}, coverage_verified=False))
    evidence = read_serving_evidence(path)
    assert not evidence.coverage_verified
    assert evidence.workers == frozenset(snapshot.workers)


@pytest.mark.issue(629)
def test_lost_authority_withholds_projections_and_new_epoch_excludes_old_events(activity_redis):  # noqa: F811
    clock = Clock(time.time())
    record = _record()
    activity, original = _activity(activity_redis, clock, [record])
    unavailable = replace(original, coverage_verified=False)
    activity._evidence = lambda: unavailable
    for _ in range(3):
        activity.completed(record)
    assert len(activity_redis.legacy(clock.value)) == 3
    assert activity.top_resolved() is None
    assert activity.weekly({record.name})[record.name].recent.state == "unknown"
    snapshots = iter((original, unavailable))
    activity._evidence = lambda: next(snapshots)
    assert activity.top_resolved() is None
    clock.value += 1
    restarted = replace(original, reporting_since=clock.value)
    activity._evidence = lambda: restarted
    assert activity.top_resolved() is None
    for _ in range(3):
        activity.completed(record)
    assert activity.top_resolved() == [{"name": record.name, "resolves": 3}]
