"""Shared prefix reservations through the existing private and listing writers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from threading import Barrier

import pytest
from test_project_claims import Fixture, _begin, _submit
from test_project_claims import backend as backend

from catalog.models import ResolveRecord
from catalog.store import CATALOG, replace_catalog
from listings.promote import apply_promotion
from listings.store import listing_records, reset_listing_store
from namespaces.provision import ProvisionError, provision_namespace
from namespaces.store import get_namespace, register_namespace, reset_namespace_store
from projects import ClaimError, ProjectApplications
from projects.reservations import configure_prefix_reservations
from trust.satisfaction import InMemorySatisfactionStore, SatisfactionRecord

pytestmark = pytest.mark.issue(582)


@pytest.fixture
def reservation_service(backend: Fixture, monkeypatch: pytest.MonkeyPatch):
    before = CATALOG.all()
    ratings = InMemorySatisfactionStore()
    monkeypatch.setattr("trust.satisfaction._default_store", ratings)
    reset_namespace_store()
    reset_listing_store()
    replace_catalog(())
    claims = configure_prefix_reservations(backend.store, clock=lambda: backend.now)
    assert claims is not None
    try:
        yield ProjectApplications(claims), ratings
    finally:
        configure_prefix_reservations(None)
        reset_namespace_store()
        reset_listing_store()
        replace_catalog(before)


def _newcomer(ratings: InMemorySatisfactionStore, prefix: str = "chirp") -> ResolveRecord:
    record = ResolveRecord(
        name="new/example",
        claimed_name=f"{prefix}/example",
        endpoint="https://example.net/mcp",
        content_digest="sha256:example",
        index_tier="newcomer",
    )
    replace_catalog((*CATALOG.all(), record))
    for i in range(100):
        ratings.put(
            SatisfactionRecord(
                star_name=record.name,
                content_digest=record.content_digest,
                verdict="useful",
                created_at="2026-01-01T00:00:00Z",
                envelope_id=f"envelope-{i}",
                caller_namespace=f"caller-{i % 10}",
            )
        )
    return record


def test_reviewed_application_blocks_both_writers_until_expiry(
    reservation_service, backend: Fixture
) -> None:
    service, ratings = reservation_service
    candidate = _newcomer(ratings)
    _submit(service, _begin(service))
    with pytest.raises(ProvisionError, match=r"^prefix_unavailable$"):
        provision_namespace(" ChIrP ", catalog=CATALOG)
    assert apply_promotion(candidate.name) is None
    assert get_namespace("chirp") is None
    assert CATALOG.all() == (candidate,)
    assert listing_records() == ()

    backend.now += timedelta(days=7)
    promoted = apply_promotion(candidate.name)
    assert promoted is not None and promoted.name == candidate.claimed_name
    assert promoted.oracle_ok is False
    assert CATALOG.resolve(promoted.name) is promoted
    assert apply_promotion(candidate.name) is None
    assert CATALOG.resolve(promoted.name) is promoted
    with pytest.raises(ClaimError, match=r"^prefix_unavailable$"):
        _submit(service, _begin(service))


def test_existing_and_new_private_and_canonical_names_block_application(reservation_service):
    service, ratings = reservation_service
    register_namespace("legacy-private")
    canonical = ResolveRecord(
        name="existing/example",
        endpoint="https://example.net/mcp",
        content_digest="sha256:original",
    )
    replace_catalog((canonical,))
    candidate = _newcomer(ratings, "existing")
    assert apply_promotion(candidate.name) is None
    assert CATALOG.resolve(canonical.name) is canonical
    assert CATALOG.get(candidate.name) is candidate
    assert listing_records() == ()
    private = provision_namespace("chirp", catalog=CATALOG, caller_allowlist=["team"])
    assert private["id"] == "chirp"
    demo = CATALOG.get("chirp/demo")
    assert demo is not None and demo.visibility == "private"
    assert demo not in CATALOG.public_records()

    for prefix in ("chirp", "legacy-private", "existing"):
        with pytest.raises(ClaimError, match=r"^prefix_unavailable$"):
            _submit(service, _begin(service, prefix=prefix))
        with pytest.raises(ProvisionError, match=r"^prefix_unavailable$"):
            provision_namespace(prefix, catalog=CATALOG)
        new = replace(candidate, claimed_name=f"{prefix}/example")
        replace_catalog((canonical, demo, new))
        assert apply_promotion(new.name) is None
        assert CATALOG.get(new.name) is new


def test_unpromoted_desired_name_does_not_occupy_prefix(reservation_service):
    service, ratings = reservation_service
    _newcomer(ratings)
    assert _submit(service, _begin(service)).state == "pending"


@pytest.mark.parametrize("writer", ["private", "canonical"])
def test_project_and_writer_race_has_one_winner(reservation_service, writer):
    service, ratings = reservation_service
    draft = _begin(service)
    candidate = _newcomer(ratings)
    barrier = Barrier(2)

    def submit():
        barrier.wait(timeout=10)
        try:
            return _submit(service, draft).state == "pending"
        except ClaimError as exc:
            assert exc.code == "prefix_unavailable"
            return False

    def write():
        barrier.wait(timeout=10)
        if writer == "canonical":
            return apply_promotion(candidate.name) is not None
        try:
            provision_namespace("chirp", catalog=CATALOG)
        except ProvisionError as exc:
            assert exc.code == "prefix_unavailable"
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        project, external = pool.submit(submit), pool.submit(write)
        winner = external.result(timeout=15)
        assert project.result(timeout=15) is not winner
    if writer == "private":
        assert (get_namespace("chirp") is not None) is winner
        assert (CATALOG.get("chirp/demo") is not None) is winner
    else:
        assert (CATALOG.get("chirp/example") is not None) is winner


@pytest.mark.parametrize("writer", ["private", "canonical"])
def test_aborted_claim_leaves_no_visible_write(
    reservation_service, backend: Fixture, monkeypatch: pytest.MonkeyPatch, writer
):
    service, ratings = reservation_service
    candidate = _newcomer(ratings)
    original = backend.store.transaction

    @contextmanager
    def abort_transaction():
        with original() as tx:
            yield tx
            assert get_namespace("chirp") is None
            assert CATALOG.all() == (candidate,)
            assert listing_records() == ()
            raise RuntimeError("claim commit failed")

    with monkeypatch.context() as patch, pytest.raises(RuntimeError, match="claim commit failed"):
        patch.setattr(backend.store, "transaction", abort_transaction)
        if writer == "private":
            provision_namespace("chirp", catalog=CATALOG)
        else:
            apply_promotion(candidate.name)
    assert get_namespace("chirp") is None
    assert CATALOG.all() == (candidate,)
    assert listing_records() == ()
    assert _submit(service, _begin(service)).state == "pending"


def test_invalid_private_payload_and_weak_listing_evidence_leave_prefix_free(reservation_service):
    service, _ = reservation_service
    candidate = _newcomer(InMemorySatisfactionStore())
    with pytest.raises(ProvisionError, match=r"^invalid_retention_days$"):
        provision_namespace("chirp", catalog=CATALOG, retention_days=0)
    assert apply_promotion(candidate.name) is None
    assert _submit(service, _begin(service)).state == "pending"
