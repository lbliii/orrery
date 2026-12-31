"""Namespace registry with PostgreSQL durability and in-memory test adapter (ADR 0013)."""

from __future__ import annotations

import json
import os
import threading
from datetime import UTC, datetime
from typing import Any, Protocol

import psycopg
from psycopg.types.json import Jsonb

from .models import DEFAULT_RETENTION_DAYS, Namespace

_PG_DDL = (
    """
    CREATE TABLE IF NOT EXISTS orrery_namespaces (
        id TEXT PRIMARY KEY,
        created_at TIMESTAMPTZ NOT NULL,
        retention_days INTEGER NOT NULL,
        caller_allowlist JSONB NOT NULL DEFAULT '[]'::jsonb
    )
    """,
)


class NamespaceStore(Protocol):
    def get(self, namespace_id: str) -> Namespace | None: ...
    def list_all(self) -> tuple[Namespace, ...]: ...
    def put(self, record: Namespace) -> Namespace: ...
    def delete(self, namespace_id: str) -> bool: ...
    def clear(self) -> None: ...


class InMemoryNamespaceStore:
    """In-process namespace store for local mode and unit tests."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: dict[str, Namespace] = {}

    def get(self, namespace_id: str) -> Namespace | None:
        key = namespace_id.strip().lower()
        with self._lock:
            return self._rows.get(key)

    def list_all(self) -> tuple[Namespace, ...]:
        with self._lock:
            return tuple(sorted(self._rows.values(), key=lambda ns: ns.id))

    def put(self, record: Namespace) -> Namespace:
        key = record.id.strip().lower()
        normalized = Namespace(
            id=key,
            created_at=record.created_at,
            retention_days=record.retention_days,
            caller_allowlist=record.caller_allowlist,
        )
        with self._lock:
            self._rows[key] = normalized
        return normalized

    def delete(self, namespace_id: str) -> bool:
        key = namespace_id.strip().lower()
        with self._lock:
            return self._rows.pop(key, None) is not None

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()


class PostgresNamespaceStore:
    """PostgreSQL-backed namespace store shared across replicas."""

    def __init__(self, database_url: str, *, connect: Any = None) -> None:
        self._database_url = database_url
        self._connect = connect or psycopg.connect
        self._schema_ready = False

    def ensure_schema(self) -> None:
        with self._connect(self._database_url, connect_timeout=5) as conn:
            for ddl in _PG_DDL:
                conn.execute(ddl)
            conn.commit()
        self._schema_ready = True

    def _ensure(self) -> None:
        if not self._schema_ready:
            self.ensure_schema()

    @staticmethod
    def _row_to_namespace(row: tuple[Any, ...]) -> Namespace:
        raw_allow = row[3]
        allow = raw_allow if isinstance(raw_allow, list) else json.loads(raw_allow)
        return Namespace(
            id=str(row[0]),
            created_at=row[1],
            retention_days=int(row[2]),
            caller_allowlist=tuple(str(c) for c in allow),
        )

    def get(self, namespace_id: str) -> Namespace | None:
        self._ensure()
        key = namespace_id.strip().lower()
        with self._connect(self._database_url, connect_timeout=5) as conn:
            row = conn.execute(
                "SELECT id, created_at, retention_days, caller_allowlist FROM "
                "orrery_namespaces WHERE id = %s",
                (key,),
            ).fetchone()
        return None if row is None else self._row_to_namespace(row)

    def list_all(self) -> tuple[Namespace, ...]:
        self._ensure()
        with self._connect(self._database_url, connect_timeout=5) as conn:
            rows = conn.execute(
                "SELECT id, created_at, retention_days, caller_allowlist FROM "
                "orrery_namespaces ORDER BY id ASC"
            ).fetchall()
        return tuple(self._row_to_namespace(r) for r in rows)

    def put(self, record: Namespace) -> Namespace:
        self._ensure()
        key = record.id.strip().lower()
        normalized = Namespace(
            id=key,
            created_at=record.created_at,
            retention_days=record.retention_days,
            caller_allowlist=record.caller_allowlist,
        )
        with self._connect(self._database_url, connect_timeout=5) as conn:
            conn.execute(
                "INSERT INTO orrery_namespaces (id, created_at, retention_days, caller_allowlist) "
                "VALUES (%s, %s, %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET "
                "retention_days = EXCLUDED.retention_days, "
                "caller_allowlist = EXCLUDED.caller_allowlist",
                (
                    normalized.id,
                    normalized.created_at,
                    normalized.retention_days,
                    Jsonb(list(normalized.caller_allowlist)),
                ),
            )
            conn.commit()
        return normalized

    def delete(self, namespace_id: str) -> bool:
        self._ensure()
        key = namespace_id.strip().lower()
        with self._connect(self._database_url, connect_timeout=5) as conn:
            cur = conn.execute(
                "DELETE FROM orrery_namespaces WHERE id = %s",
                (key,),
            )
            conn.commit()
            return int(cur.rowcount or 0) > 0

    def clear(self) -> None:
        self._ensure()
        with self._connect(self._database_url, connect_timeout=5) as conn:
            conn.execute("DELETE FROM orrery_namespaces")
            conn.commit()


_configured: NamespaceStore | None = None
_default_memory = InMemoryNamespaceStore()
_env_pg: PostgresNamespaceStore | None = None
_env_pg_url: str | None = None


def configure_namespace_store(store: NamespaceStore | None) -> None:
    """Inject a namespace store (tests or explicit boot); None restores env selection."""
    global _configured
    _configured = store


def get_namespace_store() -> NamespaceStore:
    """Active store: injected -> Postgres when DATABASE_URL is set -> in-memory."""
    global _env_pg, _env_pg_url
    if _configured is not None:
        return _configured
    db_url = os.environ.get("DATABASE_URL", "").strip()
    if db_url:
        if _env_pg is None or _env_pg_url != db_url:
            _env_pg = PostgresNamespaceStore(db_url)
            _env_pg_url = db_url
        return _env_pg
    return _default_memory


def get_namespace(namespace_id: str) -> Namespace | None:
    return get_namespace_store().get(namespace_id)


def list_namespaces() -> tuple[Namespace, ...]:
    return get_namespace_store().list_all()


def register_namespace(
    namespace_id: str,
    *,
    retention_days: int = DEFAULT_RETENTION_DAYS,
    caller_allowlist: tuple[str, ...] = (),
    created_at: datetime | None = None,
) -> Namespace:
    """Insert or update a namespace record; caller must validate slug and uniqueness."""
    key = namespace_id.strip().lower()
    record = Namespace(
        id=key,
        created_at=created_at or datetime.now(tz=UTC),
        retention_days=retention_days,
        caller_allowlist=caller_allowlist,
    )
    return get_namespace_store().put(record)


def reset_namespace_store() -> None:
    """Clear the active store (tests)."""
    global _configured, _env_pg, _env_pg_url
    if _configured is not None:
        _configured.clear()
    _configured = None
    _env_pg = None
    _env_pg_url = None
    _default_memory.clear()
