"""Application acceptance against an offline fixture and an opt-in PostgreSQL instance."""

from __future__ import annotations

import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from threading import Barrier, Lock
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql

from projects import (
    Actor,
    Application,
    AuditEvent,
    ClaimError,
    Draft,
    PostgresClaimStore,
    PrefixClaims,
    ProjectApplications,
)
from projects.store import ExternalKind

pytestmark = pytest.mark.issue(570)

APPLICANT = Actor("oidc", "maintainer")
REVIEWER = Actor("oidc", "reviewer", reviewer=True)
OTHER = Actor("another-issuer", "maintainer")
T0 = datetime(2026, 1, 1, tzinfo=UTC)
PROOF = "a" * 40
AMENDMENT = "b" * 40


class MemoryTransaction:
    def __init__(self) -> None:
        self.applications = {}
        self.events = []
        self.external = {}

    def get(self, application_id: str) -> tuple[Application, str | None]:
        if application_id not in self.applications:
            raise ClaimError("application_not_found")
        return self.applications[application_id]

    def list_applicant(
        self, account: tuple[str, str], after: str, limit: int
    ) -> tuple[Application, ...]:
        return tuple(
            app
            for app, _ in sorted(self.applications.values(), key=lambda row: row[0].id)
            if app.applicant == account and app.id > after
        )[:limit]

    def list_pending_review(
        self, account: tuple[str, str], now: datetime, after: str, limit: int
    ) -> tuple[Application, ...]:
        return tuple(
            app
            for app, _ in sorted(self.applications.values(), key=lambda row: row[0].id)
            if app.applicant != account
            and app.state == "pending"
            and app.verified_at is not None
            and app.claim_expires_at is not None
            and app.claim_expires_at > now
            and app.id > after
        )[:limit]

    def revision(self, application_id: str) -> int | None:
        return len(self.audit(application_id)) or None

    def insert(self, app: Application, fingerprint: str) -> None:
        assert app.id not in self.applications
        self.update(app, fingerprint)

    def update(self, app: Application, fingerprint: str | None) -> None:
        self.applications[app.id] = app, fingerprint

    def has_project_prefix(self, prefix: str, now: datetime) -> bool:
        return any(
            app.prefix == prefix and self._holds(app, now) for app, _ in self.applications.values()
        )

    def has_project_repo(self, repo_id: int, now: datetime) -> bool:
        return any(
            app.repo_id == repo_id and self._holds(app, now)
            for app, _ in self.applications.values()
        )

    @staticmethod
    def _holds(app: Application, now: datetime) -> bool:
        return app.state == "approved" or (
            app.state in ("pending", "changes_requested") and now < app.claim_expires_at
        )

    def due(self, now: datetime) -> tuple[Application, ...]:
        return tuple(
            app
            for app, _ in self.applications.values()
            if app.state in ("pending", "changes_requested") and now >= app.claim_expires_at
        )

    def log(self, event: AuditEvent) -> None:
        self.events.append(event)

    def audit(self, application_id: str) -> tuple[AuditEvent, ...]:
        return tuple(event for event in self.events if event.application_id == application_id)

    def external_kind(self, prefix: str) -> ExternalKind | None:
        return self.external.get(prefix)

    def occupy_external(self, prefix: str, kind: ExternalKind) -> None:
        self.external.setdefault(prefix, kind)


class MemoryStore:
    def __init__(self) -> None:
        self._lock = Lock()
        self._data = MemoryTransaction()

    @contextmanager
    def transaction(self) -> Iterator[MemoryTransaction]:
        with self._lock:
            tx = MemoryTransaction()
            tx.applications.update(self._data.applications)
            tx.events.extend(self._data.events)
            tx.external.update(self._data.external)
            yield tx
            self._data = tx


@dataclass
class Fixture:
    store: MemoryStore | PostgresClaimStore
    dsn: str | None
    now: datetime = T0

    def service(self, *, restart: bool = False) -> ProjectApplications:
        store = PostgresClaimStore(self.dsn) if restart and self.dsn else self.store
        return ProjectApplications(
            PrefixClaims(
                store,
                has_canonical_prefix={"existing", "first-party"}.__contains__,
                has_private_prefix={"legacy-private"}.__contains__,
                clock=lambda: self.now,
            )
        )


@pytest.fixture(params=["offline", "postgres"])
def backend(request) -> Iterator[Fixture]:
    if request.param == "offline":
        yield Fixture(MemoryStore(), None)
        return
    base_dsn = os.environ.get("ORRERY_PROJECT_TEST_DSN")
    if not base_dsn:
        pytest.skip("set ORRERY_PROJECT_TEST_DSN to a disposable local PostgreSQL database")
    schema = "test_project_claim_" + uuid4().hex
    with psycopg.connect(base_dsn, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        dsn = psycopg.conninfo.make_conninfo(base_dsn, options=f"-c search_path={schema}")
        try:
            yield Fixture(PostgresClaimStore(dsn), dsn)
        finally:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


@dataclass(frozen=True)
class VerifiedProof:
    repo_id: int
    owner_id: int
    prefix: str
    commit: str
    challenge_fingerprint: str
    repository: str = "https://github.com/example/project"


def _proof(draft: Draft) -> VerifiedProof:
    app = draft.application
    return VerifiedProof(
        app.repo_id, app.owner_id, app.prefix, PROOF, sha256(draft.challenge.encode()).hexdigest()
    )


def _submit(service: ProjectApplications, draft: Draft, actor: Actor = APPLICANT) -> Application:
    return service.submit(actor, draft.application.id, _proof(draft))


def _begin(service: ProjectApplications, repo_id: int = 1, prefix: str = " ChIRp ") -> Draft:
    return service.begin(APPLICANT, repo_id=repo_id, owner_id=10, prefix=prefix)


def test_proof_bound_to_authenticated_app_and_single_use(backend: Fixture) -> None:
    service = backend.service()
    draft = _begin(service)
    app_id = draft.application.id
    assert draft.application.prefix == "chirp"
    assert draft.challenge not in repr(draft)
    with pytest.raises(ClaimError, match="application_not_found"):
        _submit(service, draft, OTHER)
    with pytest.raises(ClaimError, match="application_not_found"):
        service.get(REVIEWER, app_id)
    proof = _proof(draft)
    for wrong in (
        replace(proof, repo_id=2),
        replace(proof, owner_id=2),
        replace(proof, prefix="kida"),
        replace(proof, commit="a" * 39),
        replace(proof, challenge_fingerprint="f" * 64),
    ):
        with pytest.raises(ClaimError, match="invalid_proof"):
            service.submit(APPLICANT, app_id, wrong)
    same_binding = _begin(service)
    with pytest.raises(ClaimError, match="invalid_proof"):
        service.submit(APPLICANT, same_binding.application.id, proof)
    pending = _submit(service, draft)
    assert pending.state == "pending"
    assert pending.verified_at == T0
    assert pending.verified_commit == PROOF
    assert pending.claim_expires_at == T0 + timedelta(days=7)
    assert pending.control_expires_at == T0 + timedelta(days=90)
    assert pending.repository == proof.repository
    with pytest.raises(ClaimError, match="invalid_state"):
        _submit(service, draft)
    assert service.get(REVIEWER, app_id) == pending
    assert [event.action for event in service.audit(REVIEWER, app_id)] == ["begin", "submit"]


def test_review_amend_approve_restart_and_audit(backend: Fixture) -> None:
    service = backend.service()
    draft = _begin(service)
    pending = _submit(service, draft)
    self_reviewer = replace(APPLICANT, reviewer=True)
    with pytest.raises(ClaimError, match="review_forbidden"):
        service.approve(self_reviewer, pending.id, reviewed_commit=PROOF)
    with pytest.raises(ClaimError, match="application_not_found"):
        service.audit(OTHER, pending.id)
    with pytest.raises(ClaimError, match="invalid_state"):
        service.amend(APPLICANT, pending.id, commit=AMENDMENT)
    assert service.request_changes(REVIEWER, pending.id).state == "changes_requested"
    backend.now += timedelta(days=1)
    amended = service.amend(APPLICANT, pending.id, commit=AMENDMENT)
    assert amended.verified_commit == PROOF
    assert amended.candidate_commit == AMENDMENT
    assert amended.claim_expires_at == pending.claim_expires_at
    with pytest.raises(ClaimError, match="stale_review"):
        service.approve(REVIEWER, pending.id, reviewed_commit=PROOF)
    approved = service.approve(REVIEWER, pending.id, reviewed_commit=AMENDMENT)
    assert approved.state == "approved"

    backend.now += timedelta(days=90)
    restarted = backend.service(restart=True)
    assert restarted.get(APPLICANT, pending.id) == approved
    with pytest.raises(ClaimError, match="prefix_unavailable"):
        _submit(restarted, _begin(restarted, repo_id=2))
    with pytest.raises(ClaimError, match="prefix_unavailable"):
        _submit(restarted, _begin(restarted, prefix="kida"))
    assert _submit(restarted, _begin(restarted, repo_id=2, prefix="kida")).state == "pending"
    audit = restarted.audit(APPLICANT, pending.id)
    assert [(event.before, event.after) for event in audit] == [
        (None, "draft"),
        ("draft", "pending"),
        ("pending", "changes_requested"),
        ("changes_requested", "pending"),
        ("pending", "approved"),
    ]
    assert {event.application_id for event in audit} == {pending.id}
    assert audit[-1].actor == REVIEWER.account
    assert audit[-1].at == T0 + timedelta(days=1)
    assert audit[-1].reason == "review_approved"
    assert draft.challenge not in repr(audit)
    assert _proof(draft).challenge_fingerprint not in repr(audit)


def test_expiry_rejection_withdrawal_and_new_applications(backend: Fixture) -> None:
    service = backend.service()
    draft = _begin(service)
    backend.now += timedelta(hours=24)
    with pytest.raises(ClaimError, match="proof_expired"):
        _submit(service, draft)

    pending = _submit(service, _begin(service))
    backend.now += timedelta(days=7)
    with pytest.raises(ClaimError, match="claim_expired"):
        service.approve(REVIEWER, pending.id, reviewed_commit=PROOF)
    assert service.expire() == 1
    assert service.expire() == 0
    assert service.get(APPLICANT, pending.id).state == "expired"
    expiry = service.audit(APPLICANT, pending.id)[-1]
    assert expiry.actor is None
    assert expiry.reason == "claim_window_elapsed"

    rejected = _submit(service, _begin(service))
    assert service.reject(REVIEWER, rejected.id).state == "rejected"
    withdrawn = _submit(service, _begin(service))
    assert service.withdraw(APPLICANT, withdrawn.id).state == "withdrawn"
    resubmitted = _submit(service, _begin(service))
    backend.now += timedelta(days=7)
    next_app = _submit(service, _begin(service))
    assert service.get(APPLICANT, resubmitted.id).state == "expired"
    assert next_app.state == "pending"


def test_existing_and_external_claims(backend: Fixture) -> None:
    service = backend.service()
    for reserved in ("docs", "api", "stars", "new", "projects", "skills", "coverage"):
        with pytest.raises(ClaimError, match="prefix_unavailable"):
            _begin(service, prefix=reserved)
    for occupied in ("legacy-private", "existing", "first-party"):
        with pytest.raises(ClaimError, match="prefix_unavailable"):
            _submit(service, _begin(service, prefix=occupied))
    with service.claims.private_provision("private-new"):
        pass
    with service.claims.standalone_promotion("canonical-new"):
        pass
    with service.claims.first_party_registration("canonical-new"):
        pass
    for occupied in ("private-new", "canonical-new"):
        with pytest.raises(ClaimError, match="prefix_unavailable"):
            _submit(service, _begin(service, prefix=occupied))
    with (
        pytest.raises(ClaimError, match="prefix_unavailable"),
        service.claims.standalone_promotion("private-new"),
    ):
        pytest.fail("private prefix was offered for standalone promotion")

    with (
        pytest.raises(RuntimeError, match="competing write failed"),
        service.claims.private_provision("chirp"),
    ):
        raise RuntimeError("competing write failed")
    pending = _submit(service, _begin(service))
    for operation in (service.claims.private_provision, service.claims.standalone_promotion):
        with pytest.raises(ClaimError, match="prefix_unavailable"), operation("chirp"):
            pytest.fail("project reservation was offered to a competing writer")
    service.withdraw(APPLICANT, pending.id)
    with service.claims.standalone_promotion("chirp"):
        pass


@pytest.mark.parametrize("conflict", ["prefix", "repository", "private", "canonical"])
def test_concurrent_claims_have_one_winner(backend: Fixture, conflict: str) -> None:
    first = backend.service()
    second = backend.service(restart=True)
    a = _begin(first)
    b = _begin(
        second,
        repo_id=1 if conflict == "repository" else 2,
        prefix="kida" if conflict == "repository" else "chirp",
    )
    barrier = Barrier(2)

    def submit(service: ProjectApplications, draft: Draft, *, external: bool = False) -> str:
        barrier.wait(timeout=10)
        try:
            if external:
                write = (
                    service.claims.private_provision
                    if conflict == "private"
                    else service.claims.standalone_promotion
                )
                with write(draft.application.prefix):
                    return "winner"
            _submit(service, draft)
        except ClaimError as error:
            return error.code
        return "winner"

    with ThreadPoolExecutor(max_workers=2) as executor:
        one = executor.submit(submit, first, a)
        two = executor.submit(submit, second, b, external=conflict in ("private", "canonical"))
        assert sorted([one.result(timeout=15), two.result(timeout=15)]) == [
            "prefix_unavailable",
            "winner",
        ]
