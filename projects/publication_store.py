"""Persistence for reviewed release generations, using the prefix claim transaction."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

from psycopg.types.json import Jsonb

from listings.schema import ListingDocument
from listings.skills import SkillBundle, SkillDeclaration

from .consent import StarConsent
from .release_diff import EndpointChange, ReleaseDiff, StandaloneOverlap
from .source import ReleasePreview, RepositoryIdentity, StarPreview

if TYPE_CHECKING:
    from psycopg import Cursor

type EligibleRelease = tuple[
    str, ReleasePreview, frozenset[str], dict[str, tuple[str, datetime]]
]


SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS project_publications (
        application_id TEXT PRIMARY KEY REFERENCES project_applications (id),
        state TEXT NOT NULL CHECK (state IN ('approved', 'paused', 'retired')),
        revision BIGINT NOT NULL,
        manager TEXT[] NOT NULL,
        owner_id BIGINT NOT NULL,
        repository TEXT NOT NULL,
        control_expires_at TIMESTAMPTZ NOT NULL,
        active_generation BIGINT NOT NULL,
        latest_generation BIGINT NOT NULL,
        eligible JSONB NOT NULL,
        continuity JSONB NOT NULL,
        control JSONB,
        check_after TIMESTAMPTZ
    )
    """,
    """
    ALTER TABLE project_publications
    ADD COLUMN IF NOT EXISTS activity_generations JSONB NOT NULL DEFAULT '{}'
    """,
    """
    CREATE TABLE IF NOT EXISTS project_releases (
        application_id TEXT NOT NULL REFERENCES project_publications (application_id),
        generation BIGINT NOT NULL,
        base_generation BIGINT NOT NULL,
        revision BIGINT NOT NULL,
        state TEXT NOT NULL CHECK (state IN (
            'pending', 'approved', 'withdrawn', 'rejected', 'changes_requested', 'superseded'
        )),
        submitted_at TIMESTAMPTZ NOT NULL,
        reviewed_at TIMESTAMPTZ,
        reason TEXT NOT NULL,
        material JSONB NOT NULL,
        PRIMARY KEY (application_id, generation)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_publication_audit (
        sequence BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        application_id TEXT NOT NULL REFERENCES project_publications (application_id),
        actor TEXT[],
        at TIMESTAMPTZ NOT NULL,
        action TEXT NOT NULL,
        reason TEXT NOT NULL,
        before TEXT,
        after TEXT NOT NULL,
        generation BIGINT,
        control_id TEXT,
        affected JSONB NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS project_publication_audit_app_idx
    ON project_publication_audit (application_id, sequence)
    """,
)


def _date(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _json(value):
    from json import dumps

    return Jsonb(value, dumps=lambda data: dumps(data, default=datetime.isoformat))


@dataclass(frozen=True, slots=True)
class ControlRequest:
    id: str
    intent: str
    account: tuple[str, str]
    repository: str
    owner_id: int
    expires_at: datetime
    verified_commit: str | None = None
    verified_at: datetime | None = None
    fingerprint: str | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class Publication:
    application_id: str
    manager: tuple[str, str]
    owner_id: int
    repository: str
    control_expires_at: datetime
    state: str = "approved"
    revision: int = 0
    active_generation: int = 0
    latest_generation: int = 0
    eligible: dict[str, datetime | None] = field(default_factory=dict)
    continuity: dict[str, str] = field(default_factory=dict)
    control: ControlRequest | None = None
    check_after: datetime | None = None
    activity_generations: dict[str, tuple[str, datetime]] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ProjectRelease:
    application_id: str
    generation: int
    base_generation: int
    revision: int
    state: str
    diff: ReleaseDiff
    consents: tuple[StarConsent, ...]
    submitted_at: datetime
    reviewed_at: datetime | None = None
    reason: str = ""

    @property
    def preview(self) -> ReleasePreview:
        return self.diff.proposed


@dataclass(frozen=True, slots=True)
class PublicationAudit:
    actor: tuple[str, str] | None
    at: datetime
    action: str
    reason: str
    before: str | None
    after: str
    generation: int | None = None
    control_id: str | None = None
    affected: dict[str, str] = field(default_factory=dict)


def _publication(row: dict) -> Publication:
    control = row["control"]
    if control:
        control["account"] = tuple(control["account"])
        control["expires_at"] = _date(control["expires_at"])
        control["verified_at"] = _date(control["verified_at"])
        control = ControlRequest(**control)
    return Publication(
        **{
            **row,
            "control": control,
            "manager": tuple(row["manager"]),
            "eligible": {name: _date(value) for name, value in row["eligible"].items()},
            "activity_generations": {
                name: (generation, datetime.fromisoformat(started))
                for name, (generation, started) in row.get("activity_generations", {}).items()
            },
        },
    )


def _preview(data: dict) -> ReleasePreview:
    stars = []
    for item in data["stars"]:
        listing = item["listing"]
        for key in ("use_when", "tools"):
            listing[key] = tuple(listing[key])
        if listing.get("skill") is not None:
            skill = listing["skill"]
            listing["skill"] = SkillDeclaration(skill["path"], tuple(skill["files"]))
        bundle = item.get("bundle")
        stars.append(
            StarPreview(
                item["path"],
                ListingDocument(**listing),
                item["consent_url"],
                SkillBundle.from_dict(bundle) if bundle is not None else None,
            )
        )
    return ReleasePreview(
        **{**data, "identity": RepositoryIdentity(**data["identity"]), "stars": tuple(stars)}
    )


def _release(row: dict) -> ProjectRelease:
    material = row.pop("material")
    diff = material["diff"]
    return ProjectRelease(
        **row,
        diff=ReleaseDiff(
            current=_preview(diff["current"]) if diff["current"] else None,
            proposed=_preview(diff["proposed"]),
            added=tuple(diff["added"]),
            changed=tuple(diff["changed"]),
            removed=tuple(diff["removed"]),
            unchanged=tuple(diff["unchanged"]),
            endpoint_changes=tuple(EndpointChange(**item) for item in diff["endpoint_changes"]),
            standalone_overlaps=tuple(
                StandaloneOverlap(
                    **{
                        **item,
                        "matching_names": tuple(item["matching_names"]),
                        "matching_tools": tuple(item["matching_tools"]),
                    }
                )
                for item in diff["standalone_overlaps"]
            ),
        ),
        consents=tuple(
            StarConsent(**{**item, "checked_at": _date(item["checked_at"])})
            for item in material["consents"]
        ),
    )


class PublicationStore:
    def __init__(self, cursor: Cursor) -> None:
        self._cursor = cursor

    def get(self, application_id: str) -> Publication | None:
        self._cursor.execute(
            "SELECT * FROM project_publications WHERE application_id = %s", (application_id,)
        )
        row = self._cursor.fetchone()
        return _publication(row) if row is not None else None

    def save(self, project: Publication) -> None:
        self._cursor.execute(
            """
            INSERT INTO project_publications (
                application_id, state, revision, manager, owner_id, repository,
                control_expires_at, active_generation, latest_generation, eligible,
                continuity, control, check_after, activity_generations
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (application_id) DO UPDATE SET
                state = EXCLUDED.state, revision = EXCLUDED.revision,
                manager = EXCLUDED.manager, owner_id = EXCLUDED.owner_id,
                repository = EXCLUDED.repository, control_expires_at = EXCLUDED.control_expires_at,
                active_generation = EXCLUDED.active_generation,
                latest_generation = EXCLUDED.latest_generation, eligible = EXCLUDED.eligible,
                continuity = EXCLUDED.continuity, control = EXCLUDED.control,
                check_after = EXCLUDED.check_after,
                activity_generations = EXCLUDED.activity_generations
            """,
            (
                project.application_id,
                project.state,
                project.revision,
                list(project.manager),
                project.owner_id,
                project.repository,
                project.control_expires_at,
                project.active_generation,
                project.latest_generation,
                _json(project.eligible),
                _json(project.continuity),
                _json(asdict(project.control)) if project.control else None,
                project.check_after,
                _json(project.activity_generations),
            ),
        )

    def release(self, application_id: str, generation: int) -> ProjectRelease | None:
        if generation == 0:
            return None
        self._cursor.execute(
            "SELECT * FROM project_releases WHERE application_id = %s AND generation = %s",
            (application_id, generation),
        )
        row = self._cursor.fetchone()
        return _release(row) if row else None

    def save_release(self, release: ProjectRelease) -> None:
        self._cursor.execute(
            """
            INSERT INTO project_releases VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (application_id, generation) DO UPDATE SET
                state = EXCLUDED.state, reviewed_at = EXCLUDED.reviewed_at,
                reason = EXCLUDED.reason,
                material = jsonb_set(project_releases.material, '{consents}',
                                     EXCLUDED.material->'consents')
            """,
            (
                release.application_id,
                release.generation,
                release.base_generation,
                release.revision,
                release.state,
                release.submitted_at,
                release.reviewed_at,
                release.reason,
                _json(
                    {
                        "diff": asdict(release.diff),
                        "consents": [asdict(item) for item in release.consents],
                    }
                ),
            ),
        )

    def managed(self, account: tuple[str, str], after: str, limit: int) -> tuple[str, ...]:
        self._cursor.execute(
            """
            SELECT a.id FROM project_applications a
            LEFT JOIN project_publications p ON p.application_id = a.id
            WHERE a.state = 'approved' AND COALESCE(p.manager, a.applicant) = %s
                AND a.id COLLATE "C" > %s
            ORDER BY a.id COLLATE "C" LIMIT %s
            """,
            (list(account), after, limit),
        )
        return tuple(row["id"] for row in self._cursor.fetchall())

    def queue(
        self, account: tuple[str, str], after: str, limit: int, now: datetime
    ) -> tuple[str, ...]:
        self._cursor.execute(
            """
            SELECT p.application_id FROM project_publications p
            JOIN project_applications a ON a.id = p.application_id
            LEFT JOIN project_releases r ON r.application_id = p.application_id
                AND r.generation = p.latest_generation
            WHERE a.state = 'approved' AND p.state <> 'retired' AND p.manager <> %s
                AND a.applicant <> %s AND p.application_id COLLATE "C" > %s
                AND (p.control IS NULL OR p.control->'account' <> to_jsonb(%s::text[]))
                AND ((p.state = 'approved' AND p.control_expires_at > %s
                      AND r.state = 'pending' AND r.revision = p.revision)
                     OR (p.control->>'verified_commit' IS NOT NULL
                         AND (p.control->>'expires_at')::timestamptz > %s))
            ORDER BY p.application_id COLLATE "C" LIMIT %s
            """,
            (list(account), list(account), after, list(account), now, now, limit),
        )
        return tuple(row["application_id"] for row in self._cursor.fetchall())

    def due(self, now: datetime) -> tuple[str, ...]:
        self._cursor.execute(
            """
            SELECT a.id AS application_id FROM project_applications a
            LEFT JOIN project_publications p ON p.application_id = a.id
            WHERE a.state = 'approved' AND COALESCE(p.state, 'approved') = 'approved'
                AND (COALESCE(p.control_expires_at, a.control_expires_at) <= %s
                     OR p.check_after <= %s
                     OR (p.check_after IS NULL AND p.active_generation > 0))
            ORDER BY a.id
            """,
            (now, now),
        )
        return tuple(row["application_id"] for row in self._cursor.fetchall())

    def eligible(self, now: datetime) -> tuple[EligibleRelease, ...]:
        self._cursor.execute(
            """
            SELECT p.repository, p.eligible,
                to_jsonb(p)->'activity_generations' AS activity_generations,
                r.material->'diff'->'proposed' AS preview
            FROM project_releases r
            JOIN project_publications p ON p.application_id = r.application_id
                AND p.active_generation = r.generation
            JOIN project_applications a ON a.id = p.application_id
            WHERE a.state = 'approved' AND p.state = 'approved'
              AND r.state = 'approved' AND p.control_expires_at > %s
              AND p.owner_id = (r.material->'diff'->'proposed'->'identity'->>'owner_id')::bigint
            ORDER BY p.application_id
            """,
            (now,),
        )
        results = []
        for row in self._cursor.fetchall():
            repository = row.pop("repository")
            names = frozenset(
                name
                for name, expiry in row.pop("eligible").items()
                if expiry is not None and now < datetime.fromisoformat(expiry)
            )
            if names:
                generations = {
                    name: (generation, datetime.fromisoformat(started))
                    for name, (generation, started) in (row["activity_generations"] or {}).items()
                    if name in names
                }
                results.append((repository, _preview(row["preview"]), names, generations))
        return tuple(results)

    def log(self, application_id: str, event: PublicationAudit) -> None:
        self._cursor.execute(
            """
            INSERT INTO project_publication_audit
                (application_id, actor, at, action, reason, before, after,
                 generation, control_id, affected)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                application_id,
                list(event.actor) if event.actor else None,
                event.at,
                event.action,
                event.reason,
                event.before,
                event.after,
                event.generation,
                event.control_id,
                _json(event.affected),
            ),
        )

    def audit(self, application_id: str) -> tuple[PublicationAudit, ...]:
        self._cursor.execute(
            """
            SELECT actor, at, action, reason, before, after, generation, control_id, affected
            FROM project_publication_audit WHERE application_id = %s ORDER BY sequence
            """,
            (application_id,),
        )
        return tuple(
            PublicationAudit(**{**row, "actor": tuple(row["actor"]) if row["actor"] else None})
            for row in self._cursor.fetchall()
        )
