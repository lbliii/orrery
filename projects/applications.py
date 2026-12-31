"""Application and approval service for GitHub namespace claims."""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING, Literal, Protocol
from uuid import uuid4

from .claims import ClaimError, PrefixClaims, project_prefix
from .identity import GITHUB_ISSUER

if TYPE_CHECKING:
    from .store import ClaimTransaction

PROOF_WINDOW = timedelta(hours=24)
CLAIM_WINDOW = timedelta(days=7)
CONTROL_WINDOW = timedelta(days=90)
_COMMIT = re.compile(r"[0-9a-fA-F]{40}")
_FINGERPRINT = re.compile(r"[0-9a-f]{64}")
_PAGE_CURSOR = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_MAX_PAGE_SIZE = 100

State = Literal[
    "draft", "pending", "changes_requested", "approved", "withdrawn", "rejected", "expired"
]


@dataclass(frozen=True, slots=True)
class Actor:
    """Identity and reviewer entitlement resolved by the trusted server adapter."""

    issuer: str
    subject: str
    reviewer: bool = False
    first_party_owner_id: str | None = None

    def __post_init__(self) -> None:
        if not self.issuer or not self.subject:
            raise ClaimError("invalid_actor")

    @property
    def account(self) -> tuple[str, str]:
        return self.issuer, self.subject

    def is_first_party_owner(self, app: Application) -> bool:
        """Match the configured GitHub account to both applicant and proven repo owner."""
        return (
            self.issuer == GITHUB_ISSUER
            and self.subject == self.first_party_owner_id == str(app.owner_id)
            and self.account == app.applicant
            and app.verified_at is not None
        )


@dataclass(frozen=True, slots=True)
class Application:
    id: str
    applicant: tuple[str, str]
    repo_id: int
    owner_id: int
    prefix: str
    state: State
    proof_expires_at: datetime
    claim_expires_at: datetime | None = None
    control_expires_at: datetime | None = None
    verified_at: datetime | None = None
    verified_commit: str | None = None
    candidate_commit: str | None = None
    repository: str | None = None


@dataclass(frozen=True, slots=True)
class ApplicationPage:
    applications: tuple[Application, ...]
    next_cursor: str | None


def _page_start(after: str | None, limit: int) -> str:
    if type(limit) is not int or not 1 <= limit <= _MAX_PAGE_SIZE:
        raise ClaimError("invalid_page_size")
    if after is None:
        return ""
    if not isinstance(after, str) or not _PAGE_CURSOR.fullmatch(after):
        raise ClaimError("invalid_cursor")
    return after


def _page(apps: tuple[Application, ...], limit: int) -> ApplicationPage:
    return ApplicationPage(apps[:limit], apps[limit - 1].id if len(apps) > limit else None)


@dataclass(frozen=True, slots=True)
class Draft:
    application: Application
    challenge: str = field(repr=False)


class ProofEvidence(Protocol):
    """Structural result of the trusted default-branch proof verifier."""

    @property
    def repo_id(self) -> int: ...
    @property
    def owner_id(self) -> int: ...
    @property
    def prefix(self) -> str: ...
    @property
    def commit(self) -> str: ...
    @property
    def challenge_fingerprint(self) -> str: ...
    @property
    def repository(self) -> str: ...


@dataclass(frozen=True, slots=True)
class AuditEvent:
    application_id: str
    actor: tuple[str, str] | None
    at: datetime
    action: str
    reason: str
    before: State | None
    after: State


class ProjectApplications:
    """Manage prefix review using authenticated actors and verified evidence only."""

    def __init__(self, claims: PrefixClaims) -> None:
        self.claims = claims

    def begin(self, actor: Actor, *, repo_id: int, owner_id: int, prefix: str) -> Draft:
        prefix = project_prefix(prefix)
        if any(type(value) is not int or not 0 < value < 2**63 for value in (repo_id, owner_id)):
            raise ClaimError("invalid_repository_identity")
        token = secrets.token_urlsafe(32)
        with self.claims.store.transaction() as tx:
            now = self.claims.clock()
            app = Application(
                str(uuid4()),
                actor.account,
                repo_id,
                owner_id,
                prefix,
                "draft",
                now + PROOF_WINDOW,
            )
            tx.insert(app, sha256(token.encode()).hexdigest())
            self._log(tx, actor, now, "begin", "proof_issued", None, app)
        return Draft(app, token)

    def submit(self, actor: Actor, application_id: str, proof: ProofEvidence) -> Application:
        """Consume valid evidence and reserve the prefix in the same transaction."""
        with self.claims.store.transaction() as tx:
            now = self.claims.clock()
            app, fingerprint = tx.get(application_id)
            self._require_applicant(actor, app)
            if app.state != "draft" or fingerprint is None:
                raise ClaimError("invalid_state")
            if now >= app.proof_expires_at:
                raise ClaimError("proof_expired")
            if (
                type(proof.repo_id) is not int
                or type(proof.owner_id) is not int
                or (proof.repo_id, proof.owner_id, proof.prefix)
                != (app.repo_id, app.owner_id, app.prefix)
                or not _COMMIT.fullmatch(proof.commit)
                or not _FINGERPRINT.fullmatch(proof.challenge_fingerprint)
                or not secrets.compare_digest(proof.challenge_fingerprint, fingerprint)
            ):
                raise ClaimError("invalid_proof")
            self._expire_due(tx, now)
            self.claims.ensure_project_available(
                tx, prefix=app.prefix, repo_id=app.repo_id, now=now
            )
            result = replace(
                app,
                state="pending",
                claim_expires_at=now + CLAIM_WINDOW,
                control_expires_at=now + CONTROL_WINDOW,
                verified_at=now,
                verified_commit=proof.commit.lower(),
                candidate_commit=proof.commit.lower(),
                repository=proof.repository,
            )
            tx.update(result, None)
            self._log(tx, actor, now, "submit", "control_verified", app.state, result)
        return result

    def get(self, actor: Actor, application_id: str) -> Application:
        """Read own applications or a submitted application as a reviewer."""
        with self.claims.store.transaction() as tx:
            app, _ = tx.get(application_id)
            self._require_reader(actor, app)
            return app

    def list_mine(
        self, actor: Actor, *, after: str | None = None, limit: int = 25
    ) -> ApplicationPage:
        """Page the actor's own applications by application ID."""
        start = _page_start(after, limit)
        with self.claims.store.transaction() as tx:
            return _page(tx.list_applicant(actor.account, start, limit + 1), limit)

    def list_pending_review(
        self, actor: Actor, *, after: str | None = None, limit: int = 25
    ) -> ApplicationPage:
        """Page unexpired submissions awaiting this independent reviewer."""
        if not actor.reviewer:
            raise ClaimError("review_forbidden")
        start = _page_start(after, limit)
        with self.claims.store.transaction() as tx:
            now = self.claims.clock()
            return _page(tx.list_pending_review(actor.account, now, start, limit + 1), limit)

    def audit(self, actor: Actor, application_id: str) -> tuple[AuditEvent, ...]:
        with self.claims.store.transaction() as tx:
            app, _ = tx.get(application_id)
            self._require_reader(actor, app)
            return tx.audit(app.id)

    def amend(self, actor: Actor, application_id: str, *, commit: str) -> Application:
        """Resubmit reviewed material at a pinned commit within the existing hold."""
        if not _COMMIT.fullmatch(commit):
            raise ClaimError("invalid_revision")
        return self._transition(
            actor,
            application_id,
            "amend",
            "material_resubmitted",
            "pending",
            ("changes_requested",),
            candidate_commit=commit.lower(),
        )

    def withdraw(self, actor: Actor, application_id: str) -> Application:
        return self._transition(
            actor,
            application_id,
            "withdraw",
            "applicant_withdrew",
            "withdrawn",
            ("draft", "pending", "changes_requested"),
        )

    def request_changes(
        self, actor: Actor, application_id: str, *, reviewed_commit: str | None = None
    ) -> Application:
        return self._transition(
            actor,
            application_id,
            "request_changes",
            "review_changes_requested",
            "changes_requested",
            ("pending",),
            review=True,
            reviewed_commit=reviewed_commit,
        )

    def reject(
        self, actor: Actor, application_id: str, *, reviewed_commit: str | None = None
    ) -> Application:
        return self._transition(
            actor,
            application_id,
            "reject",
            "review_rejected",
            "rejected",
            ("pending", "changes_requested"),
            review=True,
            reviewed_commit=reviewed_commit,
        )

    def approve(self, actor: Actor, application_id: str, *, reviewed_commit: str) -> Application:
        """Approve only the candidate revision that the reviewer saw."""
        return self._transition(
            actor,
            application_id,
            "approve",
            "review_approved",
            "approved",
            ("pending",),
            review=True,
            reviewed_commit=reviewed_commit.lower(),
        )

    def expire(self) -> int:
        """Record expired pending holds. Timestamp checks free them even before a sweep."""
        with self.claims.store.transaction() as tx:
            now = self.claims.clock()
            return self._expire_due(tx, now)

    def _expire_due(self, tx: ClaimTransaction, now: datetime) -> int:
        expired = tx.due(now)
        for app in expired:
            result = replace(app, state="expired")
            tx.update(result, None)
            self._log(tx, None, now, "expire", "claim_window_elapsed", app.state, result)
        return len(expired)

    @staticmethod
    def _require_applicant(actor: Actor, app: Application) -> None:
        if actor.account != app.applicant:
            raise ClaimError("application_not_found")

    @staticmethod
    def _require_reader(actor: Actor, app: Application) -> None:
        if actor.account != app.applicant and (not actor.reviewer or app.verified_at is None):
            raise ClaimError("application_not_found")

    def _transition(
        self,
        actor: Actor,
        application_id: str,
        action: str,
        reason: str,
        state: State,
        allowed: tuple[State, ...],
        *,
        review: bool = False,
        candidate_commit: str | None = None,
        reviewed_commit: str | None = None,
    ) -> Application:
        with self.claims.store.transaction() as tx:
            now = self.claims.clock()
            app, _ = tx.get(application_id)
            if review:
                self._require_reader(actor, app)
                if action == "approve" and actor.is_first_party_owner(app):
                    reason = "first_party_approved"
                elif not actor.reviewer or actor.account == app.applicant:
                    raise ClaimError("review_forbidden")
            else:
                self._require_applicant(actor, app)
            if app.state == "expired" or (
                app.state in ("pending", "changes_requested")
                and app.claim_expires_at is not None
                and now >= app.claim_expires_at
            ):
                raise ClaimError("claim_expired")
            if app.state not in allowed:
                raise ClaimError("invalid_state")
            if state == "approved" and (
                app.control_expires_at is None or now >= app.control_expires_at
            ):
                raise ClaimError("proof_expired")
            if reviewed_commit is not None and app.candidate_commit != reviewed_commit:
                raise ClaimError("stale_review")
            result = replace(
                app, state=state, candidate_commit=candidate_commit or app.candidate_commit
            )
            tx.update(result, None)
            self._log(tx, actor, now, action, reason, app.state, result)
            return result

    @staticmethod
    def _log(
        tx: ClaimTransaction,
        actor: Actor | None,
        now: datetime,
        action: str,
        reason: str,
        before: State | None,
        app: Application,
    ) -> None:
        tx.log(
            AuditEvent(
                app.id, actor.account if actor else None, now, action, reason, before, app.state
            )
        )
