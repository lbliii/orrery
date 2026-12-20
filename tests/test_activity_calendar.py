"""Accelerated UTC rehearsal using controller-authored evidence and real stores."""

from __future__ import annotations

from dataclasses import replace

import pytest

from scripts.check_activity_coverage import check_coverage
from serving.controller import ServingController
from sky.activity import WeeklyActivity, WeeklyTotal
from sky.activity_storage import DAY, GRACE
from tests.test_project_identity import database_url as database_url
from tests.test_resolve_activity import activity_redis as activity_redis
from tests.test_serving_controller import fleet as fleet
from tests.test_serving_controller import plan
from tests.test_serving_publications import ALPHA

pytestmark = pytest.mark.issue(630)


def _poll_until(clock, target, *deployments):
    assert clock() <= target
    while clock() < target:
        clock.value = min(target, clock() + 10)
        for deployment in deployments:
            deployment.tick()


def _skip_idle_daytime(monkeypatch, clock, target, deployment):
    """Skip repeated identical parent polls during the quiet part of a UTC day."""
    assert clock() < target
    assert clock() // DAY == target // DAY
    assert GRACE < clock() % DAY < target % DAY < DAY - GRACE
    live = deployment.live.copy()
    previous = deployment.observe()
    workers = {recorder._worker for recorder in deployment.workers.values()}
    assert set(live) == set(deployment.workers)
    assert all(not recorder._pending for recorder in deployment.workers.values())
    assert previous.coverage_verified and previous.workers == workers

    # Only the elapsed lease check is accelerated. The next positive
    # observation still comes from the same parent through tick().
    with monkeypatch.context() as idle:
        idle.setattr(ServingController, "_check_deadlines", lambda *args: None)
        clock.value = target
        deployment.tick()

    observed = deployment.observe()
    assert deployment.live == live
    assert observed.coverage_verified and observed.workers == previous.workers
    assert observed.closed_days == previous.closed_days


def _checkpoint(*deployments):
    for deployment in deployments:
        for recorder in deployment.workers.values():
            recorder.checkpoint()


def _roll_day(clock, end, *deployments):
    _poll_until(clock, end + 16, *deployments)
    _checkpoint(*deployments)


def test_two_certified_weeks_and_following_idle_worker_gap(
    fleet, database_url, activity_redis, monkeypatch,
):
    first, clock, old, new = fleet
    client = activity_redis.redis
    client.config_set("save", "3600 1")
    client.config_set("maxmemory-policy", "noeviction")
    settings = {
        "DATABASE_URL": database_url,
        "REDIS_URL": f"unix://{client.connection_pool.connection_kwargs['path']}",
        "ORRERY_ACTIVITY_DEPLOYMENT": "b",
        "ORRERY_ACTIVITY_SERVING_EVIDENCE": str(new.path),
    }
    epoch = plan(old, {"a": 2})
    for slot in range(2):
        old.spawn(slot, activity_redis)
    old.tick()
    _poll_until(clock, first + 4, old)

    active = old
    handoff_day = 3
    old_workers = set()
    daily_totals = (4, 4, 4, 4, 4, 5, 5) + (6,) * 7
    for index, total in enumerate(daily_totals):
        day = first + index * DAY
        end = day + DAY
        handoff = index == handoff_day
        _poll_until(clock, day + GRACE + 1, active)
        recorder = active.workers[0]
        for _ in range(total - int(handoff)):
            recorder.completed(ALPHA)
        recorder.completed(replace(ALPHA, visibility="private"))
        recorder.completed(replace(ALPHA, kind="constellation"))
        _skip_idle_daytime(monkeypatch, clock, end - GRACE - 1, active)
        _poll_until(clock, end - 8, active)

        if handoff:
            assert plan(new, {"a": 2, "b": 2}, revision=2) == epoch
            for slot in range(2):
                new.spawn(slot, activity_redis)
            old.tick()
            new.tick()
            assert len(new.observe().workers) == 4
            publication = old.observe().builtins[ALPHA.name]

            _poll_until(clock, end - 4, old, new)
            pending = recorder.capture(ALPHA, recorder.observe())
            assert pending is not None
            _poll_until(clock, end + 5, old, new)
            _checkpoint(old, new)
            assert recorder._watermarks[day] < end
            assert activity_redis.read_days([day], (publication,))[0][:4] == [
                None, None, str(total - 1), None,
            ]

            _poll_until(clock, end + 8, old, new)
            recorder.flush([pending])
            old_workers = {worker._worker for worker in old.workers.values()}
            for slot in tuple(old.live):
                old.drain(slot)
            old.tick()
            assert plan(new, {"b": 2}, revision=3) == epoch
            old.tick()
            assert not old.path.exists()
            new.tick()
            active = new

        _roll_day(clock, end, active)
        evidence = active.observe()
        publication = evidence.builtins[ALPHA.name]
        assert evidence.reporting_since == epoch
        intervals = evidence.intervals(day)
        if handoff:
            assert len(intervals) == 4
            assert old_workers.issubset(worker for worker, _, _ in intervals)
            assert all(through == end for _, _, through in intervals)
        elif index == handoff_day + 1:
            assert len(intervals) == 4
            assert {(worker, day, day + 8) for worker in old_workers}.issubset(intervals)
        else:
            assert len(intervals) == 2
        rows = activity_redis.read_days([day], (publication,))
        assert rows[0][:4] == ["complete", None, str(total), None]

    following_day = first + len(daily_totals) * DAY
    active_recorder, idle_recorder = (new.workers[slot] for slot in range(2))
    assert active_recorder.weekly({ALPHA.name})[ALPHA.name].recent.state == "unknown"
    _poll_until(clock, following_day + GRACE + 1, new)
    weeks = active_recorder.weekly({ALPHA.name})[ALPHA.name]
    assert weeks == WeeklyActivity(WeeklyTotal("complete", 42), WeeklyTotal("complete", 30))
    assert weeks.delta == +12
    _checkpoint(new)
    report = check_coverage(settings, clock=clock, require_days=14)
    assert report["status"] == "ready"
    assert report["certified_days"] == 14
    assert report["missing_days"] == report["missing_intervals"] == 0

    for _ in range(3):
        active_recorder.completed(ALPHA)
    assert following_day < idle_recorder._watermarks[following_day] < following_day + DAY
    missing_end = following_day + DAY
    _skip_idle_daytime(monkeypatch, clock, missing_end - GRACE - 1, new)
    _poll_until(clock, missing_end + 16, new)
    active_recorder.checkpoint()
    covered = new.observe().intervals(following_day)
    assert {worker for worker, _, _ in covered} == {active_recorder._worker, idle_recorder._worker}
    assert active_recorder._watermarks[following_day] == missing_end
    assert idle_recorder._watermarks[following_day] < missing_end
    assert activity_redis.read_days([following_day], (publication,))[0][:4] == [
        None, None, "3", None,
    ]

    _poll_until(clock, missing_end + GRACE + 1, new)
    _checkpoint(new)
    assert idle_recorder._watermarks[following_day] < missing_end
    weeks = active_recorder.weekly({ALPHA.name})[ALPHA.name]
    assert weeks.recent == WeeklyTotal("gap")
    assert weeks.previous == WeeklyTotal("complete", 32)
    assert weeks.delta is None
    report = check_coverage(settings, clock=clock, require_days=7)
    assert report["status"] == "failed"
    assert report["failure"] == "recorder"
    assert report["missing_days"] == report["missing_intervals"] == 1


def test_rebaseline_excludes_old_activity_and_relisting_uses_new_generation(fleet, activity_redis):
    first, clock, old, new = fleet
    original_epoch = plan(old, {"a": 1})
    old_worker = old.spawn(0, activity_redis)
    old.tick()
    _poll_until(clock, first + 4, old)
    for _ in range(5):
        old_worker.completed(ALPHA)
    original = old.observe().builtins[ALPHA.name]
    assert old_worker.top_resolved() == [{"name": ALPHA.name, "resolves": 5}]

    clock.value += 1
    old.drain(0)
    old.tick()
    old.controller.fail()
    clock.value += 1
    assert plan(new, {"b": 1}, revision=2) > original_epoch
    new_worker = new.spawn(0, activity_redis)
    new.tick()
    assert new.observe().builtins[ALPHA.name] == original
    assert len(activity_redis.legacy(clock())) == 5
    assert new_worker.top_resolved() is None
    assert new_worker.weekly({ALPHA.name})[ALPHA.name].recent.state == "unknown"

    clock.value += 1
    for _ in range(3):
        new_worker.completed(ALPHA)
    assert new_worker.top_resolved() == [{"name": ALPHA.name, "resolves": 3}]
    new.controller.plan(
        {"b": 1}, revision=3, records=(), expected_builtins=frozenset(), exclusive=True,
    )
    new.tick()
    new_worker.purge_revoked()
    assert not activity_redis.legacy(clock())
    assert new_worker.top_resolved() is None

    clock.value += 1
    epoch = plan(new, {"b": 1}, revision=4)
    new.tick()
    relisted = new.observe().builtins[ALPHA.name]
    assert epoch == new.observe().reporting_since
    assert relisted.generation != original.generation
    assert new_worker.top_resolved() is None
    for _ in range(3):
        new_worker.completed(ALPHA)
    assert new_worker.top_resolved() == [{"name": ALPHA.name, "resolves": 3}]
