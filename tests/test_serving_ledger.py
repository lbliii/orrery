"""Isolated PostgreSQL acceptance for controller-authored worker evidence."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Event
from time import monotonic, sleep

import psycopg
import pytest

from serving import LedgerError, ServingLedger
from sky.activity import ServingEvidence
from sky.activity_storage import DAY, GRACE, MAX_WORKERS, RETENTION
from tests.test_project_identity import database_url as database_url

pytestmark = pytest.mark.issue(626)
MIDNIGHT = 20_000 * DAY
END = MIDNIGHT + DAY


@dataclass
class Clock:
    now: float = MIDNIGHT

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def fleet(database_url):
    clock = Clock()
    first = ServingLedger(database_url, clock=clock)
    second = ServingLedger(database_url, clock=clock)
    return clock, first, second, first.start_epoch()


def test_cross_instance_replacement_preserves_idle_and_cross_midnight_workers(fleet):
    clock, first, second, epoch = fleet
    first.admit(epoch, "old", MIDNIGHT)
    clock.now += 50
    second.admit(epoch, "replacement", clock.now)
    clock.now += 25
    first.admit(epoch, "idle", clock.now)
    clock.now += 15
    second.drain(epoch, "old", clock.now)
    clock.now += 10
    first.drain(epoch, "idle", clock.now)
    assert second.seal_day(epoch, MIDNIGHT) == ()

    clock.now = END + 60
    # Registration and an absent drain cannot stand in for service coverage.
    assert second.seal_day(epoch, MIDNIGHT) == ()
    first.observe(epoch, "replacement", END + 30)
    expected = (
        ("old", MIDNIGHT, MIDNIGHT + 90),
        ("replacement", MIDNIGHT + 50, END),
        ("idle", MIDNIGHT + 75, MIDNIGHT + 100),
    )
    assert second.seal_day(epoch, MIDNIGHT) == expected
    assert ServingEvidence(epoch, frozenset(), {MIDNIGHT: expected}, {}).intervals(MIDNIGHT) == (
        expected
    )

    clock.now = END + DAY
    first.observe(epoch, "replacement", clock.now)
    assert second.seal_day(epoch, END) == (("replacement", END, END + DAY),)
    assert first.seal_day(epoch, MIDNIGHT) == expected


def test_unobserved_crash_withholds_day_even_if_other_worker_covers_it(fleet):
    clock, first, second, epoch = fleet
    first.admit(epoch, "healthy", MIDNIGHT)
    first.admit(epoch, "crashed", MIDNIGHT)
    clock.now = MIDNIGHT + 10
    second.observe(epoch, "crashed", clock.now)
    clock.now = END
    second.observe(epoch, "healthy", END)
    assert first.seal_day(epoch, MIDNIGHT) == ()

    second.mark_uncertain(epoch, "crashed", END, since=MIDNIGHT + 20)
    second.mark_uncertain(epoch, "crashed", END, since=MIDNIGHT + 20)
    with pytest.raises(LedgerError, match="ended"):
        first.drain(epoch, "crashed", END)
    assert first.seal_day(epoch, MIDNIGHT) == ()

    clock.now = END + DAY
    first.observe(epoch, "healthy", clock.now)
    assert second.seal_day(epoch, END) == (("healthy", END, clock.now),)


def test_partial_rollout_and_lost_authority_require_a_new_epoch(fleet):
    clock, first, second, epoch = fleet
    first.admit(epoch, "early-worker", MIDNIGHT)
    clock.now += 3600
    replacement_epoch = second.start_epoch(replaces=epoch)
    assert replacement_epoch == clock.now
    with pytest.raises(LedgerError, match="epoch"):
        first.observe(epoch, "early-worker", clock.now)
    with pytest.raises(LedgerError, match="epoch"):
        first.start_epoch(replaces=epoch)
    with pytest.raises(LedgerError, match="predates"):
        second.admit(replacement_epoch, "backdated", MIDNIGHT)
    with pytest.raises(LedgerError, match="incarnation"):
        second.admit(replacement_epoch, "early-worker", clock.now)
    second.admit(replacement_epoch, "new-worker", clock.now)
    clock.now = END
    first.observe(replacement_epoch, "new-worker", END)
    assert second.seal_day(replacement_epoch, MIDNIGHT) == ()


def test_new_epoch_cannot_publish_an_older_seal(fleet, database_url):
    clock, first, second, epoch = fleet
    first.admit(epoch, "old", MIDNIGHT)
    clock.now = END
    first.observe(epoch, "old", END)
    assert second.seal_day(epoch, MIDNIGHT) == (("old", MIDNIGHT, END),)
    new_epoch = first.start_epoch(replaces=epoch)
    assert second.seal_day(new_epoch, MIDNIGHT) == ()
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT day FROM serving_ledger_days").fetchall() == [(MIDNIGHT,)]


def test_gap_between_clean_intervals_is_not_filled(fleet):
    clock, first, second, epoch = fleet
    first.admit(epoch, "old", MIDNIGHT)
    clock.now += 100
    first.drain(epoch, "old", clock.now)
    clock.now += 1
    second.admit(epoch, "new", clock.now)
    clock.now = END
    second.observe(epoch, "new", END)
    assert first.seal_day(epoch, MIDNIGHT) == ()


def test_new_uncertainty_can_invalidate_only_an_unsealed_result(fleet):
    clock, first, second, epoch = fleet
    first.admit(epoch, "healthy", MIDNIGHT)
    first.admit(epoch, "drained", MIDNIGHT)
    clock.now = MIDNIGHT + 30
    second.drain(epoch, "drained", clock.now)
    first.mark_uncertain(epoch, "drained", clock.now, since=MIDNIGHT + 10)
    clock.now = END
    first.observe(epoch, "healthy", END)
    assert second.seal_day(epoch, MIDNIGHT) == ()

    clock.now = END + DAY
    first.observe(epoch, "healthy", clock.now)
    expected = (("healthy", END, clock.now),)
    assert second.seal_day(epoch, END) == expected
    second.mark_uncertain(epoch, "healthy", clock.now, since=clock.now - 1)
    assert first.seal_day(epoch, END) == expected


def test_rejects_malformed_missing_conflicting_and_out_of_order_updates(fleet):
    clock, first, second, epoch = fleet
    clock.now += 10
    for invalid in (float("inf"), float("-inf"), float("nan"), -1, True, "0"):
        with pytest.raises(LedgerError, match="timestamp"):
            first.admit(epoch, "worker", invalid)
    for invalid in ("", "bad", "contains a space", "x" * 97):
        with pytest.raises(LedgerError, match="incarnation"):
            second.admit(epoch, invalid, MIDNIGHT)
    with pytest.raises(LedgerError, match="midnight"):
        first.seal_day(epoch, MIDNIGHT + 1)
    with pytest.raises(LedgerError, match="no admission"):
        first.drain(epoch, "unknown", clock.now)
    with pytest.raises(LedgerError, match="future"):
        second.admit(epoch, "worker", clock.now + 1)
    first.admit(epoch, "worker", MIDNIGHT)
    second.admit(epoch, "worker", MIDNIGHT)
    with pytest.raises(LedgerError, match="conflicting"):
        second.admit(epoch, "worker", MIDNIGHT + 1)
    first.observe(epoch, "worker", clock.now)
    with pytest.raises(LedgerError, match="out-of-order"):
        second.drain(epoch, "worker", clock.now - 1)
    first.drain(epoch, "worker", clock.now)
    second.drain(epoch, "worker", clock.now)
    with pytest.raises(LedgerError, match="conflicting"):
        second.admit(epoch, "worker", MIDNIGHT)


def test_counts_replacements_toward_the_daily_worker_cap(fleet):
    clock, first, second, epoch = fleet
    for index in range(MAX_WORKERS - 1):
        first.admit(epoch, f"worker-{index}", clock.now)
        clock.now += 1
        second.drain(epoch, f"worker-{index}", clock.now)
    first.admit(epoch, "last", clock.now)
    with pytest.raises(LedgerError, match="too many"):
        second.admit(epoch, "overflow", clock.now)

    clock.now = END
    first.observe(epoch, "last", END)
    assert len(second.seal_day(epoch, MIDNIGHT)) == MAX_WORKERS
    second.admit(epoch, "today", END)


def test_cutoff_blocks_late_repairs_and_cannot_be_reopened_by_expiry(fleet, database_url):
    clock, first, second, epoch = fleet
    first.admit(epoch, "long-lived", MIDNIGHT)
    first.admit(epoch, "draining", MIDNIGHT)
    clock.now += 1
    first.drain(epoch, "draining", clock.now)

    clock.now = END + GRACE
    first.observe(epoch, "long-lived", END)
    expected = (("draining", MIDNIGHT, MIDNIGHT + 1), ("long-lived", MIDNIGHT, END))
    assert second.seal_day(epoch, MIDNIGHT) == expected

    clock.now = END + DAY + GRACE + 1
    with pytest.raises(LedgerError, match="closing window"):
        second.admit(epoch, "late-admission", END)
    with pytest.raises(LedgerError, match="closing window"):
        second.observe(epoch, "long-lived", END + DAY)
    first.observe(epoch, "long-lived", clock.now)
    assert first.seal_day(epoch, END) == ()
    assert second.seal_day(epoch, MIDNIGHT) == expected

    clock.now = END + RETENTION
    assert first.seal_day(epoch, MIDNIGHT) == ()
    with psycopg.connect(database_url) as conn:
        workers = conn.execute("SELECT worker_id FROM serving_ledger_workers").fetchall()
    assert workers == [("long-lived",)]
    clock.now -= 1
    with pytest.raises(LedgerError, match="moved backward"):
        second.seal_day(epoch, MIDNIGHT)


def _wait_for_lock_waiter(database_url):
    with psycopg.connect(database_url, autocommit=True) as conn:
        deadline = monotonic() + 5
        while monotonic() < deadline:
            row = conn.execute(
                """SELECT 1 FROM pg_stat_activity
                   WHERE wait_event_type = 'Lock'
                     AND query = 'SELECT reporting_since, last_now'
                                 ' FROM serving_ledger_state FOR UPDATE'"""
            ).fetchone()
            if row is not None:
                return
            sleep(0.01)
        pytest.fail("second ledger transaction did not wait for the state lock")


@pytest.mark.parametrize("first_operation", ["seal", "admit"])
def test_seal_and_admission_serialize(fleet, database_url, first_operation):
    clock, first, second, epoch = fleet
    first.admit(epoch, "incumbent", MIDNIGHT)
    clock.now = END + 1
    first.observe(epoch, "incumbent", END)
    locked, release = Event(), Event()

    def held_clock():
        locked.set()
        assert release.wait(10)
        return clock.now

    first = ServingLedger(database_url, clock=held_clock)
    first.initialize()
    with ThreadPoolExecutor(max_workers=2) as pool:
        if first_operation == "seal":
            winner = pool.submit(first.seal_day, epoch, MIDNIGHT)
        else:
            winner = pool.submit(first.admit, epoch, "replacement", END - 1)
        try:
            assert locked.wait(5)
            if first_operation == "seal":
                waiter = pool.submit(second.admit, epoch, "replacement", END - 1)
            else:
                waiter = pool.submit(second.seal_day, epoch, MIDNIGHT)
            _wait_for_lock_waiter(database_url)
        finally:
            release.set()

        if first_operation == "seal":
            assert winner.result() == (("incumbent", MIDNIGHT, END),)
            with pytest.raises(LedgerError, match="sealed"):
                waiter.result()
        else:
            assert winner.result() is None
            assert waiter.result() == ()
            second.drain(epoch, "replacement", END)
            assert second.seal_day(epoch, MIDNIGHT) == (
                ("incumbent", MIDNIGHT, END),
                ("replacement", END - 1, END),
            )
