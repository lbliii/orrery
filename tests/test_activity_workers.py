"""Worker-local resolve activity lifecycle and the trusted admission boundary."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import pytest
from chirp.testing import TestClient
from pounce.asgi.lifespan import run_lifespan
from pounce.config import ServerConfig

from sky.activity import ResolveActivity
from sky.activity_storage import DAY, ActivityStorage
from sky.activity_workers import ActivityWorkers, explicit_single_worker
from tests.test_resolve_activity import activity_redis  # noqa: F401
from tests.test_sky_vitals import _modern_mcp_headers, _modern_mcp_params

pytestmark = pytest.mark.issue(625)


class Authority:
    """Test double for evidence authored by an independent serving controller."""

    def __init__(self, path, storage):
        self.path = path
        self.storage = storage
        self.since = time.time() - DAY
        self.workers = set()
        self.grants = []
        self.started = []
        self.released = []
        self.lock = threading.Lock()

    def publish(self):
        snapshot = {
            "reporting_since": self.since,
            "workers": sorted(self.workers),
            "closed_days": {},
            "builtins": {"orrery/world-time": ["generation", self.since]},
        }
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(snapshot))
        temp.replace(self.path)

    async def admit(self, worker_id):
        with self.lock:
            assert worker_id not in self.grants
            self.grants.append(worker_id)
            self.workers.add(worker_id)
            self.publish()
        return True

    async def ready(self, worker_id):
        with self.lock:
            self.started.append(worker_id)

    async def release(self, worker_id, drained_at):
        day = int(drained_at // DAY) * DAY
        watermark = self.storage.redis.hget(self.storage._day(day), f"w:{worker_id}")
        with self.lock:
            self.released.append((worker_id, drained_at, watermark))
            self.workers.remove(worker_id)
            self.publish()


@pytest.fixture
def authority(monkeypatch, tmp_path, activity_redis):  # noqa: F811
    path = tmp_path / "evidence.json"
    monkeypatch.setenv("ORRERY_PUBLIC_RESOLVE_ACTIVITY", "1")
    redis_socket = activity_redis.redis.connection_pool.connection_kwargs["path"]
    monkeypatch.setenv("REDIS_URL", f"unix://{redis_socket}")
    monkeypatch.setenv("ORRERY_ACTIVITY_SERVING_EVIDENCE", str(path))
    monkeypatch.delenv("ORRERY_ACTIVITY_WORKER", raising=False)
    return Authority(path, activity_redis)


async def test_thread_workers_and_reused_loops_get_fresh_independent_recorders(authority):
    workers = ActivityWorkers(tuple, controller=lambda: authority)
    barrier = threading.Barrier(2, timeout=5)

    async def serve():
        await workers.startup()
        try:
            recorder = workers.current()
            assert recorder is not None
            assert recorder._task.get_loop() is asyncio.get_running_loop()

            async def read(_request):
                return await asyncio.to_thread(workers.current)

            assert await workers.bind_request(None, read) is recorder
            assert await asyncio.to_thread(workers.current) is None
            await asyncio.to_thread(barrier.wait)
            assert workers.current() is recorder
            return recorder
        finally:
            await workers.shutdown()
            assert workers.current() is None

    def run():
        return asyncio.run(serve())

    with ThreadPoolExecutor(2) as pool:
        loop = asyncio.get_running_loop()
        a, b = await asyncio.gather(*(loop.run_in_executor(pool, run) for _ in range(2)))

    assert a._worker != b._worker
    assert a.storage is not b.storage
    assert a._task.done() and b._task.done()
    assert workers.current() is None
    for worker_id, drained_at, watermark in authority.released:
        started, through = map(float, json.loads(watermark))
        assert started <= drained_at <= through
        assert worker_id in {a._worker, b._worker}
    assert len(authority.released) == 2

    for _ in range(2):
        await workers.startup()
        assert workers.current() is not None
        await workers.shutdown()
    assert len(set(authority.grants)) == 4
    assert sorted(authority.started) == sorted(authority.grants)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="requires POSIX fork")
def test_workers_start_independently_after_fork(authority):
    script = """
import asyncio
import json
import os
from pathlib import Path

from sky.activity_workers import ActivityWorkers


class Controller:
    async def admit(self, worker_id):
        path = Path(os.environ["ORRERY_ACTIVITY_SERVING_EVIDENCE"])
        path.write_text(json.dumps({
            "reporting_since": 0, "workers": [worker_id], "closed_days": {}, "builtins": {},
        }))
        return True

    async def ready(self, worker_id):
        pass

    async def release(self, worker_id, drained_at):
        pass


workers = ActivityWorkers(tuple, controller=Controller)
assert workers.current() is None


async def serve():
    assert workers.current() is None
    await workers.startup()
    recorder = workers.current()
    assert recorder is not None
    print(recorder._worker, flush=True)
    await workers.shutdown()
    assert workers.current() is None


for _ in range(2):
    child = os.fork()
    if child == 0:
        asyncio.run(serve())
        os._exit(0)
    _, status = os.waitpid(child, 0)
    assert os.waitstatus_to_exitcode(status) == 0
    assert workers.current() is None
"""
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=10, check=False
    )
    assert result.returncode == 0, result.stderr
    first, second = result.stdout.splitlines()
    assert first != second


@pytest.mark.parametrize("outcome", ["off", "absent", "denied", "fault", "unlisted", "ready-fault"])
async def test_unavailable_admission_never_exposes_an_activity(authority, monkeypatch, outcome):
    calls = []

    class UnavailableAuthority:
        async def admit(self, worker_id):
            calls.append("admit")
            if outcome == "fault":
                raise OSError("controller offline")
            if outcome == "ready-fault":
                return await authority.admit(worker_id)
            return outcome == "unlisted"

        async def ready(self, worker_id):
            calls.append("ready")
            raise OSError("notification failed")

        async def release(self, worker_id, drained_at):
            calls.append("release")

    if outcome == "off":
        monkeypatch.delenv("ORRERY_PUBLIC_RESOLVE_ACTIVITY")
    factory = UnavailableAuthority if outcome != "absent" else lambda: None
    workers = ActivityWorkers(tuple, controller=factory)
    await workers.startup()
    assert workers.current() is None
    await workers.shutdown()
    assert calls == {
        "off": [],
        "absent": [],
        "denied": ["admit"],
        "fault": ["admit"],
        "unlisted": ["admit"],
        "ready-fault": ["admit", "ready"],
    }[outcome]


async def test_static_identity_requires_explicit_single_worker(authority, monkeypatch):
    monkeypatch.setenv("ORRERY_ACTIVITY_WORKER", "externally-managed")
    authority.workers.add("externally-managed")
    authority.publish()
    workers = ActivityWorkers(tuple, static_allowed=lambda: explicit_single_worker(0))

    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    await workers.startup()
    assert workers.current() is None

    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    await workers.startup()
    assert workers.current() is None
    assert not explicit_single_worker(2)

    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    await workers.startup()
    assert workers.current()._worker == "externally-managed"
    await workers.shutdown()

    await workers.startup()
    assert workers.current() is None


async def test_failed_initial_checkpoint_never_reports_ready(authority, monkeypatch):
    boundary = int(time.time() // 60) * 60

    class BoundaryClockActivity(ResolveActivity):
        def __init__(self, *args):
            super().__init__(*args, clock=lambda: boundary)

    def fail_begin(*_args, **_kwargs):
        raise OSError("activity storage offline")

    monkeypatch.setattr("sky.activity_workers.ResolveActivity", BoundaryClockActivity)
    monkeypatch.setattr(ActivityStorage, "begin", fail_begin)
    workers = ActivityWorkers(tuple, controller=lambda: authority)
    await workers.startup()
    assert len(authority.grants) == 1
    assert authority.started == []
    assert workers.current() is None
    await workers.shutdown()
    assert authority.released == []


async def test_failed_final_checkpoint_prevents_release(authority, monkeypatch):
    workers = ActivityWorkers(tuple, controller=lambda: authority)
    await workers.startup()
    recorder = workers.current()
    assert recorder is not None

    def fail_checkpoint(*_args):
        raise OSError("final watermark unavailable")

    monkeypatch.setattr(recorder.storage, "checkpoint", fail_checkpoint)
    await workers.shutdown()
    assert authority.released == []
    assert workers.current() is None


async def test_pending_completion_prevents_clean_release(authority):
    from catalog.models import ResolveRecord

    workers = ActivityWorkers(tuple, controller=lambda: authority)
    await workers.startup()
    recorder = workers.current()
    assert recorder is not None
    record = ResolveRecord("orrery/world-time", "https://example.invalid/mcp", "sha256:fixture")
    assert recorder.capture(record, recorder.observe()) is not None
    await workers.shutdown()
    assert authority.released == []
    assert workers.current() is None


@asynccontextmanager
async def serving_worker(app):
    async def unused(*_args):
        raise AssertionError("unexpected worker lifecycle I/O")

    await app({"type": "pounce.worker.startup", "worker_id": 0, "generation": 0}, unused, unused)
    try:
        yield TestClient(app)
    finally:
        await app({"type": "pounce.worker.shutdown", "worker_id": 0}, unused, unused)


@pytest.mark.parametrize("hung_callback", ["admit", "ready"])
async def test_hanging_controller_leaves_public_mcp_available(
    example_app, authority, monkeypatch, hung_callback
):
    async def hung(*_args):
        await asyncio.Future()

    workers = sys.modules["orrery_app_under_test"].activity_workers
    workers.controller = lambda: authority
    monkeypatch.setattr(authority, hung_callback, hung)
    monkeypatch.setattr("sky.activity_workers._ADMISSION_TIMEOUT", 0.01)
    async with asyncio.timeout(2), serving_worker(example_app) as client:
        assert workers.current() is None
        response = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "method": "tools/call",
                "id": 1,
                "params": _modern_mcp_params(
                    name="resolve_name", arguments={"name": "orrery/world-time"}
                ),
            },
            headers=_modern_mcp_headers("tools/call", "resolve_name"),
        )
        assert response.status == 200
        assert "resolved" in response.text
    assert authority.released == []


async def test_app_supervisor_holds_no_recorder_and_all_consumers_use_worker(
    example_app, authority, monkeypatch
):
    module = sys.modules["orrery_app_under_test"]
    workers = module.activity_workers
    workers.controller = lambda: authority
    monkeypatch.setenv("ORRERY_SHOW_WEEKLY_INTEREST", "1")

    async with run_lifespan(example_app, ServerConfig()):
        assert workers.current() is None
        assert authority.grants == []
        assert not authority.path.exists()
        async with serving_worker(example_app) as client:
            recorder = workers.current()
            assert recorder is not None
            assert recorder._worker in authority.started

            names_seen = []
            weekly = recorder.weekly

            def weekly_projection(names):
                names_seen.append(names)
                return weekly(names)

            monkeypatch.setattr(recorder, "weekly", weekly_projection)
            stars = await client.get("/stars?activity=weekly")
            assert stars.status == 200
            assert any("orrery/world-time" in names for names in names_seen)

            for i in range(3):
                response = await client.post(
                    "/mcp",
                    json={
                        "jsonrpc": "2.0",
                        "method": "tools/call",
                        "id": i + 1,
                        "params": _modern_mcp_params(
                            name="resolve_name", arguments={"name": "orrery/world-time"}
                        ),
                    },
                    headers=_modern_mcp_headers("tools/call", "resolve_name"),
                )
                assert response.status == 200
                assert "resolved" in response.text

            vitals = await client.get("/api/sky/vitals")
            assert vitals.json["activity"]["top_resolved_7d"] == [
                {"name": "orrery/world-time", "resolves": 3}
            ]
        assert workers.current() is None
        assert authority.released[0][0] == recorder._worker

        # A Pounce slot can be reused, including while the ASGI parent remains alive.
        async with serving_worker(example_app):
            assert workers.current()._worker != recorder._worker

    assert len(authority.grants) == len(authority.released) == 2
