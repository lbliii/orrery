"""PostgreSQL and Redis acceptance for independently observed serving coverage."""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from serving.controller import ControllerError, ServingController
from sky.activity import ResolveActivity, read_serving_evidence
from sky.activity_storage import DAY
from tests.test_project_identity import database_url as database_url
from tests.test_resolve_activity import Clock
from tests.test_resolve_activity import activity_redis as activity_redis
from tests.test_serving_publications import ALPHA, ALPHA_ONLY

pytestmark = pytest.mark.issue(629)


@dataclass
class Deployment:
    controller: ServingController
    path: Path
    clock: Clock
    live: dict[int, str] = field(default_factory=dict)
    workers: dict[int, ResolveActivity] = field(default_factory=dict)

    def observe(self):
        return read_serving_evidence(self.path, clock=self.clock)

    def tick(self):
        self.controller.tick(self.live)

    def spawn(self, slot, storage):
        token, worker = uuid4().hex, uuid4().hex
        self.controller.reserve(slot, token)
        assert self.controller.admit(token, worker)
        assert worker in self.observe().workers
        recorder = ResolveActivity(
            storage, lambda: (ALPHA,), self.observe, worker,
            clock=self.clock, monotonic=self.clock,
        )
        recorder.start()
        self.controller.ready(token, worker)
        self.live[slot] = token
        self.workers[slot] = recorder
        return recorder

    def drain(self, slot):
        recorder = self.workers.pop(slot)
        recorder.checkpoint(final=True)
        token = self.live.pop(slot)
        self.controller.release(token, recorder._worker, self.clock())


@pytest.fixture
def fleet(database_url, tmp_path):
    day = (int(time.time()) // DAY + 1) * DAY
    clock = Clock(day - 20)
    a = Deployment(
        ServingController(database_url, "a", tmp_path / "a.json", clock=clock),
        tmp_path / "a.json", clock,
    )
    b = Deployment(
        ServingController(database_url, "b", tmp_path / "b.json", clock=clock),
        tmp_path / "b.json", clock,
    )
    return day, clock, a, b


def plan(deployment, expected, revision=1):
    return deployment.controller.plan(
        expected,
        revision=revision,
        records=(ALPHA,),
        expected_builtins=ALPHA_ONLY,
        exclusive=True,
    )


def elapse_idle_period(database_url, clock, target):
    """Fast-forward steady idle polling before resuming real observations."""
    with psycopg.connect(database_url) as conn:
        conn.execute(
            """UPDATE serving_controller_parents SET tick_at = %s, complete_at = %s
               WHERE ever_complete AND NOT retired AND NOT drained""",
            (target - 3, target - 3),
        )
    clock.value = target


def test_eight_workers_overlap_drain_replace_and_close_day(fleet, database_url, activity_redis):
    day, clock, a, b = fleet
    epoch = plan(a, {"a": 4})
    assert plan(b, {"a": 4}) == epoch
    for slot in range(4):
        a.spawn(slot, activity_redis)
    a.tick()
    assert a.observe().coverage_verified

    clock.value = day - 10
    assert plan(b, {"a": 4, "b": 4}, revision=2) == epoch
    for slot in range(4):
        b.spawn(slot, activity_redis)
    a.tick()
    b.tick()
    assert len(b.observe().workers) == 8

    clock.value = day + 1
    a.tick()
    b.tick()
    for deployment in (a, b):
        for recorder in deployment.workers.values():
            recorder.completed(ALPHA)

    clock.value = day + 2
    idle = b.workers[3]._worker
    b.drain(3)
    b.tick()
    b.spawn(3, activity_redis)
    a.tick()
    b.tick()

    clock.value = day + 3
    for slot in tuple(a.live):
        a.drain(slot)
    a.tick()
    assert plan(b, {"b": 4}, revision=3) == epoch
    a.tick()
    assert not a.path.exists()
    b.tick()
    assert b.observe().coverage_verified

    end = day + DAY
    elapse_idle_period(database_url, clock, end + 16)
    b.tick()
    evidence = b.observe()
    assert evidence.reporting_since == epoch
    assert len(evidence.intervals(day)) == 9
    assert (idle, day, day + 2) in evidence.intervals(day)
    for recorder in b.workers.values():
        recorder.checkpoint()
    assert activity_redis.read_days([day], (evidence.builtins[ALPHA.name],))[0][:4] == [
        "complete", None, "8", None,
    ]


def test_close_requires_both_parents_across_midnight(fleet, database_url, activity_redis):
    day, clock, a, b = fleet
    plan(a, {"a": 1, "b": 1})
    a.spawn(0, activity_redis)
    b.spawn(0, activity_redis)
    a.tick()
    b.tick()
    end = day + DAY
    elapse_idle_period(database_url, clock, end + 12)
    a.tick()
    b.tick()
    clock.value = end + 16
    a.tick()
    assert not a.observe().intervals(day)
    b.tick()
    assert len(b.observe().intervals(day)) == 2


def test_crashed_recorder_is_fenced_and_replacement_records_but_cannot_certify(
    fleet, database_url, activity_redis,
):
    day, clock, a, b = fleet
    epoch = plan(a, {"a": 1, "b": 1})
    original = a.spawn(0, activity_redis)
    b.spawn(0, activity_redis)
    a.tick()
    b.tick()
    clock.value = day + 1
    a.tick()
    b.tick()
    for _ in range(8):
        original.completed(ALPHA)

    # No release or final checkpoint. The crash is known even with a reused slot.
    clock.value += 1
    a.live.clear()
    a.tick()
    clock.value += 1
    replacement = a.spawn(0, activity_redis)
    a.tick()
    b.tick()
    for _ in range(8):
        replacement.completed(ALPHA)
    evidence = a.observe()
    assert original._worker not in evidence.workers
    assert replacement._worker in evidence.workers
    assert not evidence.coverage_verified
    assert replacement.top_resolved() is None
    assert replacement.weekly({ALPHA.name})[ALPHA.name].recent.state == "unknown"
    assert activity_redis.read_days([day], (evidence.builtins[ALPHA.name],))[0][:4] == [
        None, None, "16", None,
    ]
    assert plan(a, {"a": 1, "b": 1}) == epoch
    end = day + DAY
    elapse_idle_period(database_url, clock, end + 16)
    a.tick()
    b.tick()
    assert not b.observe().intervals(day)
    assert plan(a, {"a": 1, "b": 1}, revision=2) > epoch


def test_expired_parent_and_snapshot_cannot_be_revived_by_a_peer(fleet, activity_redis):
    _, clock, a, b = fleet
    plan(a, {"a": 1, "b": 1})
    a.spawn(0, activity_redis)
    b.spawn(0, activity_redis)
    a.tick()
    b.tick()
    clock.value += 10
    a.tick()
    assert a.observe().coverage_verified
    clock.value += 6
    with pytest.raises(ValueError):
        a.observe()
    with pytest.raises(ValueError):
        b.observe()
    a.tick()
    b.tick()
    assert not a.observe().coverage_verified
    assert not b.observe().coverage_verified


def test_planned_deployment_must_arrive_and_active_deployment_cannot_be_omitted(
    fleet, activity_redis,
):
    _, clock, a, b = fleet
    epoch = plan(a, {"a": 1})
    a.spawn(0, activity_redis)
    a.tick()
    assert plan(a, {"a": 1, "b": 1}, revision=2) == epoch
    a.tick()
    assert not a.observe().coverage_verified
    with pytest.raises(ControllerError, match="confirmed drains"):
        plan(b, {"b": 1}, revision=3)
    a.tick()
    assert not a.observe().coverage_verified
    clock.value += 1
    assert plan(b, {"a": 1, "b": 1}, revision=3) > epoch


def test_unplanned_listener_rejected_and_failed_snapshot_fenced(
    fleet, activity_redis, monkeypatch,
):
    _, clock, a, b = fleet
    plan(a, {"a": 1})
    a.spawn(0, activity_redis)
    a.tick()
    b.live[0] = uuid4().hex
    with pytest.raises(ControllerError, match="missing"):
        b.tick()
    a.tick()
    assert not a.observe().coverage_verified

    clock.value += 1
    plan(a, {"a": 1}, revision=2)
    token = uuid4().hex
    a.controller.reserve(0, token)

    def failed_write(*args, **kwargs):
        raise OSError("publication unavailable")

    monkeypatch.setattr("serving.controller.publish_serving_evidence", failed_write)
    assert a.controller.admit(token, uuid4().hex) is False
    assert not a.path.exists()


def test_store_loss_and_clock_rollback_withdraw_local_evidence(
    fleet, activity_redis, monkeypatch,
):
    _, clock, a, b = fleet
    plan(a, {"a": 1, "b": 1})
    a.spawn(0, activity_redis)
    b.spawn(0, activity_redis)
    a.tick()
    b.tick()

    def unavailable(*args, **kwargs):
        raise psycopg.OperationalError("store unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("serving.controller.psycopg.connect", unavailable)
        with pytest.raises(psycopg.OperationalError):
            a.tick()
    assert not a.path.exists()
    clock.value -= 1
    with pytest.raises(ControllerError, match="clock disagreement"):
        b.tick()
    assert not b.path.exists()


def test_failed_boundary_publication_withholds_day_from_peer(
    fleet, database_url, activity_redis, monkeypatch,
):
    day, clock, a, b = fleet
    plan(a, {"a": 1, "b": 1})
    a.spawn(0, activity_redis)
    b.spawn(0, activity_redis)
    a.tick()
    b.tick()
    end = day + DAY
    elapse_idle_period(database_url, clock, end + 12)
    a.tick()
    b.tick()
    clock.value = end + 16
    b.tick()
    assert not b.observe().intervals(day)

    def failed_write(*args, **kwargs):
        raise OSError("snapshot volume unavailable")

    with monkeypatch.context() as patch:
        patch.setattr("serving.controller.publish_serving_evidence", failed_write)
        with pytest.raises(OSError, match="snapshot volume"):
            a.tick()
    assert not a.path.exists()
    b.tick()
    assert not b.observe().coverage_verified
    assert not b.observe().intervals(day)


def test_missing_planned_slot_times_out_even_when_parent_keeps_polling(fleet, activity_redis):
    _, clock, a, b = fleet
    plan(a, {"a": 1, "b": 2})
    a.spawn(0, activity_redis)
    b.spawn(0, activity_redis)
    for _ in range(7):
        a.tick()
        b.tick()
        assert not b.observe().coverage_verified
        clock.value += 10
    b.spawn(1, activity_redis)
    a.tick()
    b.tick()
    assert not b.observe().coverage_verified
