"""Application list and pinned detail acceptance against offline and PostgreSQL stores."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from uuid import UUID

import pytest
from test_project_claims import APPLICANT, OTHER, REVIEWER, Fixture, _proof
from test_project_claims import backend as backend
from test_project_source import (
    ALPHA,
    COMMIT,
    FIRST,
    REPO,
    STARS,
    TARGET,
    FakeTransport,
    blob,
    digest,
    head,
    listing,
    manifest,
    manifest_read,
    metadata,
    repo,
    tree,
)

from projects import Actor, ClaimError
from projects.review import ProjectReview
from projects.source import ProjectSource, SourceError

pytestmark = pytest.mark.issue(583)


def submit(service, actor, repo_id, prefix):
    draft = service.begin(actor, repo_id=repo_id, owner_id=22, prefix=prefix)
    evidence = replace(_proof(draft), commit=COMMIT, repository=REPO)
    return service.submit(actor, draft.application.id, evidence)


def ids(page):
    return tuple(app.id for app in page.applications)


def test_scoped_lists_apply_filters_before_limit_and_survive_restart(
    backend: Fixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = iter(range(1, 9))
    monkeypatch.setattr("projects.applications.uuid4", lambda: UUID(int=next(values)))
    service = backend.service()
    reviewer = Actor(APPLICANT.issuer, APPLICANT.subject, reviewer=True)
    assert ids(service.list_mine(APPLICANT)) == ()
    assert ids(service.list_pending_review(reviewer)) == ()
    draft = service.begin(OTHER, repo_id=1, owner_id=22, prefix="draft")
    expired = submit(service, OTHER, 2, "expired")
    backend.now += timedelta(days=6)
    own_one = submit(service, APPLICANT, 3, "own-one")
    own_two = submit(service, APPLICANT, 4, "own-two")
    other_one = submit(service, OTHER, 5, "other-one")
    changes = submit(service, OTHER, 6, "changes")
    service.request_changes(REVIEWER, changes.id)
    other_two = submit(service, OTHER, 7, "other-two")
    subject_only = submit(service, Actor(APPLICANT.issuer, "second-subject"), 8, "second-owner")
    backend.now += timedelta(days=1)

    restarted = backend.service(restart=True)
    assert restarted.get(OTHER, expired.id).state == "pending"
    assert ids(restarted.list_mine(APPLICANT)) == (own_one.id, own_two.id)
    own_page = restarted.list_mine(APPLICANT, limit=1)
    assert own_page.next_cursor == own_one.id
    assert ids(restarted.list_mine(APPLICANT, after=own_page.next_cursor)) == (own_two.id,)
    assert ids(restarted.list_mine(OTHER)) == (
        draft.application.id,
        expired.id,
        other_one.id,
        changes.id,
        other_two.id,
    )
    with pytest.raises(ClaimError, match="review_forbidden"):
        restarted.list_pending_review(APPLICANT)

    first = restarted.list_pending_review(reviewer, limit=1)
    assert ids(first) == (other_one.id,)
    assert first.next_cursor == other_one.id
    second = restarted.list_pending_review(reviewer, after=first.next_cursor, limit=2)
    assert ids(second) == (other_two.id, subject_only.id)
    assert second.next_cursor is None
    assert restarted.list_pending_review(reviewer, after=subject_only.id).applications == ()
    assert draft.challenge not in repr(restarted.list_mine(OTHER))
    assert _proof(draft).challenge_fingerprint not in repr(restarted.list_mine(OTHER))

    backend.now += timedelta(days=6)
    assert restarted.list_pending_review(reviewer).applications == ()


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"after": "a" * 1024}, "invalid_cursor"),
        ({"after": ""}, "invalid_cursor"),
        ({"limit": 0}, "invalid_page_size"),
        ({"limit": 101}, "invalid_page_size"),
        ({"limit": True}, "invalid_page_size"),
    ],
)
def test_invalid_page_bounds(backend: Fixture, options, code) -> None:
    service = backend.service()
    with pytest.raises(ClaimError, match=code):
        service.list_mine(APPLICANT, **options)
    with pytest.raises(ClaimError, match=code):
        service.list_pending_review(REVIEWER, **options)


def preview_requests():
    raw = manifest(ALPHA)
    star = listing("alpha")
    return (
        repo(),
        head(),
        *manifest_read(raw),
        tree(STARS, metadata("alpha.json", FIRST, star)),
        blob(FIRST, star),
        repo(),
        head(),
    )


def test_preview_is_lazy_and_pinned_to_the_authorized_detail(backend: Fixture) -> None:
    service = backend.service()
    draft = service.begin(APPLICANT, repo_id=15, owner_id=22, prefix="draft")
    app = submit(service, APPLICANT, TARGET["repo_id"], TARGET["prefix"])

    offline = ProjectReview(service, ProjectSource(FakeTransport()))
    assert offline.detail(APPLICANT, draft.application.id).preview is None
    for actor, target in ((REVIEWER, draft.application.id), (OTHER, app.id)):
        with pytest.raises(ClaimError, match="application_not_found"):
            offline.detail(actor, target)

    for actor in (APPLICANT, REVIEWER):
        transport = FakeTransport(*preview_requests())
        review = ProjectReview(service, ProjectSource(transport))
        detail = review.detail(actor, app.id)
        assert detail.application == app
        assert detail.preview is not None
        assert detail.preview.commit == COMMIT
        assert detail.preview.identity.repository == REPO
        assert detail.preview.prefix == TARGET["prefix"]
        assert detail.preview.manifest_digest == digest(manifest(ALPHA))
        assert tuple(star.name for star in detail.preview.stars) == ("chirp/alpha",)
        assert detail.preview.stars[0].content_digest == digest(listing("alpha"))
        assert not transport.expected

    backend.now = app.claim_expires_at
    assert offline.detail(APPLICANT, app.id).preview is None
    with pytest.raises(ClaimError, match="application_not_found"):
        offline.detail(REVIEWER, app.id)


@pytest.mark.parametrize(
    ("requests", "code"),
    [
        ((repo(id=24),), "repository_identity_changed"),
        ((repo(owner={"id": 24, "login": "example"}),), "repository_identity_changed"),
        ((repo(), head(), *manifest_read(b"{")), "invalid_manifest"),
    ],
)
def test_detail_rejects_changed_identity_and_bad_source(backend: Fixture, requests, code) -> None:
    service = backend.service()
    app = submit(service, APPLICANT, TARGET["repo_id"], TARGET["prefix"])
    transport = FakeTransport(*requests)
    with pytest.raises(SourceError, match=code):
        ProjectReview(service, ProjectSource(transport)).detail(REVIEWER, app.id)
    assert not transport.expected


@pytest.mark.parametrize("commit", [COMMIT, "b" * 40])
def test_amendment_during_source_fetch_invalidates_preview(backend: Fixture, commit: str) -> None:
    service = backend.service()
    app = submit(service, APPLICANT, TARGET["repo_id"], TARGET["prefix"])
    transport = FakeTransport(*preview_requests())

    def amend():
        service.request_changes(REVIEWER, app.id)
        return service.amend(APPLICANT, app.id, commit=commit)

    with ThreadPoolExecutor(max_workers=1) as executor:

        def fetch(url, *, max_bytes, timeout):
            if len(transport.expected) == 1:
                updated = executor.submit(amend).result(timeout=5)
                assert updated.candidate_commit == commit
            return transport(url, max_bytes=max_bytes, timeout=timeout)

        with pytest.raises(ClaimError, match="stale_review"):
            ProjectReview(service, ProjectSource(fetch)).detail(REVIEWER, app.id)
    assert not transport.expected
