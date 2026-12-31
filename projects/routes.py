"""Authenticated, no-script HTTP workflow for project namespace applications."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from contextvars import ContextVar
from urllib.parse import parse_qs
from uuid import UUID

from chirp import App, Request
from chirp.errors import PayloadTooLarge
from chirp.http.response import Response
from chirp.middleware.csrf import get_csrf_token
from plume.chirp_plugin import PlumeRoutes

from .applications import Actor, Application, ProjectApplications
from .claims import ClaimError, project_prefix
from .github import SourceError
from .publication_routes import PUBLICATION_POSTS, PublicationRoutes
from .reservations import configure_project_writers
from .review import ProjectReview
from .signin import (
    APPLY,
    REVIEW,
    ProjectSignIn,
    _AttemptLimit,
    _bounded_body,
    _csrf_matches,
    _error,
    _redirect,
)
from .skill_serving import configure_skill_source
from .source import ProjectSource, ReleasePreview

_FIELDS = {
    "begin": {"repository", "prefix"},
    "submit": {"application_id", "repository", "commit", "challenge"},
    "amend": {"application_id", "commit"},
    "withdraw": {"application_id"},
    "request_changes": {"application_id", "commit"},
    "reject": {"application_id", "commit"},
    "approve": {"application_id", "commit"},
}
APPLICATION_POSTS = frozenset(f"{APPLY}/{operation}" for operation in _FIELDS) | PUBLICATION_POSTS
_COMMIT = re.compile(r"[0-9a-fA-F]{40}")
_CHALLENGE = re.compile(r"[A-Za-z0-9_-]{43}")
_STATUS = {
    "draft": "Draft",
    "pending": "Pending review",
    "changes_requested": "Changes requested",
    "approved": "Approved",
    "withdrawn": "Withdrawn",
    "rejected": "Rejected",
    "expired": "Expired",
}
_ERRORS = {
    "application_not_found": (404, "Application not found."),
    "review_forbidden": (403, "This application requires an independent authorized reviewer."),
    "invalid_prefix": (400, "Use 2 to 63 letters, digits or hyphens, starting with a letter."),
    "prefix_unavailable": (409, "That project prefix is unavailable."),
    "invalid_repository_url": (400, "Enter a public GitHub repository URL without a suffix."),
    "repository_unavailable": (400, "Check that the GitHub repository is public and accessible."),
    "source_file_missing": (400, "Add the required proof, manifest and declared Star files."),
    "repository_identity_changed": (
        409,
        "Repository identity changed. Check the original repository.",
    ),
    "commit_not_reachable": (400, "Use a commit reachable from the default branch."),
    "github_not_found": (400, "Check the public GitHub repository URL and required files."),
    "invalid_revision": (400, "Enter a full 40-character Git commit ID."),
    "proof_not_at_head": (400, "Use the current default-branch head commit for repository proof."),
    "challenge_mismatch": (400, "Check the exact challenge bytes in .orrery/namespace-proof.txt."),
    "invalid_proof": (400, "Check the issued challenge and the repository before retrying."),
    "proof_expired": (409, "Repository proof expired. Start a new application."),
    "claim_expired": (409, "The prefix reservation expired. Start a new application."),
    "invalid_state": (409, "Reload the application to see its current status and actions."),
    "stale_review": (409, "Reload the application and review the current candidate."),
    "invalid_cursor": (400, "Use the pagination links on the applications page."),
}
application_view: ContextVar[dict | None] = ContextVar("project_application_view", default=None)
application_available: ContextVar[bool] = ContextVar("project_application_available", default=False)


def empty_view() -> dict:
    return {
        "signed_in": False,
        "reviewer": False,
        "first_party_approval": False,
        "csrf": "",
        "apps": [],
        "queue": [],
        "next_mine": "",
        "next_queue": "",
        "application": _summary(None),
        "stars": [],
        "manifest_digest": "",
        "preview_error": "",
        "challenge": "",
        "repository": "",
    }


def _summary(app: Application | None, *, own: bool = False) -> dict:
    return {
        "id": app.id if app else "",
        "prefix": app.prefix if app else "",
        "status": _STATUS[app.state] if app else "",
        "state": app.state if app else "",
        "own": own,
        "repository": (app.repository or "") if app else "",
        "commit": (app.candidate_commit or "") if app else "",
        "claim_expires": app.claim_expires_at.strftime("%Y-%m-%d %H:%M UTC")
        if app and app.claim_expires_at
        else "",
        "proof_expires": app.proof_expires_at.strftime("%Y-%m-%d %H:%M UTC") if app else "",
    }


def _preview(preview: ReleasePreview) -> dict:
    return {
        "manifest_digest": preview.manifest_digest,
        "stars": [
            {
                "name": star.name,
                "endpoint": star.endpoint,
                "digest": star.content_digest,
                "kind": star.kind,
            }
            for star in preview.stars
        ],
    }


def _display_error(exc: ClaimError | SourceError) -> tuple[int, str]:
    if exc.code in _ERRORS:
        return _ERRORS[exc.code]
    if exc.code in {"github_timeout", "github_request_failed"}:
        return 503, "GitHub is temporarily unavailable. Try again shortly."
    return 400, "Check the repository, revision, .orrery/project.json and declared files."


def _id(value: str) -> str:
    try:
        if str(UUID(value)) == value:
            return value
    except ValueError:
        pass
    raise ClaimError("application_not_found")


def _commit(value: str) -> str:
    if not _COMMIT.fullmatch(value):
        raise ClaimError("invalid_revision")
    return value.lower()


def _query(request: Request, key: str) -> str | None:
    values = request.query.get_list(key)
    if len(values) > 1 or (values and len(values[0]) > 36):
        raise ClaimError("invalid_cursor")
    return values[0] if values else None


class ApplicationRoutes:
    def __init__(
        self,
        signin: ProjectSignIn,
        applications: ProjectApplications,
        reviewers: frozenset[str],
        publication: PublicationRoutes,
        first_party_owner_id: str | None = None,
    ) -> None:
        self.signin = signin
        self.applications = applications
        self.reviewers = reviewers
        self.first_party_owner_id = first_party_owner_id
        self.source = ProjectSource()
        self.review = ProjectReview(applications, self.source)
        self.publication = publication
        self.attempts = _AttemptLimit()

    @classmethod
    def from_env(
        cls, env: Mapping[str, str], signin: ProjectSignIn | None
    ) -> ApplicationRoutes | None:
        from catalog.store import configure_project_publication

        from .publication import ProjectPublication

        owner = env.get("ORRERY_PROJECT_FIRST_PARTY_OWNER_ID") or None
        if owner is not None and not re.fullmatch(r"[1-9][0-9]{0,19}", owner):
            raise ValueError("ORRERY_PROJECT_FIRST_PARTY_OWNER_ID requires one numeric GitHub ID")
        enabled = env.get("ORRERY_PROJECT_APPLICATIONS") == "1"
        if enabled and signin is None:
            raise ValueError("Project applications require configured maintainer sign-in")
        claims = configure_project_writers(env, reset_unconfigured=True)
        publication = ProjectPublication(claims) if claims is not None else None
        configure_project_publication(publication)
        configure_skill_source(publication.published_skills if publication is not None else None)
        if not enabled:
            return None
        assert signin is not None and claims is not None and publication is not None
        raw = env.get("ORRERY_PROJECT_REVIEWERS", "").strip()
        reviewers = frozenset(part.strip() for part in raw.split(",")) if raw else frozenset()
        if any(not re.fullmatch(r"[1-9][0-9]*", subject) for subject in reviewers):
            raise ValueError("ORRERY_PROJECT_REVIEWERS requires comma-separated numeric GitHub IDs")
        return cls(
            signin, ProjectApplications(claims), reviewers, PublicationRoutes(publication), owner
        )

    def mount(self, app: App, plume: PlumeRoutes) -> None:
        async def post(request: Request) -> Response:
            return await self.post(request, plume)

        async def publication_post(request: Request) -> Response:
            return await self.publication.post(request, plume, self._actor, self.signin.origin)

        for path in APPLICATION_POSTS:
            handler = publication_post if path in PUBLICATION_POSTS else post
            app.route(path, methods=["POST"], name=path, referenced=True)(handler)

    async def _actor(self, request: Request) -> Actor | None:
        session = await self.signin.authenticate(request)
        if session is None:
            return None
        identity = session.identity
        return Actor(
            identity.issuer,
            identity.subject,
            identity.subject in self.reviewers,
            first_party_owner_id=self.first_party_owner_id,
        )

    async def __call__(self, request: Request, next) -> Response:
        if request.path in {"/projects", "/projects/account"}:
            with application_available.set(self.signin.available(request)):
                return await next(request)
        if request.path == REVIEW and request.method in {"GET", "HEAD"}:
            return await self.publication.get(request, next, await self._actor(request))
        if request.path != APPLY or request.method not in {"GET", "HEAD"}:
            return await next(request)
        actor = await self._actor(request)
        view = empty_view()
        if actor is not None:
            try:
                view.update(
                    await asyncio.to_thread(
                        self._get,
                        actor,
                        _query(request, "application"),
                        _query(request, "mine"),
                        _query(request, "queue"),
                    )
                )
            except (ClaimError, SourceError) as exc:
                return _error(*_display_error(exc))
            view.update(signed_in=True, reviewer=actor.reviewer, csrf=get_csrf_token())
        with application_view.set(view):
            return await next(request)

    def _get(self, actor: Actor, app_id: str | None, mine: str | None, queue: str | None) -> dict:
        self.applications.expire()
        if app_id is not None:
            app_id = _id(app_id)
            try:
                detail = self.review.detail(actor, app_id)
            except SourceError as exc:
                # Keep withdrawal and change requests available during a source outage.
                app = self.applications.get(actor, app_id)
                if app.applicant != actor.account and (
                    app.state not in ("pending", "changes_requested")
                    or app.claim_expires_at is None
                    or self.applications.claims.clock() >= app.claim_expires_at
                ):
                    raise ClaimError("application_not_found") from exc
                return {
                    "application": _summary(app, own=app.applicant == actor.account),
                    "preview_error": _display_error(exc)[1],
                }
            app = detail.application
            data = {"application": _summary(app, own=app.applicant == actor.account)}
            if detail.preview is not None:
                data.update(_preview(detail.preview))
                data["first_party_approval"] = (
                    app.state == "pending" and actor.is_first_party_owner(app)
                )
            return data

        page = self.applications.list_mine(actor, after=mine)
        data = {
            "apps": [_summary(app, own=True) for app in page.applications],
            "next_mine": page.next_cursor or "",
        }
        if actor.reviewer:
            pending = self.applications.list_pending_review(actor, after=queue)
            data.update(
                queue=[_summary(app) for app in pending.applications],
                next_queue=pending.next_cursor or "",
            )
        return data

    async def post(self, request: Request, plume: PlumeRoutes) -> Response:
        if request.headers.get("origin") != self.signin.origin:
            return _error(403, "Invalid request origin")
        if not self.attempts.allow(request):
            return _error(429, "Too many attempts. Try again shortly.").with_header(
                "Retry-After", "60"
            )
        actor = await self._actor(request)
        if actor is None:
            return _error(401, "Sign in to your maintainer account before continuing.")
        operation = request.path.rsplit("/", 1)[-1]
        try:
            raw = await _bounded_body(request, "application/x-www-form-urlencoded", 4096)
            fields = parse_qs(
                raw.decode("ascii"), strict_parsing=True, errors="strict", max_num_fields=5
            )
        except PayloadTooLarge:
            return _error(413, "Request is too large")
        except ValueError:
            return _error(400, "Invalid application form")
        if not _csrf_matches(fields.pop("_csrf_token", [])):
            return _error(403, "Invalid request token")
        if fields.keys() != _FIELDS[operation] or any(len(v) != 1 for v in fields.values()):
            return _error(400, "Complete each field in the application form.")
        values = {key: entries[0] for key, entries in fields.items()}
        try:
            if operation == "begin":
                return await self._begin(request, plume, actor, values)
            app_id = await asyncio.to_thread(self._change, actor, operation, values)
        except (ClaimError, SourceError) as exc:
            return _error(*_display_error(exc))
        if operation in {"approve", "reject", "request_changes"}:
            return _redirect(APPLY)
        return _redirect(f"{APPLY}?application={app_id}")

    async def _begin(
        self, request: Request, plume: PlumeRoutes, actor: Actor, values: dict
    ) -> Response:
        prefix = project_prefix(values["prefix"])
        identity = await asyncio.to_thread(
            self.source.repository_identity, values["repository"].strip()
        )
        draft = await asyncio.to_thread(
            self.applications.begin,
            actor,
            repo_id=identity.repo_id,
            owner_id=identity.owner_id,
            prefix=prefix,
        )
        view = empty_view()
        view.update(
            signed_in=True,
            csrf=get_csrf_token(),
            application=_summary(draft.application, own=True),
            challenge=draft.challenge,
            repository=identity.repository,
        )
        with application_view.set(view):
            return Response(await plume.tree.arender(APPLY, request=request))

    def _change(self, actor: Actor, operation: str, values: dict) -> str:
        app_id = _id(values["application_id"])
        apps = self.applications
        app = apps.get(actor, app_id)
        if operation in {"approve", "reject", "request_changes"}:
            own_approval = operation == "approve" and actor.is_first_party_owner(app)
            if not own_approval and (not actor.reviewer or app.applicant == actor.account):
                raise ClaimError("review_forbidden")
        elif app.applicant != actor.account:
            raise ClaimError("application_not_found")

        if operation == "submit":
            self._submit(actor, app, values)
        elif operation == "amend":
            if app.state != "changes_requested":
                raise ClaimError("invalid_state")
            if app.claim_expires_at is None or apps.claims.clock() >= app.claim_expires_at:
                raise ClaimError("claim_expired")
            commit = _commit(values["commit"])
            assert app.repository is not None
            self._check_metadata(app, app.repository, commit)
            apps.amend(actor, app_id, commit=commit)
        elif operation == "withdraw":
            apps.withdraw(actor, app_id)
        elif operation == "request_changes":
            apps.request_changes(actor, app_id, reviewed_commit=_commit(values["commit"]))
        elif operation == "reject":
            apps.reject(actor, app_id, reviewed_commit=_commit(values["commit"]))
        else:
            commit = _commit(values["commit"])
            if app.candidate_commit != commit:
                raise ClaimError("stale_review")
            if app.state != "pending":
                raise ClaimError("invalid_state")
            if app.claim_expires_at is None or apps.claims.clock() >= app.claim_expires_at:
                raise ClaimError("claim_expired")
            detail = self.review.detail(actor, app_id)
            if detail.preview is None or detail.preview.commit != commit:
                raise ClaimError("stale_review")
            apps.approve(actor, app_id, reviewed_commit=commit)
        return app_id

    def _check_metadata(self, app: Application, repository: str, commit: str) -> None:
        self.source.preview_release(
            repository, repo_id=app.repo_id, owner_id=app.owner_id, prefix=app.prefix, commit=commit
        )

    def _submit(self, actor: Actor, app: Application, values: dict) -> None:
        if app.state != "draft":
            raise ClaimError("invalid_state")
        if self.applications.claims.clock() >= app.proof_expires_at:
            raise ClaimError("proof_expired")
        commit = _commit(values["commit"])
        challenge = values["challenge"]
        if not _CHALLENGE.fullmatch(challenge):
            raise ClaimError("invalid_proof")
        repository = values["repository"].strip()
        self._check_metadata(app, repository, commit)
        proof = self.source.verify_proof(
            repository,
            repo_id=app.repo_id,
            owner_id=app.owner_id,
            prefix=app.prefix,
            commit=commit,
            challenge=challenge,
        )
        self.applications.submit(actor, app.id, proof)
