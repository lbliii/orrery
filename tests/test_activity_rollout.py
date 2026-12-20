"""Production Pounce process checks with disposable PostgreSQL and Redis."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from secrets import token_hex
from unittest.mock import patch

import psycopg
import pytest

from catalog.sync import build_star_records
from serving.controller import ServingController
from sky.activity import read_serving_evidence
from stars.builtins import build_direct_skills, builtin_registry
from tests.test_project_identity import database_url as database_url
from tests.test_resolve_activity import activity_redis as activity_redis
from tests.test_sky_vitals import _modern_mcp_headers, _modern_mcp_params

pytestmark = pytest.mark.issue(630)
_ROOT = Path(__file__).resolve().parents[1]
_PUBLIC_STAR = "orrery/world-time"
_HTTP_LOOKUP = f"/api/resolve?name={_PUBLIC_STAR}"
_STARTUP_TIMEOUT = 25
_SHUTDOWN_TIMEOUT = 15


@dataclass
class Host:
    process: subprocess.Popen
    port: int
    evidence: Path
    stopped: bool = field(init=False, default=False)

    def request(self, method, endpoint, *, body=None, headers=None):
        connection = HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            connection.request(method, endpoint, body=body, headers=headers or {})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def resolve(self, name=_PUBLIC_STAR, *, outcome="resolved"):
        status, response = self.request(
            "POST",
            "/mcp",
            body=json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "tools/call",
                    "params": _modern_mcp_params(name="resolve_name", arguments={"name": name}),
                }
            ),
            headers=_modern_mcp_headers("tools/call", "resolve_name"),
        )
        assert status == 200
        if response.get("id") != 1 or "error" in response:
            pytest.fail("MCP transport rejected the resolve request", pytrace=False)
        try:
            result = response["result"]
            envelope = result.get("structuredContent") or json.loads(result["content"][0]["text"])
            if envelope["status"] == "error":
                state = envelope["error"]["code"]
            else:
                payload = envelope["payload"]
                state = payload["status"]
                if payload.get("name") != name or not payload.get("endpoint", "").startswith(
                    "mcp://"
                ):
                    pytest.fail("Resolve did not return the requested record", pytrace=False)
        except IndexError, KeyError, TypeError, ValueError:
            pytest.fail("Resolve returned an invalid MCP envelope", pytrace=False)
        if state != outcome:
            pytest.fail(f"Resolve did not return the expected {outcome} outcome", pytrace=False)

    def until(self, check, *, description):
        deadline = time.monotonic() + _STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            exit_code = self.process.poll()
            if exit_code is not None:
                pytest.fail(f"Production host exited with status {exit_code} while {description}")
            result = check()
            if result:
                return result
            time.sleep(0.05)
        pytest.fail(f"Timed out while {description}")

    def roster(self, predicate):
        def snapshot():
            try:
                evidence = read_serving_evidence(self.evidence)
            except OSError, ValueError:
                return None
            return evidence if predicate(evidence) else None

        return self.until(snapshot, description="waiting for a serving evidence update")

    def wait_for_http(self):
        def lookup():
            try:
                status, _ = self.request("GET", _HTTP_LOOKUP)
                return status == 200
            except OSError, HTTPException:
                return False

        self.until(lookup, description="waiting for the public HTTP listener")

    def stop(self):
        if self.stopped:
            return self.process.returncode
        if self.process.poll() is None:
            self.process.terminate()
        try:
            return self.process.wait(timeout=_SHUTDOWN_TIMEOUT)
        finally:
            # Reap the process group even if the supervisor died before its workers.
            with suppress(ProcessLookupError):
                os.killpg(self.process.pid, signal.SIGKILL)
            self.process.wait(timeout=5)
            self.stopped = True


@dataclass
class LocalHosts:
    directory: Path
    environment: dict[str, str] = field(repr=False)
    database_url: str | None = field(default=None, repr=False)

    def launch(self, deployment, workers):
        return launch_host(
            self.environment, self.directory, deployment, workers, database_url=self.database_url
        )

    def connect(self):
        return psycopg.connect(self.database_url, connect_timeout=3)


@pytest.fixture
def rollout(tmp_path, activity_redis):
    sandbox = tmp_path / "host-home"
    sandbox.mkdir()
    redis_socket = activity_redis.redis.connection_pool.connection_kwargs["path"]
    environment = {
        "PATH": os.defpath,
        "HOME": str(sandbox),
        "TMPDIR": str(sandbox),
        "PYTHONDONTWRITEBYTECODE": "1",
        "OBJC_DISABLE_INITIALIZE_FORK_SAFETY": "YES",  # Pounce uses fork on macOS.
        "CHIRP_ENV": "production",
        "CHIRP_DEBUG": "0",
        "CHIRP_HOST": "127.0.0.1",
        "CHIRP_SECRET_KEY": token_hex(32),
        "ORRERY_SKIP_PUBLISH": "1",
        "ORRERY_ARTIFACT_BACKEND": "memory",
        "ORRERY_PUBLIC_ORIGIN": "https://orrery.invalid",
        "ORRERY_MCP_HOST": "orrery.invalid",
        "ORRERY_PUBLIC_RESOLVE_ACTIVITY": "1",
        "ORRERY_CPU_PRIVATE_KEY": token_hex(32),
        "ORRERY_CPU_KEY_ID": "rehearsal-cpu",
        "ORRERY_STAR_PRIVATE_KEY": token_hex(32),
        "ORRERY_STAR_KEY_ID": "rehearsal-star",
        "REDIS_URL": f"unix://{redis_socket}",
    }
    return LocalHosts(tmp_path, environment)


@pytest.fixture
def fleet(rollout, database_url):
    rollout.database_url = database_url
    return rollout


@pytest.fixture
def plan_fleet(fleet):
    with patch.dict(os.environ, fleet.environment, clear=True):
        registry = builtin_registry()
        records = build_star_records(registry, build_direct_skills(registry))
    expected = frozenset(star.name for star in registry if star.kind == "star")
    controller = ServingController(
        fleet.database_url, "operator", fleet.directory / "operator.json"
    )

    def plan(deployments, revision):
        return controller.plan(
            deployments,
            revision=revision,
            records=records,
            expected_builtins=expected,
            exclusive=True,
        )

    return plan


@contextmanager
def launch_host(env, tmp_path, deployment, workers, *, database_url=None):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    evidence = tmp_path / f"{deployment}.json"
    child_env = {
        **env,
        "CHIRP_PORT": str(port),
        "PORT": str(port),
        "WEB_CONCURRENCY": str(workers),
        "ORRERY_ACTIVITY_DEPLOYMENT": deployment,
        "ORRERY_ACTIVITY_SERVING_EVIDENCE": str(evidence),
    }
    if database_url is not None:
        child_env["DATABASE_URL"] = database_url
    process = subprocess.Popen(
        [sys.executable, "app.py"],
        cwd=_ROOT,
        env=child_env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    host = Host(process, port, evidence)
    try:
        yield host
    finally:
        host.stop()


def _children(parent):
    output = subprocess.check_output(["ps", "-A", "-o", "pid=,ppid="], text=True, timeout=3)
    return {
        pid
        for pid, ppid in (map(int, row.split()) for row in output.splitlines())
        if ppid == parent
    }


def _completion_count(storage):
    events = storage.legacy(time.time())
    if events is None or any(name != _PUBLIC_STAR for name, _generation, _day in events):
        pytest.fail("Unexpected or unavailable rolling activity", pytrace=False)
    return len(events)


def test_eight_workers_count_eligible_resolves_across_crash(
    fleet,
    activity_redis,
    plan_fleet,
):
    epoch = plan_fleet({"first": 8}, 1)
    with fleet.launch("first", 8) as host:
        initial = host.roster(
            lambda evidence: evidence.coverage_verified and len(evidence.workers) == 8
        )
        children = _children(host.process.pid)
        assert len(children) == 8
        for _ in range(8):
            host.resolve()
        assert _completion_count(activity_redis) == 8
        host.resolve("orrery/rehearsal-missing", outcome="not_found")
        host.resolve("acme/release-gate")  # Private, open demo namespace.
        assert host.request("GET", _HTTP_LOOKUP)[0] == 200
        assert _completion_count(activity_redis) == 8

        # Kill an actual child, with no shutdown hook or final checkpoint.
        os.kill(min(children), signal.SIGKILL)
        replacement = host.roster(
            lambda evidence: (
                len(evidence.workers) == 8 and len(evidence.workers - initial.workers) == 1
            )
        )
        (crashed,) = initial.workers - replacement.workers
        (new_worker,) = replacement.workers - initial.workers
        assert not replacement.coverage_verified
        assert replacement.reporting_since == epoch
        closed_days = len(replacement.closed_days)
        assert closed_days == 0
        with fleet.connect() as conn:
            host.until(
                lambda: (
                    conn.execute(
                        """SELECT observed FROM serving_controller_slots
                       WHERE worker = %s AND ready_at IS NOT NULL""",
                        (new_worker,),
                    ).fetchone()
                    == (True,)
                ),
                description="waiting for the parent to observe the replacement listener",
            )
        replacement_count = len(_children(host.process.pid) - children)
        assert replacement_count == 1

        for _ in range(8):
            host.resolve()
        assert _completion_count(activity_redis) == 16
        status, vitals = host.request("GET", "/api/sky/vitals")
        assert status == 200
        exposes_top = "top_resolved_7d" in vitals["activity"]
        assert not exposes_top
        assert host.stop() == 0

    with fleet.connect() as conn:
        uncertain, released = conn.execute(
            """SELECT uncertain_since IS NOT NULL,
                      EXISTS (SELECT 1 FROM serving_controller_slots
                              WHERE worker = worker_id AND released_at IS NOT NULL)
               FROM serving_ledger_workers WHERE worker_id = %s""",
            (crashed,),
        ).fetchone()
        assert uncertain and not released
        assert conn.execute("SELECT failed FROM serving_controller_state").fetchone() == (True,)
        assert not conn.execute("SELECT 1 FROM serving_ledger_days").fetchall()


def test_two_live_replicas_handoff_without_breaking_coverage(
    fleet,
    activity_redis,
    plan_fleet,
):
    epoch = plan_fleet({"first": 2}, 1)
    with fleet.launch("first", 2) as old:
        initial = old.roster(
            lambda evidence: evidence.coverage_verified and len(evidence.workers) == 2
        )
        old.resolve()
        assert plan_fleet({"first": 2, "second": 2}, 2) == epoch
        with fleet.launch("second", 2) as new:
            overlap = new.roster(
                lambda evidence: evidence.coverage_verified and len(evidence.workers) == 4
            )
            retained_original_workers = initial.workers < overlap.workers
            assert retained_original_workers
            old.resolve()
            new.resolve()
            assert old.stop() == 0
            assert plan_fleet({"second": 2}, 3) == epoch
            final_roster = new.roster(
                lambda evidence: (
                    evidence.coverage_verified
                    and evidence.workers == overlap.workers - initial.workers
                )
            )
            assert final_roster.reporting_since == epoch
            new.resolve()
            assert _completion_count(activity_redis) == 4

            with fleet.connect() as conn:
                latest_successor, earliest_drain, clean = conn.execute(
                    """SELECT max(admitted_at) FILTER (WHERE worker_id = ANY(%s)),
                              min(ended_at) FILTER (WHERE worker_id = ANY(%s)),
                              count(*) = 4 AND count(uncertain_since) = 0
                       FROM serving_ledger_workers""",
                    (list(final_roster.workers), list(initial.workers)),
                ).fetchone()
                assert clean and latest_successor < earliest_drain


def test_missing_controller_keeps_exact_public_resolution_available(
    activity_redis,
    rollout,
):
    with rollout.launch("unconfigured", 1) as host:
        host.wait_for_http()
        host.resolve()
        assert _completion_count(activity_redis) == 0
        assert not host.evidence.exists()
