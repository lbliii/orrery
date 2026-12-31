"""Access-controlled details and pinned Star previews for namespace applications."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .applications import Actor, Application, ProjectApplications
from .claims import ClaimError
from .source import ProjectSource, ReleasePreview


@dataclass(frozen=True, slots=True)
class ApplicationDetail:
    application: Application
    preview: ReleasePreview | None


def _reviewable(app: Application, now: datetime) -> bool:
    return (
        app.state in ("pending", "changes_requested")
        and app.verified_at is not None
        and app.claim_expires_at is not None
        and app.claim_expires_at > now
    )


class ProjectReview:
    """Load a live submission's preview on demand using the repository adapter."""

    def __init__(self, applications: ProjectApplications, source: ProjectSource) -> None:
        self._claims = applications.claims
        self._source = source

    def detail(self, actor: Actor, application_id: str) -> ApplicationDetail:
        with self._claims.store.transaction() as tx:
            app, _ = tx.get(application_id)
            reviewable = _reviewable(app, self._claims.clock())
            if actor.account != app.applicant and not (actor.reviewer and reviewable):
                raise ClaimError("application_not_found")
            if not reviewable:
                return ApplicationDetail(app, None)
            revision = tx.revision(app.id)

        if app.repository is None or app.candidate_commit is None:
            raise ClaimError("invalid_preview_target")
        preview = self._source.preview_release(
            app.repository,
            repo_id=app.repo_id,
            owner_id=app.owner_id,
            prefix=app.prefix,
            commit=app.candidate_commit,
        )
        if (
            preview.identity.repo_id != app.repo_id
            or preview.identity.owner_id != app.owner_id
            or preview.identity.repository.lower() != app.repository.lower()
            or preview.prefix != app.prefix
            or preview.commit != app.candidate_commit
        ):
            raise ClaimError("invalid_preview_target")

        with self._claims.store.transaction() as tx:
            current, _ = tx.get(app.id)
            if (
                current != app
                or tx.revision(app.id) != revision
                or not _reviewable(current, self._claims.clock())
            ):
                raise ClaimError("stale_review")
        return ApplicationDetail(app, preview)
