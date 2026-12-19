#!/usr/bin/env bash
# Run the PostgreSQL acceptance suites, or pass pytest targets and options.
# Install the dev dependencies and put PostgreSQL server tools on PATH first.
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

if ! command -v initdb >/dev/null || ! command -v pg_ctl >/dev/null; then
    if command -v pg_config >/dev/null; then
        export PATH="$(pg_config --bindir):$PATH"
    fi
fi
if ! command -v initdb >/dev/null || ! command -v pg_ctl >/dev/null; then
    echo "PostgreSQL server tools (initdb and pg_ctl) are required." >&2
    exit 1
fi
if (( EUID == 0 )); then
    echo "Run this script as an unprivileged user so initdb can start." >&2
    exit 1
fi

# Prevent inherited libpq settings from redirecting even a socket DSN.
for name in "${!PG@}"; do
    unset "$name"
done

# Keep the path short enough for Unix sockets, including the passkey fixture's
# nested temporary cluster. The private directory is the trust boundary.
umask 077
cluster_dir=$(mktemp -d /tmp/orrery-pg.XXXXXXXX)
data_dir="$cluster_dir/data"

cleanup() {
    local status=$?
    if [[ -f "$data_dir/postmaster.pid" ]]; then
        if ! pg_ctl -D "$data_dir" -m immediate -w stop >/dev/null; then
            echo "Could not stop test PostgreSQL; retained $cluster_dir for cleanup." >&2
            exit 1
        fi
    fi
    rm -rf -- "$cluster_dir"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

initdb -D "$data_dir" -U postgres --auth=trust --no-locale --encoding=UTF8 >/dev/null
cat >> "$data_dir/postgresql.conf" <<CONFIG
listen_addresses = ''
port = 5432
unix_socket_directories = '$cluster_dir'
unix_socket_permissions = 0700
CONFIG
if ! pg_ctl -D "$data_dir" -l "$cluster_dir/postgres.log" -w start >/dev/null; then
    cat "$cluster_dir/postgres.log" >&2
    exit 1
fi

export ORRERY_PROJECT_TEST_DSN="host=$cluster_dir port=5432 user=postgres dbname=postgres"
export ORRERY_TEST_IDENTITY_POSTGRES="$ORRERY_PROJECT_TEST_DSN"
export ORRERY_SKIP_PUBLISH=1
export TMPDIR="$cluster_dir"

run_pytest() {
    local required_fixture=$1
    shift
    uv run --frozen python - "$required_fixture" "$@" <<'PYTEST'
import sys

import pytest


class DatabaseGate:
    def __init__(self, required_fixture):
        self.required_fixture = required_fixture
        self.targets = set()
        self.passed = set()
        self.skipped = 0

    def pytest_collection_finish(self, session):
        self.targets = {
            item.nodeid for item in session.items
            if not self.required_fixture or self.required_fixture in item.fixturenames
        }

    def pytest_collectreport(self, report):
        self.skipped += report.skipped

    def pytest_runtest_logreport(self, report):
        self.skipped += report.skipped
        if report.when == "call" and report.passed:
            self.passed.add(report.nodeid)

    def pytest_sessionfinish(self, session, exitstatus):
        if exitstatus != pytest.ExitCode.OK:
            return
        if self.skipped or not self.targets.intersection(self.passed):
            requirement = f" using {self.required_fixture!r}" if self.required_fixture else ""
            print(
                f"PostgreSQL acceptance requires a passing test{requirement} and zero skips"
                f" ({self.skipped} skipped).",
                file=sys.stderr,
            )
            session.exitstatus = pytest.ExitCode.TESTS_FAILED


raise SystemExit(pytest.main(["-q", *sys.argv[2:]], plugins=[DatabaseGate(sys.argv[1])]))
PYTEST
}

if (( $# )); then
    run_pytest "" "$@"
else
    run_pytest backend tests/test_project_claims.py -k postgres
    run_pytest database_url tests/test_project_identity.py
    run_pytest database_url tests/test_project_passkeys.py
fi
