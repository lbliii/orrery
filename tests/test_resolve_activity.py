"""Public resolve transport and weekly activity integration (#562)."""

from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from os import environ
from pathlib import Path

import pytest
from chirp.testing import TestClient
from redis import Redis, RedisError

from catalog import CATALOG, ResolveRecord
from sky.activity import ResolveActivity, ServingEvidence
from sky.activity_storage import DAY, GRACE, PREFIX, ActivityStorage, PublicationActivity
from tests.test_sky_vitals import _modern_mcp_headers, _modern_mcp_params

_NAME = "example/synthetic"
_WORKER = "worker-a"


@pytest.fixture
def activity_redis():
    server = shutil.which("redis-server")
    if not server:
        if environ.get("ORRERY_TEST_REDIS_REQUIRED") == "1":
            pytest.fail("isolated activity integration needs redis-server")
        pytest.skip("isolated activity integration needs redis-server")
    directory = environ.get("ORRERY_TEST_REDIS_TMPDIR", "/tmp")
    with tempfile.TemporaryDirectory(prefix="ra-", dir=directory) as tmp:
        socket = Path(tmp) / "r.sock"
        process = subprocess.Popen(
            [
                server,
                "--port",
                "0",
                "--unixsocket",
                str(socket),
                "--unixsocketperm",
                "700",
                "--save",
                "",
                "--appendonly",
                "no",
                "--dir",
                tmp,
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
        )
        client = Redis(unix_socket_path=str(socket), decode_responses=True, socket_timeout=0.2)
        try:
            for _ in range(100):
                try:
                    if client.ping():
                        break
                except RedisError:
                    if process.poll() is not None:
                        pytest.fail("isolated redis-server stopped before accepting connections")
                    time.sleep(0.02)
            else:
                pytest.fail("isolated redis-server failed to start")
            yield ActivityStorage(client)
        finally:
            client.close()
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


@dataclass
class Clock:
    value: float

    def __call__(self) -> float:
        return self.value


def _record(name: str = _NAME, **kwargs) -> ResolveRecord:
    return ResolveRecord(name, "https://example.invalid/mcp", "sha256:synthetic", **kwargs)


def _activity(
    storage: ActivityStorage,
    clock: Clock,
    records: list[ResolveRecord],
    *,
    worker: str = _WORKER,
    workers: frozenset[str] = frozenset({_WORKER}),
    since: float | None = None,
):
    start = clock.value if since is None else since
    intervals = {}
    publications = {
        record.name: PublicationActivity(record.name, f"generation-{index}", start)
        for index, record in enumerate(records)
    }
    evidence = ServingEvidence(start, workers, intervals, publications)
    activity = ResolveActivity(
        storage,
        lambda: tuple(records),
        lambda: evidence,
        worker,
        clock=clock,
        monotonic=clock,
    )
    activity.start()
    return activity, evidence


def _today() -> int:
    return int(time.time() // DAY) * DAY


def _close(activity, evidence, clock, day, intervals=None):
    evidence.closed_days[day] = intervals or ((_WORKER, day, day + DAY),)
    clock.value = day + DAY
    activity.checkpoint()
    clock.value += GRACE
    activity.checkpoint()


@pytest.mark.issue(562)
def test_utc_windows_empty_days_quarantine_and_gap(activity_redis):
    today = _today()
    first = today - 15 * DAY
    clock = Clock(first)
    record = _record()
    activity, evidence = _activity(activity_redis, clock, [record])
    for index in range(14):
        day = first + index * DAY
        clock.value = day + (0 if not index else GRACE)
        if index == 7:
            for _ in range(3):
                activity.completed(record)
        _close(activity, evidence, clock, day)
    comparison = activity.weekly({_NAME})[_NAME]
    assert (comparison.previous.state, comparison.previous.count) == ("complete", 0)
    assert comparison.recent.state == "complete"
    assert (comparison.recent.count, comparison.delta) == (3, 3)

    # Current UTC day is outside both windows.
    activity.completed(record)
    assert activity.weekly({_NAME})[_NAME] == comparison
    assert activity_redis.quarantine(first + 7 * DAY, evidence.builtins[_NAME])
    assert activity.weekly({_NAME})[_NAME].recent.state == "quarantined"
    activity_redis.redis.delete(f"{PREFIX}day:{first + 8 * DAY}")
    activity_redis.redis.delete(f"{PREFIX}day:{first + 7 * DAY}")
    assert activity.weekly({_NAME})[_NAME].recent.state == "gap"


@pytest.mark.issue(562)
def test_concurrent_writes_and_graceful_restart_require_full_roster(activity_redis):
    today = _today() - DAY
    clock = Clock(today)
    record = _record()
    workers = frozenset({_WORKER, "worker-b", "worker-c"})
    activity, evidence = _activity(activity_redis, clock, [record], workers=workers)
    b = ResolveActivity(
        activity_redis,
        lambda: (record,),
        lambda: evidence,
        "worker-b",
        clock=clock,
        monotonic=clock,
    )
    clock.value += 40
    b.start()
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda index: (activity if index % 2 else b).completed(record), range(40)))

    restart_at = today + 120
    clock.value = restart_at
    activity.checkpoint(final=True)
    c = ResolveActivity(
        activity_redis,
        lambda: (record,),
        lambda: evidence,
        "worker-c",
        clock=clock,
        monotonic=clock,
    )
    c.start()
    c.completed(record)
    c.completed(record)
    evidence.closed_days[today] = (
        (_WORKER, today, restart_at),
        ("worker-b", today + 40, today + DAY),
        ("worker-c", restart_at, today + DAY),
    )
    clock.value = today + DAY
    c.checkpoint()
    assert activity_redis.read_days([today], (evidence.builtins[_NAME],))[0][0] is None
    clock.value += 60
    b.checkpoint()
    assert activity_redis.read_days([today], (evidence.builtins[_NAME],))[0][:4] == [
        "complete",
        None,
        "42",
        None,
    ]


@pytest.mark.issue(562)
def test_missing_worker_and_evicted_day_cannot_be_certified(activity_redis):
    today = _today() - DAY
    clock = Clock(today)
    record = _record()
    activity, evidence = _activity(activity_redis, clock, [record])
    activity.completed(record)
    old_nonce = activity_redis.begin(today, create=False)
    activity_redis.redis.delete(f"{PREFIX}day:{today}")
    assert activity_redis.begin(today, create=True) != old_nonce
    _close(
        activity,
        evidence,
        clock,
        today,
        ((_WORKER, today, today + DAY), ("lost-worker", today, today + DAY)),
    )
    assert activity_redis.read_days([today], (evidence.builtins[_NAME],))[0][0] is None


@pytest.mark.issue(562)
def test_delisting_fences_an_inflight_write_and_relisting_starts_fresh(activity_redis):
    now = time.time()
    day = int(now // DAY) * DAY
    clock = Clock(now)
    record = _record()
    records = [record]
    activity, evidence = _activity(activity_redis, clock, records)
    sample = evidence.builtins[_NAME]
    stale_nonce = activity_redis.begin(day, create=False)
    if stale_nonce is None:
        stale_nonce = activity_redis.begin(day, create=True)
    for _ in range(3):
        activity.completed(record)
    assert activity.top_resolved() == [{"name": _NAME, "resolves": 3}]
    records[:] = [replace(record, visibility="private")]
    assert activity.top_resolved() is None
    activity.purge_revoked()
    assert activity_redis.record(day, stale_nonce, sample, clock.value)
    assert activity_redis.legacy(now) == []
    assert not activity_redis.tracked(now)
    assert activity_redis.read_days([day], (sample,))[0][2] is None

    clock.value += 1
    records[:] = [record]
    evidence.builtins[_NAME] = PublicationActivity(_NAME, "new-generation", clock.value)
    activity.completed(record)
    activity.completed(record)
    assert activity.top_resolved() is None
    assert activity.weekly({_NAME})[_NAME].recent.state == "unknown"


@pytest.mark.issue(562)
async def test_public_mcp_counts_canonical_success_and_preserves_wire(
    example_app,
    activity_redis,
    monkeypatch,
):
    module = sys.modules["orrery_app_under_test"]
    name = "orrery/world-time"
    record = CATALOG.get(name)
    assert record is not None
    now = time.time()
    records = CATALOG.all()
    private = _record("synthetic/hidden", visibility="private")
    newcomer = _record("synthetic/newcomer", index_tier="newcomer")
    CATALOG.reload((*records, private, newcomer))
    activity, _evidence = _activity(
        activity_redis,
        Clock(now),
        [record, private, newcomer],
    )
    activity._catalog = CATALOG.activity_public_stars
    monkeypatch.setattr(module, "resolve_activity", activity)

    def resolve_json(target, index=1):
        return {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "id": index,
            "params": _modern_mcp_params(name="resolve_name", arguments={"name": target}),
        }

    try:
        async with TestClient(example_app) as client:
            for index, target in enumerate((name, f"{name}@{record.content_digest}")):
                response = await client.post(
                    "/mcp",
                    json=resolve_json(target, index),
                    headers=_modern_mcp_headers("tools/call", "resolve_name"),
                )
                assert response.status == 200
                assert "publication_activity" not in response.text
            legacy_body = resolve_json("WORLD-TIME")
            legacy_body["params"].pop("_meta")
            legacy = await client.post("/mcp", json=legacy_body)
            assert legacy.status == 200 and "resolved" in legacy.text
            for target in (
                "synthetic/hidden",
                "synthetic/newcomer",
                "synthetic/absent",
                f"{name}@nonmatching",
                "acme/launch-gate",
            ):
                await client.post(
                    "/mcp",
                    json=resolve_json(target),
                    headers=_modern_mcp_headers("tools/call", "resolve_name"),
                )
            monkeypatch.setitem(
                module._dogfood_mcp._tools, "resolve_name", module.app.tools.get("resolve_name")
            )
            dogfood = await client.post("/mcp/dogfood", json=legacy_body)
            assert dogfood.status == 200 and "resolved" in dogfood.text
            await client.get(f"/api/resolve?name={name}")
            await module.app.tools.call_tool("resolve_name", {"name": name})
            response = await client.get("/api/sky/vitals")
            assert response.header("Cache-Control") == "no-store"
            assert response.json["activity"]["top_resolved_7d"] == [{"name": name, "resolves": 3}]

            def failed_record(*_args):
                raise RedisError("synthetic write uncertainty")

            monkeypatch.setattr(activity_redis, "record", failed_record)
            response = await client.post(
                "/mcp",
                json=resolve_json(name),
                headers=_modern_mcp_headers("tools/call", "resolve_name"),
            )
            assert response.status == 200
            assert "resolved" in response.text
            assert activity.top_resolved() is None
    finally:
        CATALOG.reload(records)


def test_project_generation_metadata_is_not_serialized():
    since = datetime.now(UTC)
    record = _record(index_tier="project", publication_activity=("generation", since))
    assert "publication_activity" not in record.as_dict()


@pytest.mark.issue(562)
def test_pending_completion_blocks_midnight_watermark_until_commit(activity_redis):
    day = _today() - DAY
    clock = Clock(day)
    record = _record()
    activity, evidence = _activity(activity_redis, clock, [record])
    clock.value = day + DAY - 1
    pending = activity.capture(record, evidence)
    assert pending is not None
    evidence.closed_days[day] = ((_WORKER, day, day + DAY),)

    clock.value = day + DAY + 10
    activity.checkpoint()
    publication = evidence.builtins[_NAME]
    assert activity_redis.read_days([day], (publication,))[0][:3] == [None, None, None]

    activity.flush([pending])
    activity.checkpoint()
    assert activity_redis.read_days([day], (publication,))[0][:3] == ["complete", None, "1"]
    assert activity_redis.read_days([day + DAY], (publication,))[0][2] is None


@pytest.mark.issue(562)
def test_worker_missing_only_during_completion_invalidates_day(activity_redis, monkeypatch):
    day = _today() - DAY
    clock = Clock(day)
    record = _record()
    activity, evidence = _activity(activity_redis, clock, [record])
    pending = activity.capture(record, evidence)
    assert pending is not None
    with monkeypatch.context() as missing:
        missing.setattr(activity, "_evidence", lambda: replace(evidence, workers=frozenset()))
        activity.flush([pending])
    _close(activity, evidence, clock, day)
    assert activity_redis.read_days([day], (evidence.builtins[_NAME],))[0][:3] == [
        None,
        "1",
        None,
    ]


@pytest.mark.issue(562)
def test_legacy_top_five_order_and_overflow(activity_redis, monkeypatch):
    monkeypatch.setattr("sky.activity_storage.LEGACY_CAP", 30)
    clock = Clock(time.time())
    records = [_record(f"example/synthetic-{index}") for index in range(8)]
    activity, _evidence = _activity(activity_redis, clock, records)
    for index, record in enumerate(reversed(records)):
        for _ in range(4 if index == 7 else 2 if index == 0 else 3):
            activity.completed(record)
    assert activity.top_resolved() == [
        {"name": records[0].name, "resolves": 4},
        *({"name": record.name, "resolves": 3} for record in records[1:5]),
    ]
    for _ in range(7):
        activity.completed(records[0])
    assert activity.top_resolved() is None


def test_bad_redis_url_disables_activity(monkeypatch):
    monkeypatch.setenv("ORRERY_PUBLIC_RESOLVE_ACTIVITY", "1")
    monkeypatch.setenv("ORRERY_ACTIVITY_SERVING_EVIDENCE", "synthetic-evidence.json")
    monkeypatch.setenv("ORRERY_ACTIVITY_WORKER", _WORKER)
    monkeypatch.setenv("REDIS_URL", "invalid-redis-url")
    assert ResolveActivity.from_env(tuple) is None


@pytest.mark.issue(562)
def test_weekly_low_counts_are_suppressed_with_explicit_unknown_prior(activity_redis):
    first = _today() - 8 * DAY
    clock = Clock(first)
    one, two = _record("example/one"), _record("example/two")
    activity, evidence = _activity(activity_redis, clock, [one, two])
    activity.completed(one)
    activity.completed(two)
    activity.completed(two)
    for index in range(7):
        day = first + index * DAY
        _close(activity, evidence, clock, day)

    weeks = activity.weekly({one.name, two.name})
    for comparison in weeks.values():
        assert (comparison.recent.state, comparison.recent.count) == ("suppressed", None)
        assert (comparison.previous.state, comparison.delta) == ("unknown", None)
