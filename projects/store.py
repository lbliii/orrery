"""Transactional PostgreSQL persistence for prefix claims and the review trail."""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import fields
from datetime import datetime
from typing import TYPE_CHECKING, Literal, Protocol

import psycopg
from psycopg.errors import UndefinedTable
from psycopg.rows import dict_row

from .applications import Application, AuditEvent
from .claims import ClaimError

if TYPE_CHECKING:
    from .publication_store import EligibleRelease, PublicationStore
    from .source import ReleasePreview

ExternalKind = Literal["private", "canonical"]


class ClaimTransaction(Protocol):
    @property
    def publications(self) -> PublicationStore: ...
    def get(self, application_id: str) -> tuple[Application, str | None]: ...
    def list_applicant(
        self, account: tuple[str, str], after: str, limit: int
    ) -> tuple[Application, ...]: ...
    def list_pending_review(
        self, account: tuple[str, str], now: datetime, after: str, limit: int
    ) -> tuple[Application, ...]: ...
    def revision(self, application_id: str) -> int | None: ...
    def insert(self, app: Application, fingerprint: str) -> None: ...
    def update(self, app: Application, fingerprint: str | None) -> None: ...
    def has_project_prefix(self, prefix: str, now: datetime) -> bool: ...
    def has_project_repo(self, repo_id: int, now: datetime) -> bool: ...
    def due(self, now: datetime) -> tuple[Application, ...]: ...
    def log(self, event: AuditEvent) -> None: ...
    def audit(self, application_id: str) -> tuple[AuditEvent, ...]: ...
    def external_kind(self, prefix: str) -> ExternalKind | None: ...
    def occupy_external(self, prefix: str, kind: ExternalKind) -> None: ...


class ClaimStore(Protocol):
    def eligible_releases(
        self, now: datetime
    ) -> tuple[tuple[str, ReleasePreview, frozenset[str]], ...]: ...
    def transaction(self) -> AbstractContextManager[ClaimTransaction]: ...


_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS project_applications (
        id TEXT PRIMARY KEY,
        applicant TEXT[] NOT NULL,
        repo_id BIGINT NOT NULL,
        owner_id BIGINT NOT NULL,
        prefix TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN (
            'draft', 'pending', 'changes_requested', 'approved', 'withdrawn', 'rejected', 'expired'
        )),
        proof_expires_at TIMESTAMPTZ NOT NULL,
        fingerprint TEXT,
        claim_expires_at TIMESTAMPTZ,
        control_expires_at TIMESTAMPTZ,
        verified_at TIMESTAMPTZ,
        verified_commit TEXT,
        candidate_commit TEXT,
        repository TEXT
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS project_applications_prefix_idx
    ON project_applications (prefix)
    WHERE state IN ('pending', 'changes_requested', 'approved')
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS project_applications_repo_idx
    ON project_applications (repo_id)
    WHERE state IN ('pending', 'changes_requested', 'approved')
    """,
    """
    CREATE INDEX IF NOT EXISTS project_applications_applicant_idx
    ON project_applications (applicant, id COLLATE "C")
    """,
    """
    CREATE INDEX IF NOT EXISTS project_applications_review_idx
    ON project_applications (id COLLATE "C")
    WHERE state = 'pending' AND verified_at IS NOT NULL
    """,
    """
    CREATE TABLE IF NOT EXISTS project_external_prefixes (
        prefix TEXT PRIMARY KEY,
        kind TEXT NOT NULL CHECK (kind IN ('private', 'canonical'))
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_application_audit (
        sequence BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
        application_id TEXT NOT NULL REFERENCES project_applications (id),
        actor TEXT[],
        at TIMESTAMPTZ NOT NULL,
        action TEXT NOT NULL,
        reason TEXT NOT NULL,
        before TEXT,
        after TEXT NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS project_application_audit_app_idx
    ON project_application_audit (application_id, sequence)
    """,
)

_APP_COLUMNS = tuple(field.name for field in fields(Application))
_AUDIT_COLUMNS = tuple(field.name for field in fields(AuditEvent))
_APP_SELECT = ", ".join(_APP_COLUMNS)
_AUDIT_SELECT = ", ".join(_AUDIT_COLUMNS)

_LIVE = """
    (state = 'approved'
     OR (state IN ('pending', 'changes_requested') AND claim_expires_at > %s))
"""

# PostgreSQL transaction-scoped lock shared across all cooperating writers.
_CLAIM_LOCK = (0x4F525259, 0x434C414D)


class PostgresClaimStore:
    """Use a durable database shared by all application and prefix claim writers."""

    def __init__(self, database_url: str | None = None) -> None:
        self._database_url = (
            os.environ.get("DATABASE_URL", "") if database_url is None else database_url
        ).strip()
        if not self._database_url:
            raise ValueError("DATABASE_URL is required for the PostgreSQL project claim store")
        self._initialized = False

    @contextmanager
    def transaction(self) -> Iterator[PostgresClaimTransaction]:
        from .publication_store import SCHEMA as PUBLICATION_SCHEMA

        with psycopg.connect(self._database_url, row_factory=dict_row) as connection:
            # Subsequent statements must see the winner's commit after waiting for the lock.
            connection.isolation_level = psycopg.IsolationLevel.READ_COMMITTED
            with connection.transaction(), connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", _CLAIM_LOCK)
                if not self._initialized:
                    for statement in (*_SCHEMA, *PUBLICATION_SCHEMA):
                        cursor.execute(statement)
                yield PostgresClaimTransaction(cursor)
            self._initialized = True

    def eligible_releases(
        self, now: datetime
    ) -> tuple[tuple[str, ReleasePreview, frozenset[str]], ...]:
        return tuple(
            (repository, preview, names)
            for repository, preview, names, _generations in self.eligible_activity_releases(now)
        )

    def eligible_activity_releases(self, now: datetime) -> tuple[EligibleRelease, ...]:
        from .publication_store import PublicationStore

        # Catalog reads can run inside a claim callback. A plain MVCC read never
        # waits on the advisory lock, and one statement sees one complete release.
        try:
            with (
                psycopg.connect(
                    self._database_url, row_factory=dict_row, autocommit=True
                ) as connection,
                connection.cursor() as cursor,
            ):
                return PublicationStore(cursor).eligible(now)
        except UndefinedTable:
            # A fresh database has no releases until the first claim transaction.
            return ()


class PostgresClaimTransaction:
    def __init__(self, cursor: psycopg.Cursor) -> None:
        self._cursor = cursor

    @property
    def publications(self) -> PublicationStore:
        from .publication_store import PublicationStore

        return PublicationStore(self._cursor)

    @property
    def connection(self) -> psycopg.Connection:
        """Share this transaction with a canonical or private PostgreSQL writer."""
        return self._cursor.connection

    @staticmethod
    def _application(row: dict) -> Application:
        return Application(**{**row, "applicant": tuple(row["applicant"])})

    def get(self, application_id: str) -> tuple[Application, str | None]:
        self._cursor.execute(
            f"SELECT {_APP_SELECT}, fingerprint FROM project_applications WHERE id = %s",
            (application_id,),
        )
        row = self._cursor.fetchone()
        if row is None:
            raise ClaimError("application_not_found")
        fingerprint = row.pop("fingerprint")
        return self._application(row), fingerprint

    def list_applicant(
        self, account: tuple[str, str], after: str, limit: int
    ) -> tuple[Application, ...]:
        self._cursor.execute(
            f"""
            SELECT {_APP_SELECT} FROM project_applications
            WHERE applicant = %s AND id COLLATE "C" > %s
            ORDER BY id COLLATE "C" LIMIT %s
            """,
            (list(account), after, limit),
        )
        return tuple(self._application(row) for row in self._cursor.fetchall())

    def list_pending_review(
        self, account: tuple[str, str], now: datetime, after: str, limit: int
    ) -> tuple[Application, ...]:
        self._cursor.execute(
            f"""
            SELECT {_APP_SELECT} FROM project_applications
            WHERE applicant <> %s AND state = 'pending' AND verified_at IS NOT NULL
                AND claim_expires_at > %s AND id COLLATE "C" > %s
            ORDER BY id COLLATE "C" LIMIT %s
            """,
            (list(account), now, after, limit),
        )
        return tuple(self._application(row) for row in self._cursor.fetchall())

    def revision(self, application_id: str) -> int | None:
        self._cursor.execute(
            """
            SELECT sequence FROM project_application_audit
            WHERE application_id = %s ORDER BY sequence DESC LIMIT 1
            """,
            (application_id,),
        )
        row = self._cursor.fetchone()
        return row["sequence"] if row else None

    def insert(self, app: Application, fingerprint: str) -> None:
        values = tuple(
            list(app.applicant) if column == "applicant" else getattr(app, column)
            for column in _APP_COLUMNS
        )
        placeholders = ", ".join(["%s"] * (len(values) + 1))
        self._cursor.execute(
            f"INSERT INTO project_applications ({_APP_SELECT}, fingerprint) "
            f"VALUES ({placeholders})",
            (*values, fingerprint),
        )

    def update(self, app: Application, fingerprint: str | None) -> None:
        self._cursor.execute(
            """
            UPDATE project_applications SET state = %s, claim_expires_at = %s,
                control_expires_at = %s, verified_at = %s, verified_commit = %s,
                candidate_commit = %s, repository = %s, fingerprint = %s WHERE id = %s
            """,
            (
                app.state,
                app.claim_expires_at,
                app.control_expires_at,
                app.verified_at,
                app.verified_commit,
                app.candidate_commit,
                app.repository,
                fingerprint,
                app.id,
            ),
        )

    def has_project_prefix(self, prefix: str, now: datetime) -> bool:
        self._cursor.execute(
            f"SELECT 1 FROM project_applications WHERE prefix = %s AND {_LIVE} LIMIT 1",
            (prefix, now),
        )
        return self._cursor.fetchone() is not None

    def has_project_repo(self, repo_id: int, now: datetime) -> bool:
        self._cursor.execute(
            f"SELECT 1 FROM project_applications WHERE repo_id = %s AND {_LIVE} LIMIT 1",
            (repo_id, now),
        )
        return self._cursor.fetchone() is not None

    def due(self, now: datetime) -> tuple[Application, ...]:
        self._cursor.execute(
            f"""
            SELECT {_APP_SELECT} FROM project_applications
            WHERE state IN ('pending', 'changes_requested') AND claim_expires_at <= %s
            ORDER BY claim_expires_at, id
            """,
            (now,),
        )
        return tuple(self._application(row) for row in self._cursor.fetchall())

    def log(self, event: AuditEvent) -> None:
        self._cursor.execute(
            f"""
            INSERT INTO project_application_audit ({_AUDIT_SELECT})
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                event.application_id,
                list(event.actor) if event.actor else None,
                event.at,
                event.action,
                event.reason,
                event.before,
                event.after,
            ),
        )

    def audit(self, application_id: str) -> tuple[AuditEvent, ...]:
        self._cursor.execute(
            f"""
            SELECT {_AUDIT_SELECT} FROM project_application_audit
            WHERE application_id = %s ORDER BY sequence
            """,
            (application_id,),
        )
        return tuple(
            AuditEvent(**{**row, "actor": tuple(row["actor"]) if row["actor"] else None})
            for row in self._cursor.fetchall()
        )

    def external_kind(self, prefix: str) -> ExternalKind | None:
        self._cursor.execute(
            "SELECT kind FROM project_external_prefixes WHERE prefix = %s", (prefix,)
        )
        row = self._cursor.fetchone()
        return row["kind"] if row else None

    def occupy_external(self, prefix: str, kind: ExternalKind) -> None:
        self._cursor.execute(
            """
            INSERT INTO project_external_prefixes (prefix, kind) VALUES (%s, %s)
            ON CONFLICT (prefix) DO NOTHING
            """,
            (prefix, kind),
        )
