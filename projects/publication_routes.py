"""Private, no-script project release and control review."""

from __future__ import annotations

import asyncio
import re
from contextvars import ContextVar
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

from chirp import Request
from chirp.errors import PayloadTooLarge
from chirp.http.response import Response
from chirp.middleware.csrf import get_csrf_token

from .claims import ClaimError
from .github import SourceError
from .publication import is_first_party_manager
from .signin import REVIEW, _AttemptLimit, _bounded_body, _csrf_matches, _error, _redirect

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from plume.chirp_plugin import PlumeRoutes

    from .applications import Actor
    from .publication import ProjectPublication
    from .release_diff import ReleaseDiff

_FIELDS = {
    "preview": {"application_id", "commit"},
    "submit": {"application_id", "commit", "manifest_digest", "active_generation", "star_digests"},
    "approve": {"application_id", "generation", "reason", "confirm"},
    "reject": {"application_id", "generation", "reason", "confirm"},
    "request_changes": {"application_id", "generation", "reason", "confirm"},
    "withdraw": {"application_id", "generation", "confirm"},
    "pause": {"application_id", "revision", "reason", "confirm"},
    "retire": {"application_id", "revision", "reason", "confirm"},
    "begin_control": {
        "application_id",
        "repository",
        "incoming_subject",
        "reason",
        "confirm",
        "revision",
    },
    "start_control": {"application_id", "control_id"},
    "submit_control": {"application_id", "control_id", "commit", "challenge"},
    "approve_control": {"application_id", "control_id", "reason", "confirm"},
    "reject_control": {"application_id", "control_id", "reason", "confirm"},
}
PUBLICATION_POSTS = frozenset(f"{REVIEW}/{operation}" for operation in _FIELDS)
_CONTINUITY = "continuity."
_STATUS = {
    "approved": "Approved namespace",
    "paused": "Paused",
    "retired": "Retired",
    "pending": "Pending review",
    "active": "Published",
    "rejected": "Rejected",
    "changes_requested": "Changes requested",
    "withdrawn": "Withdrawn",
    "superseded": "Superseded",
}
_ERRORS = {
    "invalid_form": (400, "Complete each field in the review form."),
    "confirmation_required": (400, "Confirm the action before continuing."),
    "reason_required": (400, "Enter a reason of up to 500 characters."),
    "consent_unavailable": (409, "Current publisher consent is required for every Star."),
    "evidence_required": (409, "The matched listing needs qualifying ratings for this digest."),
    "invalid_continuity": (400, "Choose a standalone match from the reviewed release."),
    "control_pending": (409, "A repository control request is already in progress."),
    "proof_expired": (409, "Repository control or its challenge expired. Start a renewal."),
    "transfer_required": (
        409,
        "Repository ownership changed. An independent reviewer must start a transfer.",
    ),
    "stale_release": (409, "Reload this page and review the current release before deciding."),
    "stale_review": (409, "Reload this page and review the current material before deciding."),
    "stale_preview": (409, "The release changed. Preview this revision again before submitting."),
}
publication_view: ContextVar[dict | None] = ContextVar("project_publication_view", default=None)


def empty_view() -> dict:
    return {
        "signed_in": False,
        "csrf": "",
        "manager": False,
        "reviewer": False,
        "state": "",
        "revision": "",
        "status": "",
        "id": "",
        "prefix": "",
        "repository": "",
        "candidate_repository": "",
        "repo_id": "",
        "owner_id": "",
        "control_expires": "",
        "active_commit": "",
        "active_generation": "0",
        "candidate_generation": "",
        "candidate_status": "",
        "candidate_reason": "",
        "can_decide": False,
        "first_party_approval": False,
        "can_withdraw": False,
        "preview": False,
        "commit": "",
        "manifest_digest": "",
        "star_digests": "",
        "stars": [],
        "removed": [],
        "overlaps": [],
        "queue": [],
        "next_page": "",
        "managed": [],
        "next_mine": "",
        "control_id": "",
        "control_intent": "",
        "control_repository": "",
        "control_owner": "",
        "control_subject": "",
        "control_commit": "",
        "control_expires_at": "",
        "control_target": False,
        "control_challenge": "",
    }


def _time(value) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC") if value else ""


def _target(application_id: str) -> str:
    return f"{REVIEW}?application={application_id}"


def _generation(value: str) -> int:
    if not re.fullmatch(r"0|[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
        raise ClaimError("invalid_form")
    return int(value)


def _diff_view(diff: ReleaseDiff) -> dict:
    old_endpoints = {entry.name: entry.current_endpoint for entry in diff.endpoint_changes}
    status = {
        **dict.fromkeys(diff.added, "Added"),
        **dict.fromkeys(diff.changed, "Changed"),
        **dict.fromkeys(diff.unchanged, "Unchanged"),
    }
    matches = {}
    for match in diff.standalone_overlaps:
        matches.setdefault(match.name, []).append(
            {
                "url": match.listing_url,
                "snapshot": match.snapshot.capitalize(),
                "digest": match.listing_digest,
                "matches": ", ".join(
                    (
                        *match.matching_names,
                        *match.matching_tools,
                        *(("Endpoint",) if match.matching_endpoint else ()),
                    )
                ),
            }
        )
    identity = diff.proposed.identity
    return {
        "candidate_repository": identity.repository,
        "repo_id": str(identity.repo_id),
        "owner_id": str(identity.owner_id),
        "commit": diff.proposed.commit,
        "manifest_digest": diff.proposed.manifest_digest,
        "star_digests": ",".join(star.content_digest for star in diff.proposed.stars),
        "stars": [
            {
                "name": star.name,
                "path": star.path,
                "summary": star.description,
                "endpoint": star.endpoint,
                "old_endpoint": old_endpoints.get(star.name, ""),
                "digest": star.content_digest,
                "delta": status[star.name],
                "consent_url": star.consent_url,
                "consent_checked": "",
                "tools": ", ".join(star.listing.tools),
                "price": star.listing.price_per_call or "Free",
                "key_id": star.listing.key_id or "",
                "algorithm": star.listing.alg,
                "transport": star.listing.transport,
                "use_when": list(star.listing.use_when),
                "inputs": star.listing.inputs_summary or "",
                "contact": star.listing.contact or "",
                "kind": star.kind,
                "skill_text": star.bundle.skill_md.text if star.bundle else "",
                "bundle_digest": star.bundle.bundle_digest if star.bundle else "",
                "skill_files": [
                    {"path": item.relative_path, "digest": item.digest, "size": str(item.size)}
                    for item in (star.bundle.files if star.bundle else ())
                ],
            }
            for star in diff.proposed.stars
        ],
        "removed": list(diff.removed),
        "overlaps": [
            {
                "name": name,
                "matches": entries,
                "urls": sorted({entry["url"] for entry in entries}),
            }
            for name, entries in sorted(matches.items())
        ],
    }


class PublicationRoutes:
    def __init__(self, publication: ProjectPublication) -> None:
        self.publication = publication
        self.attempts = _AttemptLimit()

    async def get(self, request: Request, next, actor: Actor | None) -> Response:
        from .routes import _display_error, _id, _query

        view = empty_view()
        if actor is not None:
            try:
                application = _query(request, "application")
                after = _query(request, "after")
                mine = _query(request, "mine")
                view = await asyncio.to_thread(
                    self._view,
                    actor,
                    _id(application) if application is not None else "",
                    after,
                    mine,
                )
                view["csrf"] = get_csrf_token()
            except (ClaimError, SourceError) as exc:
                return _error(*_ERRORS.get(exc.code, _display_error(exc)))
        with publication_view.set(view):
            return await next(request)

    def _view(
        self, actor: Actor, application_id: str, after: str | None = None, mine: str | None = None
    ) -> dict:
        view = empty_view()
        view.update(signed_in=True, reviewer=actor.reviewer)
        if not application_id:
            page = self.publication.managed(actor, after=mine)
            view["managed"] = [{"id": app.id, "prefix": app.prefix} for app in page.applications]
            view["next_mine"] = page.next_cursor or ""
            if actor.reviewer:
                page = self.publication.queue(actor, after=after)
                view["queue"] = [{"id": app.id, "prefix": app.prefix} for app in page.applications]
                view["next_page"] = page.next_cursor or ""
            return view

        detail = self.publication.current(actor, application_id)
        app, active, candidate = detail.application, detail.active, detail.candidate
        manager = actor.account == detail.manager
        control = detail.control
        participant = control is not None and actor.account == control.account
        reviewer = actor.reviewer and not (manager or participant or actor.account == app.applicant)
        view.update(
            id=app.id,
            prefix=app.prefix,
            repository=detail.repository,
            repo_id=str(app.repo_id),
            owner_id=str(detail.owner_id),
            manager=manager,
            reviewer=reviewer,
            state=detail.state,
            revision=str(detail.revision),
            status=_STATUS[detail.state],
            control_expires=_time(detail.control_expires_at),
            active_commit=active.preview.commit if active else "",
            active_generation=str(active.generation) if active else "0",
        )
        if candidate is not None and (manager or reviewer):
            view.update(_diff_view(candidate.diff))
            pending = detail.state == "approved" and candidate.state == "pending"
            owner_approval = pending and is_first_party_manager(
                actor, app, detail, now=self.publication.clock()
            )
            checked = {consent.name: _time(consent.checked_at) for consent in candidate.consents}
            for star in view["stars"]:
                star["consent_checked"] = checked.get(star["name"], "")
            view.update(
                candidate_status=_STATUS[candidate.state],
                candidate_reason=candidate.reason or "",
                candidate_generation=str(candidate.generation),
                can_decide=(reviewer and pending) or owner_approval,
                first_party_approval=owner_approval,
                can_withdraw=manager and pending,
            )
        if control is not None:
            view.update(
                control_id=control.id,
                control_intent=control.intent,
                control_repository=control.repository,
                control_owner=str(control.owner_id),
                control_subject=control.account[1],
                control_commit=control.verified_commit or "",
                control_expires_at=_time(control.expires_at),
                control_target=participant,
            )
        return view

    async def post(
        self,
        request: Request,
        plume: PlumeRoutes,
        authenticate: Callable[[Request], Awaitable[Actor | None]],
        origin: str,
    ) -> Response:
        from .routes import _display_error

        if request.headers.get("origin") != origin:
            return _error(403, "Invalid request origin")
        if not self.attempts.allow(request):
            return _error(429, "Too many attempts. Try again shortly.").with_header(
                "Retry-After", "60"
            )
        actor = await authenticate(request)
        if actor is None:
            return _error(401, "Sign in to your maintainer account before continuing.")
        operation = request.path.rsplit("/", 1)[-1]
        try:
            raw = await _bounded_body(request, "application/x-www-form-urlencoded", 16 * 1024)
            if re.search(rb"%(?![0-9A-Fa-f]{2})", raw):
                raise ValueError("Invalid percent encoding")
            fields = parse_qs(
                raw.decode("ascii"),
                strict_parsing=True,
                errors="strict",
                max_num_fields=40,
                keep_blank_values=True,
            )
        except PayloadTooLarge:
            return _error(413, "Request is too large")
        except ValueError:
            return _error(400, "Invalid review form")
        if not _csrf_matches(fields.pop("_csrf_token", [])):
            return _error(403, "Invalid request token")
        required = _FIELDS[operation]
        extensions = fields.keys() - required
        if (
            required - fields.keys()
            or any(len(entries) != 1 for entries in fields.values())
            or any(
                operation not in {"approve", "reject", "request_changes"}
                or not key.startswith(_CONTINUITY)
                for key in extensions
            )
        ):
            return _error(400, "Complete each field in the review form.")
        values = {key: entries[0] for key, entries in fields.items()}
        try:
            result = await asyncio.to_thread(self._change, actor, operation, values)
        except (ClaimError, SourceError) as exc:
            return _error(*_ERRORS.get(exc.code, _display_error(exc)))
        if isinstance(result, dict):
            result["csrf"] = get_csrf_token()
            with publication_view.set(result):
                return Response(await plume.tree.arender(REVIEW, request=request))
        return _redirect(result)

    def _change(self, actor: Actor, operation: str, values: dict[str, str]) -> dict | str:
        from .routes import _CHALLENGE, _commit, _id

        app_id = _id(values["application_id"])
        publication = self.publication
        reason = values.get("reason", "").strip()
        if "confirm" in _FIELDS[operation] and values["confirm"] != "yes":
            raise ClaimError("confirmation_required")
        if len(reason) > 500 or any(ord(char) < 32 for char in reason):
            raise ClaimError("reason_required")
        if operation == "preview":
            view = self._view(actor, app_id)
            diff = publication.preview(actor, app_id, _commit(values["commit"]))
            view.update(_diff_view(diff))
            view.update(
                preview=True,
                can_decide=False,
                first_party_approval=False,
                candidate_generation="",
                candidate_status="",
                can_withdraw=False,
                candidate_reason="",
            )
            return view
        if operation == "submit":
            digest = values["manifest_digest"]
            star_digests = (
                tuple(values["star_digests"].split(",")) if values["star_digests"] else ()
            )
            if len(star_digests) > 32 or any(
                not re.fullmatch("[a-f0-9]{64}", value) for value in (digest, *star_digests)
            ):
                raise ClaimError("invalid_form")
            publication.submit(
                actor,
                app_id,
                _commit(values["commit"]),
                expected_manifest_digest=digest,
                expected_active_generation=_generation(values["active_generation"]),
                expected_star_digests=star_digests,
            )
        elif operation in {"approve", "reject", "request_changes"}:
            if not reason:
                raise ClaimError("reason_required")
            continuity = {
                key.removeprefix(_CONTINUITY): value
                for key, value in values.items()
                if operation == "approve" and key.startswith(_CONTINUITY) and value != "none"
            }
            publication.decide(
                actor,
                app_id,
                _generation(values["generation"]),
                operation,
                reason=reason,
                continuity=continuity,
            )
        elif operation == "withdraw":
            publication.withdraw(actor, app_id, _generation(values["generation"]))
        elif operation in {"pause", "retire"}:
            if not reason:
                raise ClaimError("reason_required")
            action = publication.pause if operation == "pause" else publication.retire
            action(actor, app_id, reason=reason, expected_revision=_generation(values["revision"]))
        elif operation in {"begin_control", "start_control"}:
            if operation == "start_control":
                draft = publication.start_control(actor, app_id, _id(values["control_id"]))
                view = self._view(actor, app_id)
                if view["control_id"] == draft.request.id:
                    view["control_challenge"] = draft.challenge
                return view
            subject = values["incoming_subject"].strip()
            if subject and not re.fullmatch(r"[1-9][0-9]{0,19}", subject):
                raise ClaimError("invalid_form")
            draft = publication.begin_control(
                actor,
                app_id,
                values["repository"].strip(),
                incoming_subject=subject or None,
                reason=reason,
                expected_revision=_generation(values["revision"]),
            )
            view = self._view(actor, app_id)
            if view["control_id"] == draft.request.id:
                view["control_challenge"] = draft.challenge
            return view
        elif operation == "submit_control":
            challenge = values["challenge"]
            if not _CHALLENGE.fullmatch(challenge):
                raise ClaimError("invalid_proof")
            publication.submit_control(
                actor, app_id, _id(values["control_id"]), _commit(values["commit"]), challenge
            )
        else:
            if not reason:
                raise ClaimError("reason_required")
            publication.decide_control(
                actor,
                app_id,
                _id(values["control_id"]),
                operation.removesuffix("_control"),
                reason=reason,
            )
            return REVIEW
        return _target(app_id)
