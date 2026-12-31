"""Release acceptance through the verified source, consent, shared claim and public catalog."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest

from catalog.store import CATALOG, configure_project_publication
from listings.fetch import FETCH_TIMEOUT_S, PublicHTTPSResponse
from listings.records import listing_to_record
from listings.schema import parse_listing
from listings.store import (
    InMemoryListingStore,
    configure_listing_store,
    persist_listing,
    set_quiet,
)
from projects.applications import Actor, ProjectApplications
from projects.claims import ClaimError, PrefixClaims
from projects.github import SourceError
from projects.identity import GITHUB_ISSUER
from projects.publication import ProjectPublication
from projects.publication_store import PublicationStore
from projects.source import ProjectSource
from projects.store import PostgresClaimStore
from tests.test_project_identity import database_url as database_url
from tests.test_project_source import (
    ALPHA,
    BETA,
    COMMIT,
    FIRST,
    HEAD,
    MANIFEST,
    ORRERY,
    PROOF,
    SECOND,
    STARS,
    blob,
    comparison,
    entry,
    git_commit,
    head,
    json_bytes,
    listing,
    manifest,
    metadata,
    repo,
    root,
    tree,
)
from trust.satisfaction import InMemorySatisfactionStore, SatisfactionRecord

pytestmark = pytest.mark.issue(553)
HOST = "https://github.com/example/"
API = "https://api.github.com"
MANAGER = Actor("github", "100", reviewer=True)
REVIEWER = Actor("github", "101", reviewer=True)
INCOMING = Actor("github", "102", reviewer=True)
OUTSIDER = Actor("github", "103")
ALPHA_NAME = "chirp/alpha"
BETA_NAME = "chirp/beta"
APPROVE = {"decision": "approve", "reason": "Reviewed pinned project metadata"}


class Provider:
    def __init__(self):
        self.commit = COMMIT
        self.slug = "sky"
        self.owner_id = 22
        self.private = False
        self.manifest = (ALPHA,)
        self.alpha = listing("alpha")
        self.beta = listing("beta")
        self.proof = b""
        self.files = []
        self.consent_status = {}
        self.before_consent = None

    def __call__(self, url, *, max_bytes, timeout):
        identity = repo(
            full_name=f"example/{self.slug}",
            private=self.private,
            owner={"id": self.owner_id, "login": "example"},
        )
        if url == f"{API}/repositories/11":
            return json_bytes(identity.body)
        prefix = f"{API}/repos/example/{self.slug}"
        if url == f"{API}/repos/example/sky" and self.slug != "sky":
            raise SourceError("github_request_failed")
        assert url.startswith(prefix)
        path = url.removeprefix(prefix)
        document = manifest(*self.manifest)
        resources = {
            item.path: item.body
            for item in (
                identity,
                head(self.commit),
                git_commit(COMMIT),
                git_commit(HEAD),
                root(),
                comparison(),
                tree(
                    ORRERY,
                    metadata("project.json", MANIFEST, document),
                    metadata("namespace-proof.txt", PROOF, self.proof),
                    entry("stars", STARS),
                ),
                tree(
                    STARS,
                    metadata("alpha.json", FIRST, self.alpha),
                    metadata("beta.json", SECOND, self.beta),
                ),
                blob(MANIFEST, document),
                blob(PROOF, self.proof),
                blob(FIRST, self.alpha),
                blob(SECOND, self.beta),
            )
        }
        self.files.append(path)
        body = json_bytes(resources[path])
        assert len(body) <= max_bytes and 0 < timeout <= 8
        return body

    def consent(self, url, *, timeout):
        from json import loads

        if self.before_consent:
            self.before_consent()
        slug = url.rsplit("/", 1)[1].removesuffix(".json")
        data = loads({"alpha": self.alpha, "beta": self.beta}[slug])
        assert (
            url == f"https://publisher-{slug}.example/.well-known/orrery-project/chirp/{slug}.json"
        )
        assert 0 < timeout <= FETCH_TIMEOUT_S
        status = self.consent_status.get(slug, 200)
        if status == "mismatch":
            data["endpoint"] += "/other"
            status = 200
        return PublicHTTPSResponse(
            status, json_bytes({"repo_id": 11, "name": data["name"], "endpoint": data["endpoint"]})
        )


class Harness:
    def __init__(self, database_url, *, manager=MANAGER, reviewer=REVIEWER):
        self.manager = manager
        self.database_url = database_url
        self.now = datetime(2026, 12, 1, tzinfo=UTC)
        self.provider = Provider()
        self.source = ProjectSource(self.provider)
        self.listings = InMemoryListingStore()
        self.satisfaction = InMemorySatisfactionStore()
        self.service = self.worker()
        self.applications = ProjectApplications(self.service.claims)
        draft = self.applications.begin(manager, repo_id=11, owner_id=22, prefix="chirp")
        self.id = draft.application.id
        self.provider.proof = draft.challenge.encode()
        proof = self.source.verify_proof(
            HOST + "sky",
            repo_id=11,
            owner_id=22,
            prefix="chirp",
            commit=COMMIT,
            challenge=draft.challenge,
        )
        self.applications.submit(manager, self.id, proof)
        self.applications.approve(reviewer, self.id, reviewed_commit=COMMIT)

    def worker(self):
        return ProjectPublication(
            PrefixClaims(
                PostgresClaimStore(self.database_url),
                has_canonical_prefix=lambda prefix: any(
                    r.namespace == prefix for r in CATALOG.all()
                ),
                has_private_prefix=lambda _: False,
                clock=lambda: self.now,
            ),
            source=self.source,
            consent_transport=self.provider.consent,
            listings=self.listings,
            satisfaction=self.satisfaction,
        )

    def submit(self, commit=COMMIT, **kwargs):
        return self.service.submit(self.manager, self.id, commit, **kwargs)

    def approve(self, generation, **kwargs):
        return self.service.decide(REVIEWER, self.id, generation, **APPROVE, **kwargs)


@pytest.fixture
def project(database_url):
    harness = Harness(database_url)
    configure_project_publication(harness.worker())
    try:
        yield harness
    finally:
        configure_project_publication(None)


def test_pending_release_is_private_and_publication_is_atomic_and_idempotent(project, monkeypatch):
    assert project.service.managed(MANAGER).applications[0].id == project.id
    assert project.service.queue(REVIEWER).applications == ()
    assert CATALOG.resolve(ALPHA_NAME) is None
    release = project.submit()
    assert project.submit() == release
    assert project.service.queue(REVIEWER).applications[0].id == project.id
    assert CATALOG.search("alpha", node="chirp") == ()
    with pytest.raises(ClaimError, match="application_not_found"):
        project.service.current(OUTSIDER, project.id)
    with pytest.raises(ClaimError, match="review_forbidden"):
        project.service.decide(MANAGER, project.id, release.generation, **APPROVE)

    save = PublicationStore.save

    def fail_activation(store, candidate):
        if candidate.active_generation:
            raise RuntimeError("write interrupted")
        save(store, candidate)

    with monkeypatch.context() as faults:
        faults.setattr(PublicationStore, "save", fail_activation)
        with pytest.raises(RuntimeError, match="write interrupted"):
            project.approve(release.generation)
    assert project.worker().current(REVIEWER, project.id).candidate == release
    assert CATALOG.get(ALPHA_NAME) is None

    approved = project.approve(release.generation)
    assert project.approve(release.generation) == approved
    alpha = CATALOG.resolve(ALPHA_NAME)
    assert alpha.name == ALPHA_NAME and not alpha.oracle_ok
    assert alpha.provider_card.connection_route == "direct-mcp"
    assert alpha.listing_url == HOST + "sky"
    assert CATALOG.resolve(f"{ALPHA_NAME}@{alpha.content_digest}") == alpha
    assert CATALOG.resolve(f"{ALPHA_NAME}@sha256:deadbeef") is None
    assert CATALOG.resolve("alpha") is None
    assert [hit.name for hit in CATALOG.search("alpha", node="chirp")] == [ALPHA_NAME]
    assert [hit.name for hit in CATALOG.search("alpha", node="public")] == [ALPHA_NAME]
    assert [event.action for event in project.service.audit(REVIEWER, project.id)] == [
        "submit",
        "approved",
    ]


def test_bad_paths_stale_reviews_and_failed_consent_keep_last_good_release(project):
    original = project.approve(project.submit().generation)
    prior = project.worker().public_records()

    project.provider.manifest = (".orrery/stars/../beta.json",)
    project.provider.files.clear()
    with pytest.raises(SourceError, match="invalid_star_path"):
        project.submit()
    assert f"/git/blobs/{SECOND}" not in project.provider.files
    assert project.worker().public_records() == prior

    project.provider.commit = HEAD
    project.provider.manifest = (ALPHA, BETA)
    project.provider.alpha = listing("alpha", summary="Updated Alpha")
    preview = project.service.preview(MANAGER, project.id, HEAD)
    with pytest.raises(ClaimError, match="stale_review"):
        project.submit(HEAD, expected_star_digests=("wrong",))
    project.provider.consent_status["beta"] = "mismatch"
    with pytest.raises(ClaimError, match="consent_unavailable"):
        project.submit(HEAD)
    assert project.service.current(REVIEWER, project.id).candidate is None

    project.provider.consent_status.clear()
    candidate = project.submit(
        HEAD,
        expected_manifest_digest=preview.proposed.manifest_digest,
        expected_active_generation=original.generation,
        expected_star_digests=tuple(star.content_digest for star in preview.proposed.stars),
    )
    project.provider.consent_status["beta"] = 404
    with pytest.raises(ClaimError, match="consent_unavailable"):
        project.approve(candidate.generation)
    assert project.worker().public_records() == prior
    project.provider.consent_status.clear()
    project.provider.manifest = (BETA,)
    latest = project.submit(HEAD)
    with pytest.raises(ClaimError, match="stale_review"):
        project.approve(candidate.generation)
    assert project.worker().public_records() == prior
    assert latest.diff.removed == (ALPHA_NAME,)
    project.approve(latest.generation)
    assert [row.name for row in project.worker().public_records()] == [BETA_NAME]


def test_withdrawn_or_changed_candidate_cannot_win_a_concurrent_approval(project):
    candidate = project.submit()
    entered, resume = Event(), Event()

    def pause_fetch():
        entered.set()
        assert resume.wait(10)

    project.provider.before_consent = pause_fetch
    with ThreadPoolExecutor(max_workers=1) as executor:
        approval = executor.submit(project.approve, candidate.generation)
        try:
            assert entered.wait(10)
            withdrawn = project.worker().withdraw(MANAGER, project.id, candidate.generation)
            assert withdrawn.state == "withdrawn"
            assert not project.worker().public_records()
        finally:
            resume.set()
        with pytest.raises(ClaimError, match="stale_review"):
            approval.result(timeout=10)


def test_transient_withdrawal_and_expiry_are_current_across_catalog_workers(project):
    project.provider.manifest = (ALPHA, BETA)
    project.approve(project.submit().generation)
    assert len(project.worker().public_records()) == 2
    assert project.service.revalidate_due() == 0
    project.now += timedelta(days=1)
    project.provider.consent_status = {"alpha": 404, "beta": 503}
    assert project.worker().revalidate_due() == 1
    assert project.service.revalidate_due() == 0
    assert CATALOG.get(ALPHA_NAME) is None
    assert CATALOG.resolve(BETA_NAME) is not None
    project.provider.consent_status = {"alpha": 200, "beta": 503}
    project.now += timedelta(days=1)
    project.service.revalidate_due()
    assert CATALOG.get(ALPHA_NAME) is None
    project.now += timedelta(days=5)
    assert CATALOG.search("", node="chirp") == ()
    project.provider.consent_status.clear()
    project.service.revalidate(project.id)
    assert not project.worker().public_records()
    project.approve(project.submit().generation)
    assert len(project.worker().public_records()) == 2

    project.now += timedelta(days=90)
    assert not project.worker().public_records()
    assert project.worker().revalidate_due() == 1
    assert project.service.current(MANAGER, project.id).state == "paused"
    with pytest.raises(ClaimError, match="proof_expired"):
        project.submit()


def test_rename_loss_transfer_and_retirement_preserve_prefix_reservation(project):
    project.approve(project.submit().generation)
    project.provider.slug = "renamed"
    project.service.revalidate(project.id)
    assert CATALOG.get(ALPHA_NAME).listing_url == HOST + "renamed"
    project.provider.owner_id = 33
    project.service.revalidate(project.id)
    assert not project.worker().public_records()
    assert project.service.current(REVIEWER, project.id).state == "paused"
    invite = project.service.begin_control(
        REVIEWER,
        project.id,
        HOST + "renamed",
        incoming_subject=INCOMING.subject,
        reason="Repository owner changed",
    )
    assert not invite.challenge
    with pytest.raises(ClaimError):
        project.service.start_control(MANAGER, project.id, invite.request.id)
    incoming = project.worker().start_control(INCOMING, project.id, invite.request.id)
    assert project.service.current(INCOMING, project.id).candidate is None
    assert project.service.current(INCOMING, project.id).active is None
    project.provider.proof = incoming.challenge.encode()
    project.service.submit_control(
        INCOMING,
        project.id,
        incoming.request.id,
        COMMIT,
        incoming.challenge,
    )
    with pytest.raises(ClaimError, match="review_forbidden"):
        project.service.decide_control(INCOMING, project.id, incoming.request.id, **APPROVE)
    project.service.decide_control(REVIEWER, project.id, incoming.request.id, **APPROVE)
    assert project.service.managed(MANAGER).applications == ()
    assert project.worker().managed(INCOMING).applications[0].id == project.id
    with pytest.raises(ClaimError, match="application_not_found"):
        project.submit()
    assert not project.worker().public_records()
    release = project.service.submit(INCOMING, project.id, COMMIT)
    project.approve(release.generation)
    assert CATALOG.get(ALPHA_NAME)
    project.service.retire(INCOMING, project.id, reason="Project ended")
    assert not project.worker().public_records()
    with (
        pytest.raises(ClaimError, match="prefix_unavailable"),
        project.service.claims.standalone_promotion("chirp"),
    ):
        pytest.fail("a retired prefix cannot be reused")


def test_standalone_evidence_uses_exact_listing_digest_and_sealed_callers(project):
    candidate = project.submit()
    url = "https://publisher-alpha.example/.well-known/listing.json"
    raw = project.provider.alpha
    target = listing_to_record(parse_listing(raw, listing_url=url))
    persist_listing(target, parse_listing(raw).as_dict(), store=project.listings)
    with pytest.raises(ClaimError, match="stale_review"):
        project.approve(candidate.generation)
    candidate = project.submit()
    assert candidate.generation > 1
    with pytest.raises(ClaimError, match="evidence_required"):
        project.approve(candidate.generation)
    with pytest.raises(ClaimError, match="invalid_continuity"):
        project.approve(candidate.generation, continuity={ALPHA_NAME: url + "-wrong"})
    for index in range(100):
        project.satisfaction.put(
            SatisfactionRecord(
                "new/alpha",
                "sha256:unrelated",
                "useful",
                str(project.now),
                envelope_id=f"wrong-digest-{index}",
                caller_namespace=f"caller-{index % 10}",
            )
        )
    with pytest.raises(ClaimError, match="evidence_required"):
        project.approve(candidate.generation, continuity={ALPHA_NAME: url})
    for index in range(100):
        project.satisfaction.put(
            SatisfactionRecord(
                "new/alpha",
                target.content_digest,
                "useful",
                str(project.now),
                envelope_id=f"same-digest-{index}",
                caller_namespace=f"caller-{index % 10}",
            )
        )
    approved = project.approve(candidate.generation, continuity={ALPHA_NAME: url})
    assert approved.state == "approved"
    assert project.service.audit(REVIEWER, project.id)[-1].affected == {ALPHA_NAME: url}


def test_expired_control_requires_independent_renewal_and_fresh_release_consent(project):
    old = project.approve(project.submit().generation)
    project.now += timedelta(days=90)
    assert project.worker().revalidate_due() == 1
    assert project.service.current(MANAGER, project.id).state == "paused"
    renewal = project.service.begin_control(MANAGER, project.id, HOST + "sky")
    with pytest.raises(ClaimError, match="invalid_proof"):
        project.service.submit_control(MANAGER, project.id, renewal.request.id, COMMIT, "wrong")
    project.provider.proof = renewal.challenge.encode()
    verified = project.service.submit_control(
        MANAGER,
        project.id,
        renewal.request.id,
        COMMIT,
        renewal.challenge,
    )
    assert verified.verified_commit == COMMIT
    with pytest.raises(ClaimError, match="review_forbidden"):
        project.service.decide_control(MANAGER, project.id, renewal.request.id, **APPROVE)
    detail = project.worker().decide_control(REVIEWER, project.id, renewal.request.id, **APPROVE)
    assert detail.state == "approved" and detail.active.generation == old.generation
    assert not project.worker().public_records()
    project.service.revalidate_due()
    assert not project.worker().public_records()
    fresh = project.approve(project.submit().generation)
    assert fresh.generation > old.generation and CATALOG.get(ALPHA_NAME)


def test_unrelated_standalone_desired_name_and_quiet_flag_do_not_veto_release(project):
    url = "https://unrelated.example/.well-known/listing.json"
    raw = listing("alpha", endpoint="https://unrelated.example/mcp")
    doc = parse_listing(raw, listing_url=url)
    persist_listing(listing_to_record(doc), doc.as_dict(), store=project.listings)
    set_quiet(url, store=project.listings)
    configure_listing_store(project.listings)
    try:
        release = project.submit()
        assert release.diff.standalone_overlaps[0].listing_url == url
        assert project.approve(release.generation).state == "approved"
        assert [hit.name for hit in CATALOG.search(ALPHA_NAME, node="public")] == [ALPHA_NAME]
    finally:
        configure_listing_store(None)


@pytest.mark.issue(650)
def test_first_party_release_requires_distinct_action_and_fresh_consent(database_url):
    owner = Actor(GITHUB_ISSUER, "22", first_party_owner_id="22")
    project = Harness(database_url, manager=owner, reviewer=owner)
    service = project.service
    candidate = project.submit()
    assert project.worker().public_records() == ()
    for actor in (
        Actor(GITHUB_ISSUER, "22"),
        Actor(GITHUB_ISSUER, "99", first_party_owner_id="99"),
    ):
        with pytest.raises(ClaimError, match="review_forbidden"):
            service.decide(actor, project.id, candidate.generation, **APPROVE)
    with pytest.raises(ClaimError, match="review_forbidden"):
        service.pause(owner, project.id, reason="not a reviewer")
    with pytest.raises(ClaimError, match="review_forbidden"):
        service.decide(owner, project.id, candidate.generation, "reject", reason="not a reviewer")
    with pytest.raises(ClaimError, match="review_forbidden"):
        service.queue(owner)
    project.provider.consent_status["alpha"] = "mismatch"
    with pytest.raises(ClaimError, match="consent_unavailable"):
        service.decide(owner, project.id, candidate.generation, **APPROVE)
    project.provider.consent_status.clear()
    assert project.worker().public_records() == ()
    approved = service.decide(owner, project.id, candidate.generation, **APPROVE)
    assert approved.state == "approved"
    assert service.decide(owner, project.id, candidate.generation, **APPROVE) == approved
    (record,) = project.worker().public_records()
    assert record.name == ALPHA_NAME and not record.oracle_ok
    submitted, decision = service.audit(owner, project.id)
    assert submitted.action == "submit"
    assert decision.action == "first_party_approved" and decision.actor == owner.account
    assert decision.reason == APPROVE["reason"] and decision.affected == {}


@pytest.mark.issue(650)
def test_control_change_during_consent_prevents_owner_approval(database_url):
    owner = Actor(GITHUB_ISSUER, "22", first_party_owner_id="22")
    project = Harness(database_url, manager=owner, reviewer=owner)
    candidate = project.submit()

    def start_transfer():
        project.provider.before_consent = None
        project.service.begin_control(
            owner, project.id, HOST + "sky", incoming_subject="33", reason="Moving project"
        )

    project.provider.before_consent = start_transfer
    with pytest.raises(ClaimError, match="review_forbidden"):
        project.service.decide(owner, project.id, candidate.generation, **APPROVE)
    detail = project.worker().current(owner, project.id)
    assert detail.control.intent == "transfer" and detail.candidate == candidate
    with pytest.raises(ClaimError, match="review_forbidden"):
        project.service.decide_control(owner, project.id, detail.control.id, **APPROVE)
    assert project.worker().public_records() == ()

    # An abandoned control request has no effect once its challenge expires.
    project.now = detail.control.expires_at
    approved = project.service.decide(owner, project.id, candidate.generation, **APPROVE)
    assert approved.state == "approved"
