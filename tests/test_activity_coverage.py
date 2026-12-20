"""Operator readiness reports, using a disposable PostgreSQL schema and Redis."""

from __future__ import annotations

import json
import time
from pathlib import Path

import psycopg
import pytest

from scripts.check_activity_coverage import check_coverage, main
from serving.controller import ServingController
from sky.activity_storage import DAY, GRACE, PREFIX, PublicationActivity
from tests.test_project_identity import database_url as database_url
from tests.test_resolve_activity import Clock
from tests.test_resolve_activity import activity_redis as activity_redis
from tests.test_serving_controller import Deployment, elapse_idle_period, plan

pytestmark = pytest.mark.issue(630)


@pytest.fixture
def settings(database_url, activity_redis, tmp_path):
    client = activity_redis.redis
    client.config_set("save", "3600 1")
    client.config_set("maxmemory-policy", "noeviction")
    return {
        "DATABASE_URL": database_url,
        "REDIS_URL": f"unix://{client.connection_pool.connection_kwargs['path']}",
        "ORRERY_ACTIVITY_DEPLOYMENT": "first-supervisor",
        "ORRERY_ACTIVITY_SERVING_EVIDENCE": str(tmp_path / "first.json"),
    }


@pytest.fixture
def running(settings, database_url, activity_redis, tmp_path):
    day = (int(time.time()) // DAY + 1) * DAY
    clock = Clock(day - 120)
    deployments = tuple(
        Deployment(ServingController(database_url, name, path, clock=clock), path, clock)
        for name, path in (
            (
                settings["ORRERY_ACTIVITY_DEPLOYMENT"],
                Path(settings["ORRERY_ACTIVITY_SERVING_EVIDENCE"]),
            ),
            ("second-supervisor", tmp_path / "second.json"),
        )
    )
    plan(deployments[0], {"first-supervisor": 1, "second-supervisor": 1})
    for deployment in deployments:
        deployment.spawn(0, activity_redis)
        deployment.tick()

    def advance(now):
        elapse_idle_period(database_url, clock, now)
        for deployment in deployments:
            deployment.tick()
        deployments[0].tick()
        for deployment in deployments:
            deployment.workers[0].checkpoint()

    advance(day + 76)
    return day, clock, deployments, advance


def test_preflight_does_not_initialize_tables_keys_or_lease(
    settings, activity_redis, monkeypatch, capsys
):
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    assert main(["--preflight"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "status": "preflight",
        "coverage_verified": False,
        "required_days": 0,
        "postgresql": "reachable",
        "redis": "healthy",
        "serving_tables": 0,
        "plan_present": False,
    }
    assert check_coverage(settings)["failure"] == "plan"
    assert activity_redis.redis.dbsize() == 0
    assert not Path(settings["ORRERY_ACTIVITY_SERVING_EVIDENCE"]).exists()


def test_warming_and_closing_window_then_first_certificate(settings, running):
    day, clock, _, advance = running
    result = check_coverage(settings, clock=clock)
    assert result["status"] == "warming"
    assert result["coverage_verified"] is True
    assert result["revision"] == 1
    assert result["reporting_since"] == day - 120
    assert result["first_full_day"] == day
    assert result["observed_workers"] == result["expected_slots"] == 2
    assert result["certified_days"] == result["missing_intervals"] == 0
    assert check_coverage(settings, clock=clock, require_days=1)["status"] == "failed"

    advance(day + DAY + 30)
    assert check_coverage(settings, clock=clock)["closing_days"] == 1
    assert check_coverage(settings, clock=clock, require_days=1)["status"] == "failed"
    advance(day + DAY + GRACE + 1)
    result = check_coverage(settings, clock=clock, require_days=1)
    assert result["status"] == "ready"
    assert result["certified_days"] == 1
    assert result["latest_closed_day"] == day
    for required in (7, 14):
        assert check_coverage(settings, clock=clock, require_days=required)["status"] == "failed"


@pytest.mark.parametrize(
    ("lost", "failure"),
    [
        ("expected_parent", "supervisors"),
        ("stale_parent", "supervisors"),
        ("publishing_revision", "plan"),
        ("ledger_epoch", "plan"),
        ("unleased_snapshot", "lease"),
        ("expired_snapshot", "lease"),
        ("current_day", "recorder"),
        ("current_interval", "recorder"),
        ("unexpected_interval", "recorder"),
        ("uncertain_day", "recorder"),
        ("certificate", "recorder"),
        ("eviction_policy", "redis"),
        ("persistence", "redis"),
        ("active_revocation", "revocations"),
        ("unpurged_revocation", "revocations"),
    ],
)
def test_unverifiable_coverage_fails_closed(
    settings, running, database_url, activity_redis, lost, failure
):
    day, clock, deployments, advance = running
    report = check_coverage(settings, clock=clock)
    assert report["coverage_verified"] is True
    client = activity_redis.redis
    path = deployments[0].path
    worker = deployments[0].workers[0]._worker
    match lost:
        case "expected_parent":
            with psycopg.connect(database_url) as conn:
                conn.execute(
                    "UPDATE serving_controller_parents SET retired = TRUE WHERE deployment = %s",
                    ("second-supervisor",),
                )
        case "stale_parent":
            with psycopg.connect(database_url) as conn:
                conn.execute(
                    """UPDATE serving_controller_parents SET tick_at = %s, complete_at = %s
                       WHERE deployment = %s""",
                    (clock() - 16, clock() - 16, "second-supervisor"),
                )
        case "publishing_revision":
            with psycopg.connect(database_url) as conn:
                conn.execute("UPDATE serving_publication_state SET revision = revision + 1")
        case "ledger_epoch":
            with psycopg.connect(database_url) as conn:
                conn.execute(
                    "UPDATE serving_ledger_state SET reporting_since = reporting_since + 1"
                )
        case "unleased_snapshot" | "expired_snapshot":
            lease = json.loads(path.read_bytes())
            if lost == "unleased_snapshot":
                lease.pop("as_of")
                lease.pop("expires_at")
            else:
                lease["expires_at"] = clock()
            path.write_text(json.dumps(lease))
        case "current_day":
            client.delete(activity_redis._day(day))
        case "current_interval":
            client.hdel(activity_redis._day(day), "w:" + worker)
            client.hincrby(activity_redis._day(day), "workers", -1)
        case "unexpected_interval":
            client.hset(
                activity_redis._day(day), "w:unexpected", json.dumps([str(day), str(day + 60)])
            )
            client.hincrby(activity_redis._day(day), "workers", 1)
        case "uncertain_day":
            client.hset(activity_redis._day(day), "uncertain", "1")
        case "certificate":
            advance(day + DAY + 30)
            advance(day + DAY + GRACE + 1)
            assert check_coverage(settings, clock=clock)["certified_days"] == 1
            client.hdel(activity_redis._day(day), "certificate")
        case "eviction_policy":
            client.config_set("maxmemory-policy", "allkeys-lru")
        case "persistence":
            client.config_set("save", "")
        case "active_revocation":
            active = next(iter(deployments[0].observe().builtins.values()))
            activity_redis.revoke(clock(), active)
        case "unpurged_revocation":
            client.zadd(PREFIX + "tracked", {"retired:orrery/synthetic-retired": clock()})
    result = check_coverage(settings, clock=clock)
    assert result["status"] == "failed"
    assert result["coverage_verified"] is False
    assert result["failure"] == failure
    if lost == "certificate":
        assert result["missing_days"] == 1
    if lost in ("current_day", "current_interval"):
        assert result["missing_intervals"] >= 1
    assert worker not in json.dumps(result)
    assert "supervisor" not in json.dumps(result).replace('"supervisors"', '""')


def test_cli_sanitizes_missing_store_error_and_invalid_arguments(settings, monkeypatch, capsys):
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("DATABASE_URL", "private-database-sentinel")
    assert main([]) == 1
    output = capsys.readouterr()
    assert json.loads(output.out)["failure"] == "postgresql"
    assert output.err == ""
    with pytest.raises(SystemExit) as error:
        main(["--preflight", "--require-days", "private-argument-sentinel"])
    assert error.value.code == 2
    assert "sentinel" not in capsys.readouterr().err


def test_live_check_works_with_read_only_redis_permissions(settings, running, activity_redis):
    _, clock, _, _ = running
    client = activity_redis.redis
    activity_redis.revoke(clock(), PublicationActivity("orrery/synthetic-retired", "retired", 0))
    client.execute_command(
        "ACL",
        "SETUSER",
        "coverage-inspector",
        "on",
        ">synthetic-password",
        "~*",
        "+config|get",
        "+info",
        "+scan",
        "+zscan",
        "+get",
        "+exists",
        "+ttl",
        "+hgetall",
    )
    settings["REDIS_URL"] = (
        settings["REDIS_URL"].replace("unix://", "unix://coverage-inspector@")
        + "?password=synthetic-password"
    )
    before = {key: client.dump(key) for key in client.scan_iter()}
    result = check_coverage(settings, clock=clock)
    assert result["status"] == "warming"
    assert result["revoked_generations"] == 1
    assert result["pending_revocations"] == 0
    assert {key: client.dump(key) for key in client.scan_iter()} == before
    assert "retired" not in json.dumps(result)
