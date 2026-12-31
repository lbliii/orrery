"""Reviewed, atomic publication of a project's pinned Star declarations."""

from __future__ import annotations

import secrets
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from listings.fetch import fetch_public_https
from listings.promote import promotion_ready
from listings.records import listing_to_record
from listings.skills import SkillBundle
from listings.store import listing_store_from_env
from trust.satisfaction import get_satisfaction_store

from .applications import (
    CONTROL_WINDOW,
    PROOF_WINDOW,
    Actor,
    Application,
    ApplicationPage,
    _page,
    _page_start,
)
from .claims import ClaimError, PrefixClaims
from .consent import ConsentTransport, ReleaseConsent, check_release_consent
from .github import SourceError
from .publication_store import ControlRequest, ProjectRelease, Publication, PublicationAudit
from .release_diff import ReleaseDiff, compare_releases
from .source import ProjectSource, ReleasePreview

if TYPE_CHECKING:
    from collections.abc import Callable

    from catalog.models import ResolveRecord
    from listings.store import ListingRow, ListingStore
    from trust.satisfaction import SatisfactionStore

    from .publication_store import PublicationStore
    from .store import ClaimTransaction

_LOST_CONTROL = frozenset({"repository_unavailable", "repository_identity_changed"})
_RECHECK = timedelta(days=1)
_LEASE = timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class PublicationDetail:
    application: Application
    active: ProjectRelease | None
    candidate: ProjectRelease | None
    state: str
    manager: tuple[str, str]
    repository: str
    owner_id: int
    control_expires_at: datetime
    revision: int
    control: ControlRequest | None


@dataclass(frozen=True, slots=True)
class ControlDraft:
    request: ControlRequest
    challenge: str = field(repr=False)


def _audit(
    store: PublicationStore,
    project: Publication,
    now: datetime,
    action: str,
    reason: str,
    *,
    actor: Actor | None = None,
    before: str | None = None,
    after: str | None = None,
    generation: int | None = None,
    control_id: str | None = None,
    affected: dict[str, str] | None = None,
) -> None:
    store.log(
        project.application_id,
        PublicationAudit(
            actor.account if actor else None,
            now,
            action,
            reason,
            before,
            after or project.state,
            generation,
            control_id,
            affected or {},
        ),
    )


def _set_activity_generations(
    previous: Publication, current: Publication, now: datetime
) -> Publication:
    """Keep per-Star continuity across release changes while eligibility is unbroken."""
    activity = {}
    if current.state == "approved" and current.control_expires_at > now:
        continuous = (
            previous.state == "approved"
            and previous.owner_id == current.owner_id
            and previous.control_expires_at > now
        )
        for name, expiry in current.eligible.items():
            if expiry is None or expiry <= now:
                continue
            prior_expiry = previous.eligible.get(name)
            prior = previous.activity_generations.get(name)
            activity[name] = (
                prior if continuous and prior_expiry and prior_expiry > now and prior
                else (uuid4().hex, now)
            )
    return replace(current, activity_generations=activity)


def _manager(actor: Actor, project: Publication) -> None:
    if actor.account != project.manager:
        raise ClaimError("application_not_found")


def _reviewer(actor: Actor, app: Application, project: Publication) -> None:
    if (
        not actor.reviewer
        or actor.account in (app.applicant, project.manager)
        or (project.control is not None and actor.account == project.control.account)
    ):
        raise ClaimError("review_forbidden")


def is_first_party_manager(
    actor: Actor, app: Application, project: Publication | PublicationDetail, *, now: datetime
) -> bool:
    """Only the original owner still managing the project can approve a release."""
    return (
        actor.is_first_party_owner(app)
        and actor.account == project.manager
        and project.owner_id == app.owner_id
        and (project.control is None or project.control.expires_at <= now)
    )


def _release_reviewer(
    actor: Actor, app: Application, project: Publication, decision: str, now: datetime
) -> None:
    if decision == "approve" and is_first_party_manager(actor, app, project, now=now):
        return
    _reviewer(actor, app, project)


def _ready(project: Publication, now: datetime) -> None:
    if now >= project.control_expires_at:
        raise ClaimError("proof_expired")
    if project.state != "approved":
        raise ClaimError("invalid_state")


def _reason(reason: str) -> str:
    reason = reason.strip()
    if not reason or len(reason) > 500:
        raise ClaimError("invalid_reason")
    return reason


def _material(preview: ReleasePreview) -> tuple:
    return (
        preview.identity.repo_id,
        preview.identity.owner_id,
        preview.prefix,
        preview.commit,
        preview.manifest_digest,
        tuple(sorted(preview.stars, key=lambda star: star.name)),
    )


class ProjectPublication:
    def __init__(
        self,
        claims: PrefixClaims,
        *,
        source: ProjectSource | None = None,
        consent_transport: ConsentTransport = fetch_public_https,
        clock: Callable[[], datetime] | None = None,
        listings: ListingStore | None = None,
        satisfaction: SatisfactionStore | None = None,
    ) -> None:
        self.claims = claims
        self.source = source if source is not None else ProjectSource()
        self.consent_transport = consent_transport
        self.clock = clock if clock is not None else claims.clock
        self.listings = listings
        self.satisfaction = satisfaction

    @staticmethod
    def _project(tx: ClaimTransaction, application_id: str) -> tuple[Application, Publication]:
        app, _ = tx.get(application_id)
        if app.state != "approved" or not app.repository or app.control_expires_at is None:
            raise ClaimError("application_not_found")
        state = tx.publications.get(app.id)
        return app, state or Publication(
            app.id, app.applicant, app.owner_id, app.repository, app.control_expires_at
        )

    @staticmethod
    def _detail(
        store: PublicationStore,
        app: Application,
        project: Publication,
        now: datetime,
        *,
        control_only: bool = False,
    ) -> PublicationDetail:
        active = candidate = None
        if not control_only:
            active = store.release(app.id, project.active_generation)
            if project.latest_generation != project.active_generation:
                candidate = store.release(app.id, project.latest_generation)
        state = project.state
        if state == "approved" and now >= project.control_expires_at:
            state = "paused"
        return PublicationDetail(
            app,
            active,
            candidate,
            state,
            project.manager,
            project.repository,
            project.owner_id,
            project.control_expires_at,
            project.revision,
            replace(project.control, fingerprint=None) if project.control else None,
        )

    def current(self, actor: Actor, application_id: str) -> PublicationDetail:
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            incoming = project.control is not None and actor.account == project.control.account
            if (
                actor.account != project.manager
                and not incoming
                and (not actor.reviewer or actor.account == app.applicant)
            ):
                raise ClaimError("application_not_found")
            return self._detail(
                tx.publications,
                app,
                project,
                self.clock(),
                control_only=incoming and actor.account != project.manager,
            )

    def audit(self, actor: Actor, application_id: str) -> tuple[PublicationAudit, ...]:
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            if actor.account != project.manager:
                _reviewer(actor, app, project)
            return tx.publications.audit(app.id)

    def managed(
        self, actor: Actor, *, after: str | None = None, limit: int = 25
    ) -> ApplicationPage:
        cursor = _page_start(after, limit)
        with self.claims.store.transaction() as tx:
            ids = tx.publications.managed(actor.account, cursor, limit + 1)
            return _page(tuple(tx.get(app_id)[0] for app_id in ids), limit)

    def queue(self, actor: Actor, *, after: str | None = None, limit: int = 25) -> ApplicationPage:
        if not actor.reviewer:
            raise ClaimError("review_forbidden")
        cursor = _page_start(after, limit)
        with self.claims.store.transaction() as tx:
            ids = tx.publications.queue(actor.account, cursor, limit + 1, self.clock())
            return _page(tuple(tx.get(app_id)[0] for app_id in ids), limit)

    def _load(self, app: Application, project: Publication, commit: str) -> ReleasePreview:
        try:
            identity = self.source.current_repository(project.repository, app.repo_id)
            if identity.owner_id != project.owner_id:
                raise SourceError("repository_identity_changed")
            return self.source.preview_release(
                identity.repository,
                repo_id=app.repo_id,
                owner_id=project.owner_id,
                prefix=app.prefix,
                commit=commit,
            )
        except SourceError as exc:
            if exc.code in _LOST_CONTROL:
                self._pause_lost(project, exc.code)
            raise

    def _pause_lost(self, project: Publication, reason: str) -> None:
        with self.claims.store.transaction() as tx:
            _, current = self._project(tx, project.application_id)
            if (
                current.revision == project.revision
                and current.active_generation == project.active_generation
                and current.repository == project.repository
                and current.state == "approved"
            ):
                self._set_state(tx.publications, current, "paused", self.clock(), reason)

    def _consent(self, preview: ReleasePreview, *, require_all: bool) -> ReleaseConsent:
        result = check_release_consent(
            preview,
            transport=self.consent_transport,
            clock=self.clock,
        )
        if require_all and not result.is_verified(preview, now=self.clock()):
            raise ClaimError("consent_unavailable")
        return result

    def _listing_rows(self) -> tuple[tuple[ListingRow, ...], tuple[ListingRow, ...]]:
        store = self.listings if self.listings is not None else listing_store_from_env()
        return store.load_all(), store.load_history()

    @staticmethod
    def _diff(
        proposed: ReleasePreview,
        active: ProjectRelease | None,
        current: tuple[ListingRow, ...],
        historic: tuple[ListingRow, ...],
    ) -> ReleaseDiff:
        prior = active.preview if active else None
        if prior is not None and prior.identity.owner_id != proposed.identity.owner_id:
            # A reviewed transfer preserves the project identity, including its removed names.
            prior = replace(prior, identity=proposed.identity)
        return compare_releases(
            proposed,
            current=prior,
            current_listings=current,
            historical_listings=historic,
        )

    def preview(self, actor: Actor, application_id: str, commit: str) -> ReleaseDiff:
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            _manager(actor, project)
            _ready(project, self.clock())
            active = tx.publications.release(app.id, project.active_generation)
        proposed = self._load(app, project, commit)
        self._consent(proposed, require_all=True)
        return self._diff(proposed, active, *self._listing_rows())

    def submit(
        self,
        actor: Actor,
        application_id: str,
        commit: str,
        *,
        expected_manifest_digest: str | None = None,
        expected_active_generation: int | None = None,
        expected_star_digests: tuple[str, ...] | None = None,
    ) -> ProjectRelease:
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            _manager(actor, project)
            _ready(project, self.clock())
        proposed = self._load(app, project, commit)
        consent = self._consent(proposed, require_all=True)
        if (
            expected_manifest_digest is not None
            and proposed.manifest_digest != expected_manifest_digest
        ):
            raise ClaimError("stale_review")
        if expected_star_digests is not None and expected_star_digests != tuple(
            star.content_digest for star in sorted(proposed.stars, key=lambda star: star.name)
        ):
            raise ClaimError("stale_review")
        with self.claims.store.transaction() as tx:
            app, current = self._project(tx, application_id)
            now = self.clock()
            _manager(actor, current)
            _ready(current, now)
            if (
                current.revision != project.revision
                or current.active_generation != project.active_generation
                or (
                    expected_active_generation is not None
                    and current.active_generation != expected_active_generation
                )
            ):
                raise ClaimError("stale_review")
            active = tx.publications.release(app.id, current.active_generation)
            candidate = tx.publications.release(app.id, current.latest_generation)
            diff = self._diff(proposed, active, *self._listing_rows())
            if (
                candidate is not None
                and candidate.state == "pending"
                and candidate.revision == current.revision
                and _material(candidate.preview) == _material(proposed)
                and candidate.diff.standalone_overlaps == diff.standalone_overlaps
            ):
                return candidate
            generation = current.latest_generation + 1
            release = ProjectRelease(
                app.id,
                generation,
                current.active_generation,
                current.revision,
                "pending",
                diff,
                consent.stars,
                now,
            )
            tx.publications.save(replace(current, latest_generation=generation))
            if candidate and candidate.state == "pending":
                tx.publications.save_release(
                    replace(candidate, state="superseded", reason="new_submission", reviewed_at=now)
                )
                _audit(
                    tx.publications,
                    current,
                    now,
                    "supersede",
                    "new_submission",
                    actor=actor,
                    before="pending",
                    after="superseded",
                    generation=candidate.generation,
                )
            tx.publications.save_release(release)
            _audit(
                tx.publications,
                current,
                now,
                "submit",
                "release_submitted",
                actor=actor,
                after="pending",
                generation=generation,
            )
            return release

    @staticmethod
    def _candidate(
        store: PublicationStore, project: Publication, generation: int
    ) -> ProjectRelease:
        if (
            type(generation) is not int
            or not 0 < generation < 2**63
            or generation != project.latest_generation
        ):
            raise ClaimError("stale_review")
        candidate = store.release(project.application_id, generation)
        if candidate is None or candidate.revision != project.revision:
            raise ClaimError("stale_review")
        return candidate

    def withdraw(self, actor: Actor, application_id: str, generation: int) -> ProjectRelease:
        with self.claims.store.transaction() as tx:
            _, project = self._project(tx, application_id)
            _manager(actor, project)
            candidate = self._candidate(tx.publications, project, generation)
            if candidate.state == "withdrawn":
                return candidate
            if candidate.state != "pending":
                raise ClaimError("stale_review")
            return self._decided(
                tx.publications,
                project,
                candidate,
                actor,
                "withdrawn",
                "manager_withdrew",
                self.clock(),
            )

    def decide(
        self,
        actor: Actor,
        application_id: str,
        generation: int,
        decision: str,
        *,
        reason: str,
        continuity: dict[str, str] | None = None,
    ) -> ProjectRelease:
        reason = _reason(reason)
        if decision not in {"approve", "reject", "request_changes"}:
            raise ClaimError("invalid_decision")
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            now = self.clock()
            _release_reviewer(actor, app, project, decision, now)
            if (
                decision == "approve"
                and type(generation) is int
                and 0 < generation == project.active_generation
            ):
                active = tx.publications.release(app.id, generation)
                if active is not None:
                    return active
            _ready(project, now)
            candidate = self._candidate(tx.publications, project, generation)
            if candidate.state != "pending":
                raise ClaimError("stale_review")
            if decision != "approve":
                state = "rejected" if decision == "reject" else "changes_requested"
                return self._decided(
                    tx.publications, project, candidate, actor, state, reason, self.clock()
                )
        preview = self._load(app, project, candidate.preview.commit)
        if _material(preview) != _material(candidate.preview):
            raise ClaimError("stale_review")
        consent = self._consent(preview, require_all=True)
        with self.claims.store.transaction() as tx:
            app, current = self._project(tx, application_id)
            now = self.clock()
            _release_reviewer(actor, app, current, decision, now)
            # An identical approval racing our fetch already published the whole generation.
            if current.active_generation == generation:
                result = tx.publications.release(app.id, generation)
                assert result is not None
                return result
            _ready(current, now)
            candidate = self._candidate(tx.publications, current, generation)
            if (
                candidate.state != "pending"
                or candidate.base_generation != current.active_generation
            ):
                raise ClaimError("stale_review")
            if not consent.is_verified(preview, now=now):
                raise ClaimError("consent_unavailable")
            matched = self._evidence(candidate, current, continuity or {})
            checks = {check.name: check for check in consent.stars}
            result = self._decided(
                tx.publications,
                current,
                replace(
                    candidate, consents=tuple(checks[star.name] for star in candidate.preview.stars)
                ),
                actor,
                "approved",
                reason,
                now,
                affected=matched,
            )
            published = replace(
                current,
                active_generation=generation,
                eligible={item.name: item.expires_at for item in consent.stars},
                repository=preview.identity.repository,
                check_after=now + _RECHECK,
                continuity={**current.continuity, **matched},
            )
            tx.publications.save(_set_activity_generations(current, published, now))
            return result

    def _evidence(
        self, candidate: ProjectRelease, project: Publication, selected: dict[str, str]
    ) -> dict[str, str]:
        current, historic = self._listing_rows()
        updated = compare_releases(
            candidate.preview,
            current_listings=current,
            historical_listings=historic,
        )
        reviewed = {(hit.name, hit.listing_url) for hit in candidate.diff.standalone_overlaps}
        if any(item not in reviewed for item in selected.items()):
            raise ClaimError("invalid_continuity")
        strong_reviewed = {
            (hit.name, hit.listing_url, hit.listing_digest)
            for hit in candidate.diff.standalone_overlaps
            if hit.matching_endpoint and hit.matching_tools
        }
        required: dict[str, set[str]] = {}
        for hit in updated.standalone_overlaps:
            if hit.matching_endpoint and hit.matching_tools:
                if (hit.name, hit.listing_url, hit.listing_digest) not in strong_reviewed:
                    raise ClaimError("stale_review")
                required.setdefault(hit.name, set()).add(hit.listing_url)
        rows = (*current, *historic)
        matched = {}
        for star in candidate.preview.stars:
            prior = project.continuity.get(star.name)
            chosen = selected.get(star.name, prior)
            mandatory = required.get(star.name, set())
            if (mandatory and chosen not in mandatory) or (prior is not None and chosen != prior):
                raise ClaimError("evidence_required")
            if chosen is None:
                continue
            digest = f"sha256:{star.content_digest}"
            names = {
                row.live_name
                for row in rows
                if row.listing_url == chosen
                and row.content_digest.removeprefix("sha256:") == star.content_digest
            }
            ratings = (
                self.satisfaction if self.satisfaction is not None else get_satisfaction_store()
            )
            if not any(
                promotion_ready(ratings.records_for(name), star_name=name, content_digest=digest)
                for name in names
            ):
                raise ClaimError("evidence_required")
            matched[star.name] = chosen
        return matched

    @staticmethod
    def _decided(
        store: PublicationStore,
        project: Publication,
        candidate: ProjectRelease,
        actor: Actor,
        state: str,
        reason: str,
        now: datetime,
        *,
        affected: dict[str, str] | None = None,
    ) -> ProjectRelease:
        result = replace(candidate, state=state, reviewed_at=now, reason=reason)
        store.save_release(result)
        self_approved = state == "approved" and actor.account == project.manager
        _audit(
            store,
            project,
            now,
            "first_party_approved" if self_approved else state,
            reason,
            actor=actor,
            before=candidate.state,
            after=state,
            generation=result.generation,
            affected=affected,
        )
        return result

    @staticmethod
    def _set_state(
        store: PublicationStore,
        project: Publication,
        state: str,
        now: datetime,
        reason: str,
        actor: Actor | None = None,
    ) -> Publication:
        result = replace(
            project, state=state, revision=project.revision + 1, activity_generations={}
        )
        if state == "retired":
            result = replace(
                result, control=None, active_generation=0, eligible={}, check_after=None
            )
        store.save(result)
        _audit(store, result, now, state, reason, actor=actor, before=project.state)
        return result

    @staticmethod
    def _revision(project: Publication, expected: int | None) -> None:
        if expected is not None and expected != project.revision:
            raise ClaimError("stale_review")

    def pause(
        self,
        actor: Actor,
        application_id: str,
        *,
        reason: str,
        expected_revision: int | None = None,
    ) -> PublicationDetail:
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            _reviewer(actor, app, project)
            self._revision(project, expected_revision)
            if project.state != "approved":
                raise ClaimError("invalid_state")
            now = self.clock()
            result = self._set_state(
                tx.publications, project, "paused", now, _reason(reason), actor
            )
            return self._detail(tx.publications, app, result, now)

    def retire(
        self,
        actor: Actor,
        application_id: str,
        *,
        reason: str,
        expected_revision: int | None = None,
    ) -> PublicationDetail:
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            _manager(actor, project)
            self._revision(project, expected_revision)
            now = self.clock()
            _ready(project, now)
            result = self._set_state(
                tx.publications, project, "retired", now, _reason(reason), actor
            )
            return self._detail(tx.publications, app, result, now)

    def begin_control(
        self,
        actor: Actor,
        application_id: str,
        repository: str,
        *,
        incoming_subject: str | None = None,
        reason: str = "",
        expected_revision: int | None = None,
    ) -> ControlDraft:
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            self._control_initiator(actor, app, project, incoming_subject, self.clock())
            self._revision(project, expected_revision)
        identity = self.source.repository_identity(repository)
        if identity.repo_id != app.repo_id:
            raise ClaimError("invalid_repository_identity")
        if incoming_subject is None and identity.owner_id != project.owner_id:
            self._pause_lost(project, "repository_identity_changed")
            raise ClaimError("transfer_required")
        if identity.owner_id != project.owner_id and actor.account == project.manager:
            self._pause_lost(project, "repository_identity_changed")
            raise ClaimError("review_forbidden")
        with self.claims.store.transaction() as tx:
            app, latest = self._project(tx, application_id)
            self._control_initiator(actor, app, latest, incoming_subject, self.clock())
            self._revision(latest, project.revision)
            now = self.clock()
            intent = "transfer" if incoming_subject is not None else "renew"
            account = (latest.manager[0], incoming_subject) if incoming_subject else latest.manager
            if latest.control is not None and latest.control.expires_at > now:
                raise ClaimError("control_pending")
            token = secrets.token_urlsafe(32) if intent == "renew" else ""
            control = ControlRequest(
                str(uuid4()),
                intent,
                account,
                identity.repository,
                identity.owner_id,
                now + PROOF_WINDOW,
                fingerprint=sha256(token.encode()).hexdigest() if token else None,
            )
            tx.publications.save(replace(latest, control=control))
            _audit(
                tx.publications,
                latest,
                now,
                "begin_control",
                _reason(reason) if intent == "transfer" else "renewal_started",
                actor=actor,
                control_id=control.id,
            )
            return ControlDraft(replace(control, fingerprint=None), token)

    @staticmethod
    def _control_initiator(
        actor: Actor,
        app: Application,
        project: Publication,
        incoming_subject: str | None,
        now: datetime,
    ) -> None:
        if project.state == "retired":
            raise ClaimError("invalid_state")
        if incoming_subject is not None and (
            not incoming_subject.isascii()
            or not incoming_subject.isdecimal()
            or len(incoming_subject) > 20
            or incoming_subject.startswith("0")
            or incoming_subject == project.manager[1]
        ):
            raise ClaimError("invalid_actor")
        if actor.account == project.manager:
            if incoming_subject is not None:
                _ready(project, now)
            return
        if incoming_subject is None or (
            project.state != "paused" and now < project.control_expires_at
        ):
            raise ClaimError("application_not_found")
        _reviewer(actor, app, project)

    @staticmethod
    def _control_for(
        project: Publication, control_id: str, now: datetime, *, actor: Actor | None = None
    ) -> ControlRequest:
        control = project.control
        if (
            control is None
            or control.id != control_id
            or project.state == "retired"
            or (actor is not None and actor.account != control.account)
        ):
            raise ClaimError("stale_review")
        if now >= control.expires_at:
            raise ClaimError("proof_expired")
        return control

    def start_control(self, actor: Actor, application_id: str, control_id: str) -> ControlDraft:
        with self.claims.store.transaction() as tx:
            _, project = self._project(tx, application_id)
            now = self.clock()
            control = self._control_for(project, control_id, now, actor=actor)
            if control.verified_at is not None:
                raise ClaimError("invalid_state")
            token = secrets.token_urlsafe(32)
            result = replace(control, fingerprint=sha256(token.encode()).hexdigest())
            tx.publications.save(replace(project, control=result))
            _audit(
                tx.publications,
                project,
                now,
                "start_control",
                "challenge_issued",
                actor=actor,
                control_id=control_id,
            )
            return ControlDraft(replace(result, fingerprint=None), token)

    def submit_control(
        self, actor: Actor, application_id: str, control_id: str, commit: str, challenge: str
    ) -> ControlRequest:
        fingerprint = sha256(challenge.encode()).hexdigest()
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            control = self._control_for(project, control_id, self.clock(), actor=actor)
            if not control.fingerprint or not secrets.compare_digest(
                control.fingerprint, fingerprint
            ):
                raise ClaimError("invalid_proof")
        proof = self.source.verify_proof(
            control.repository,
            repo_id=app.repo_id,
            owner_id=control.owner_id,
            prefix=app.prefix,
            commit=commit,
            challenge=challenge,
        )
        with self.claims.store.transaction() as tx:
            _, latest = self._project(tx, application_id)
            now = self.clock()
            current = self._control_for(latest, control_id, now, actor=actor)
            if current != control or proof.challenge_fingerprint != fingerprint:
                raise ClaimError("stale_review")
            result = replace(
                current,
                repository=proof.repository,
                verified_commit=proof.commit,
                verified_at=now,
                fingerprint=None,
            )
            tx.publications.save(replace(latest, control=result))
            _audit(
                tx.publications,
                latest,
                now,
                "submit_control",
                "control_verified",
                actor=actor,
                control_id=control_id,
                affected={"commit": proof.commit},
            )
            return result

    def decide_control(
        self, actor: Actor, application_id: str, control_id: str, decision: str, *, reason: str
    ) -> PublicationDetail:
        reason = _reason(reason)
        if decision not in {"approve", "reject"}:
            raise ClaimError("invalid_decision")
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            _reviewer(actor, app, project)
            now = self.clock()
            control = self._control_for(project, control_id, now)
            if control.verified_at is None:
                raise ClaimError("invalid_state")
        if decision == "approve":
            identity = self.source.current_repository(control.repository, app.repo_id)
            if identity.owner_id != control.owner_id:
                self._pause_lost(project, "repository_identity_changed")
                raise ClaimError("stale_review")
        with self.claims.store.transaction() as tx:
            app, latest = self._project(tx, application_id)
            _reviewer(actor, app, latest)
            now = self.clock()
            if self._control_for(latest, control_id, now) != control:
                raise ClaimError("stale_review")
            result = replace(latest, control=None)
            if decision == "approve":
                assert control.verified_at is not None
                result = replace(
                    result,
                    manager=control.account,
                    owner_id=identity.owner_id,
                    repository=identity.repository,
                    state="approved",
                    revision=latest.revision + 1,
                    control_expires_at=control.verified_at + CONTROL_WINDOW,
                    check_after=now,
                    eligible=latest.eligible if identity.owner_id == latest.owner_id else {},
                )
            tx.publications.save(_set_activity_generations(latest, result, now))
            _audit(
                tx.publications,
                result,
                now,
                f"{decision}_control",
                reason,
                actor=actor,
                before=latest.state,
                control_id=control_id,
                affected={"manager": control.account[1], "owner_id": str(control.owner_id)},
            )
            return self._detail(tx.publications, app, result, now)

    def public_records(self) -> tuple[ResolveRecord, ...]:
        """Return eligible committed records without acquiring the writer's claim lock."""
        store = self.claims.store
        reader = getattr(store, "eligible_activity_releases", None)
        now = self.clock()
        releases = reader(now) if reader is not None else (
            (repository, preview, names, {})
            for repository, preview, names in store.eligible_releases(now)
        )
        return tuple(
            replace(
                listing_to_record(star.listing),
                name=star.name,
                content_digest=f"sha256:{star.content_digest}",
                index_tier="project",
                claimed_name=None,
                listing_url=repository,
                publication_activity=generations.get(star.name),
            )
            for repository, preview, names, generations in releases
            for star in preview.stars
            if star.name in names
        )

    def published_skills(self) -> dict[str, SkillBundle]:
        """Skill bundles of eligible published Skill Stars, keyed by qualified name."""
        store = self.claims.store
        reader = getattr(store, "eligible_activity_releases", None)
        now = self.clock()
        releases = reader(now) if reader is not None else (
            (repository, preview, names, {})
            for repository, preview, names in store.eligible_releases(now)
        )
        return {
            star.name: star.bundle
            for _repository, preview, names, _generations in releases
            for star in preview.stars
            if star.name in names and star.bundle is not None
        }

    def revalidate_due(self) -> int:
        """Run one daily scheduler pass, sharing deadlines and leases across workers."""
        with self.claims.store.transaction() as tx:
            ids = tx.publications.due(self.clock())
        return sum(self._revalidate(app_id, due_only=True) for app_id in ids)

    def revalidate(self, application_id: str) -> None:
        self._revalidate(application_id, due_only=False)

    def _revalidate(self, application_id: str, *, due_only: bool) -> bool:
        with self.claims.store.transaction() as tx:
            app, project = self._project(tx, application_id)
            now = self.clock()
            if project.state != "approved":
                return False
            if now >= project.control_expires_at:
                self._set_state(tx.publications, project, "paused", now, "proof_expired")
                return True
            if due_only and project.check_after is not None and now < project.check_after:
                return False
            active = tx.publications.release(app.id, project.active_generation)
            if active is None:
                return False
            leased = replace(project, check_after=now + _LEASE)
            tx.publications.save(leased)
        repository = None
        consent = None
        try:
            identity = self.source.current_repository(project.repository, app.repo_id)
            if identity.owner_id != project.owner_id:
                raise SourceError("repository_identity_changed")
            repository = identity.repository
            if active.preview.identity.owner_id == project.owner_id:
                consent = self._consent(active.preview, require_all=False)
        except SourceError as exc:
            if exc.code in _LOST_CONTROL:
                self._pause_lost(project, exc.code)
                return True
        with self.claims.store.transaction() as tx:
            _, current = self._project(tx, application_id)
            now = self.clock()
            if (
                current.revision != leased.revision
                or current.active_generation != leased.active_generation
                or current.check_after != leased.check_after
            ):
                return True
            if now >= current.control_expires_at:
                self._set_state(tx.publications, current, "paused", now, "proof_expired")
                return True
            eligible = current.eligible.copy()
            suppressed = {}
            for check in consent.stars if consent else ():
                expiry = eligible.get(check.name)
                if expiry is None:
                    continue
                if check.status in {"missing", "invalid"} or now >= expiry:
                    eligible[check.name] = None
                    suppressed[check.name] = check.reason or "consent_expired"
                elif check.status == "verified":
                    eligible[check.name] = check.expires_at
            revalidated = replace(
                current,
                eligible=eligible,
                repository=repository or current.repository,
                check_after=now + _RECHECK,
            )
            tx.publications.save(_set_activity_generations(current, revalidated, now))
            _audit(
                tx.publications,
                current,
                now,
                "revalidate",
                "checked" if consent is not None else "source_unconfirmed",
                before=current.state,
                generation=active.generation,
                affected=suppressed,
            )
        return True
