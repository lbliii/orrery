"""Regression checks for the release job and its standalone listing history."""

from concurrent.futures import ThreadPoolExecutor

import pytest

from listings.postgres import PostgresListingStore
from listings.store import InMemoryListingStore
from tests.test_project_identity import database_url as database_url

pytestmark = pytest.mark.issue(553)
URL = "https://publisher.example/listing.json"


def _publish(store, revision):
    return store.upsert(
        listing_url=URL,
        listing_json={"tools": ["read"], "name": f"sample/{revision}"},
        content_digest=f"sha256:{revision}",
        live_name=f"new/{revision}",
        claimed_name=f"sample/{revision}",
        endpoint=f"https://publisher.example/{revision}",
        index_tier="newcomer",
    )


def _exercise_history(store):
    _publish(store, "one")
    _publish(store, "one")
    assert store.load_history() == ()
    _publish(store, "two")
    _publish(store, "two")
    assert store.list_urls() == (URL,)
    assert [row.live_name for row in store.load_all()] == ["new/two"]
    (older,) = store.load_history()
    assert older.live_name == "new/one"
    assert older.endpoint == "https://publisher.example/one"
    assert older.listing_json["tools"] == ["read"]
    assert older.content_digest == "sha256:one"


def test_in_memory_history_is_separate_from_live_listings():
    _exercise_history(InMemoryListingStore())


def test_prior_digests_survive_restart_and_concurrent_updates(database_url):
    _exercise_history(PostgresListingStore(database_url=database_url))
    second = PostgresListingStore(database_url=database_url)
    assert [row.live_name for row in second.load_history()] == ["new/one"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda name: _publish(second, name), ("three", "four")))
    assert len(second.load_all()) == 1
    assert len(second.load_history()) == 3
    assert {row.live_name for row in second.load_all() + second.load_history()} == {
        "new/one", "new/two", "new/three", "new/four"
    }


def test_daily_job_requires_explicit_project_database(monkeypatch, capsys):
    from projects.revalidate import main

    monkeypatch.delenv("ORRERY_PROJECT_SIGNIN_POSTGRES", raising=False)
    assert main() == 2
    assert "ORRERY_PROJECT_SIGNIN_POSTGRES" in capsys.readouterr().err


def test_daily_job_runs_with_intake_paused(monkeypatch, capsys, database_url):
    from projects.reservations import configure_prefix_reservations
    from projects.revalidate import main

    monkeypatch.setenv("ORRERY_PROJECT_SIGNIN_POSTGRES", database_url)
    monkeypatch.delenv("ORRERY_PROJECT_APPLICATIONS", raising=False)
    try:
        assert main() == 0
        assert capsys.readouterr().out.strip() == "Projects checked: 0"
    finally:
        configure_prefix_reservations(None)
