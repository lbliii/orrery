"""A trusted owner can approve only their own proven GitHub repository."""

from dataclasses import replace
from datetime import timedelta

import pytest

from projects.applications import Actor
from projects.claims import ClaimError
from projects.identity import GITHUB_ISSUER
from projects.publication import is_first_party_manager
from projects.publication_store import Publication
from tests.test_project_claims import AMENDMENT, PROOF, Fixture, MemoryStore, _submit

pytestmark = pytest.mark.issue(650)
OWNER = Actor(GITHUB_ISSUER, "22", first_party_owner_id="22")


@pytest.mark.parametrize(
    ("actor", "owner_id"),
    [
        (replace(OWNER, first_party_owner_id=None), 22),
        (replace(OWNER, first_party_owner_id="33", reviewer=True), 22),
        (replace(OWNER, issuer="other", reviewer=True), 22),
        (replace(OWNER, subject="33"), 22),
        (OWNER, 33),
    ],
)
def test_self_approval_denied_without_matching_trusted_identity(actor, owner_id):
    service = Fixture(MemoryStore(), None).service()
    draft = service.begin(actor, repo_id=11, owner_id=owner_id, prefix="chirp")
    app = _submit(service, draft, actor)
    with pytest.raises(ClaimError, match="review_forbidden"):
        service.approve(actor, app.id, reviewed_commit=PROOF)


def test_approval_requires_proof_and_reviewed_revision_without_granting_review_rights():
    service = Fixture(MemoryStore(), None).service()
    draft = service.begin(OWNER, repo_id=11, owner_id=22, prefix="chirp")
    with pytest.raises(ClaimError, match="review_forbidden"):
        service.approve(OWNER, draft.application.id, reviewed_commit=PROOF)
    app = _submit(service, draft, OWNER)
    assert not OWNER.is_first_party_owner(replace(app, applicant=(GITHUB_ISSUER, "33")))
    with pytest.raises(ClaimError, match="review_forbidden"):
        service.list_pending_review(OWNER)
    with pytest.raises(ClaimError, match="review_forbidden"):
        service.reject(OWNER, app.id, reviewed_commit=PROOF)
    with pytest.raises(ClaimError, match="stale_review"):
        service.approve(OWNER, app.id, reviewed_commit=AMENDMENT)
    assert service.approve(OWNER, app.id, reviewed_commit=PROOF).state == "approved"
    event = service.audit(OWNER, app.id)[-1]
    assert event.reason == "first_party_approved" and event.actor == OWNER.account


def test_expired_claim_cannot_be_self_approved():
    backend = Fixture(MemoryStore(), None)
    service = backend.service()
    draft = service.begin(OWNER, repo_id=11, owner_id=22, prefix="chirp")
    app = _submit(service, draft, OWNER)
    backend.now += timedelta(days=7)
    with pytest.raises(ClaimError, match="claim_expired"):
        service.approve(OWNER, app.id, reviewed_commit=PROOF)


def test_first_party_manager_must_remain_the_original_applicant_and_owner():
    service = Fixture(MemoryStore(), None).service()
    draft = service.begin(OWNER, repo_id=11, owner_id=22, prefix="chirp")
    app = _submit(service, draft, OWNER)
    app = service.approve(OWNER, app.id, reviewed_commit=PROOF)
    project = Publication(
        app.id, app.applicant, app.owner_id, app.repository, app.control_expires_at
    )
    now = service.claims.clock()
    assert is_first_party_manager(OWNER, app, project, now=now)
    assert not is_first_party_manager(OWNER, app, replace(project, owner_id=33), now=now)
    assert not is_first_party_manager(
        OWNER, app, replace(project, manager=(GITHUB_ISSUER, "33")), now=now
    )
