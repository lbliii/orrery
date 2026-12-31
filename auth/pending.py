"""Pending OAuth authorization requests, bound to the browser that started them.

A request lives from `GET /oauth/authorize` until the consent decision issues
a code. Records are keyed by a random transaction id; the browser proves it
started the request with a separate secret kept in an HttpOnly cookie.
"""

from __future__ import annotations

import os
import secrets
import threading
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

PENDING_TTL = timedelta(minutes=10)
PENDING_COOKIE = "__Host-orrery-oauth-consent"
RETURN_COOKIE = "__Host-orrery-oauth-return"


@dataclass(frozen=True, slots=True)
class PendingAuthorization:
    txn_id: str
    browser_digest: str
    client_id: str
    client_name: str
    redirect_uri: str
    state: str | None
    code_challenge: str
    resource: str | None
    expires_at: datetime
    decided: bool = False


def new_pending_secret() -> str:
    return secrets.token_urlsafe(32)


class InMemoryPendingStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: dict[str, PendingAuthorization] = {}
        self._returns: dict[str, tuple[str, datetime]] = {}

    def put(self, pending: PendingAuthorization) -> None:
        with self._lock:
            now = datetime.now(tz=UTC)
            for key, row in list(self._rows.items()):
                if row.expires_at <= now:
                    del self._rows[key]
            self._rows[pending.txn_id] = pending

    def get(self, txn_id: str, *, now: datetime | None = None) -> PendingAuthorization | None:
        ts = now or datetime.now(tz=UTC)
        with self._lock:
            row = self._rows.get(txn_id)
        if row is None or row.expires_at <= ts:
            return None
        return row

    def latest_for_browser(
        self, browser_digest: str, *, now: datetime | None = None
    ) -> PendingAuthorization | None:
        ts = now or datetime.now(tz=UTC)
        with self._lock:
            rows = [
                row
                for row in self._rows.values()
                if row.browser_digest == browser_digest and row.expires_at > ts and not row.decided
            ]
        return max(rows, key=lambda row: row.expires_at) if rows else None

    def claim(self, txn_id: str, *, now: datetime | None = None) -> PendingAuthorization | None:
        ts = now or datetime.now(tz=UTC)
        with self._lock:
            row = self._rows.get(txn_id)
            if row is None or row.expires_at <= ts or row.decided:
                return None
            claimed = replace(row, decided=True)
            self._rows[txn_id] = claimed
        return claimed

    def delete(self, txn_id: str) -> None:
        with self._lock:
            self._rows.pop(txn_id, None)

    def put_return(self, token_digest: str, txn_id: str) -> None:
        with self._lock:
            self._returns[token_digest] = (txn_id, datetime.now(tz=UTC) + PENDING_TTL)

    def pop_return(self, token_digest: str) -> str | None:
        with self._lock:
            row = self._returns.pop(token_digest, None)
        if row is None or row[1] <= datetime.now(tz=UTC):
            return None
        return row[0]


_PG_DDL = (
    """
    CREATE TABLE IF NOT EXISTS orrery_oauth_pending (
        txn_id TEXT PRIMARY KEY,
        browser_digest TEXT NOT NULL,
        client_id TEXT NOT NULL,
        client_name TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        state TEXT,
        code_challenge TEXT NOT NULL,
        resource TEXT,
        expires_at TIMESTAMPTZ NOT NULL,
        decided BOOLEAN NOT NULL DEFAULT FALSE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orrery_oauth_returns (
        token_digest TEXT PRIMARY KEY,
        txn_id TEXT NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL
    )
    """,
)

_COLUMNS = (
    "txn_id, browser_digest, client_id, client_name, redirect_uri, state, "
    "code_challenge, resource, expires_at, decided"
)


def _row(row: tuple[Any, ...]) -> PendingAuthorization:
    return PendingAuthorization(*row)


class PostgresPendingStore:
    def __init__(self, database_url: str) -> None:
        self._database_url = database_url
        self._ready = False
        self._lock = threading.Lock()

    def _connect(self) -> psycopg.Connection:
        conn = psycopg.connect(self._database_url, connect_timeout=5)
        if not self._ready:
            with self._lock:
                if not self._ready:
                    for ddl in _PG_DDL:
                        conn.execute(ddl)
                    conn.commit()
                    self._ready = True
        return conn

    def put(self, pending: PendingAuthorization) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM orrery_oauth_pending WHERE expires_at <= %s",
                (datetime.now(tz=UTC),),
            )
            conn.execute(
                f"INSERT INTO orrery_oauth_pending ({_COLUMNS}) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                (
                    pending.txn_id,
                    pending.browser_digest,
                    pending.client_id,
                    pending.client_name,
                    pending.redirect_uri,
                    pending.state,
                    pending.code_challenge,
                    pending.resource,
                    pending.expires_at,
                    pending.decided,
                ),
            )

    def get(self, txn_id: str, *, now: datetime | None = None) -> PendingAuthorization | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM orrery_oauth_pending "
                "WHERE txn_id = %s AND expires_at > %s",
                (txn_id, now or datetime.now(tz=UTC)),
            ).fetchone()
        return _row(row) if row else None

    def latest_for_browser(
        self, browser_digest: str, *, now: datetime | None = None
    ) -> PendingAuthorization | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {_COLUMNS} FROM orrery_oauth_pending "
                "WHERE browser_digest = %s AND expires_at > %s AND NOT decided "
                "ORDER BY expires_at DESC LIMIT 1",
                (browser_digest, now or datetime.now(tz=UTC)),
            ).fetchone()
        return _row(row) if row else None

    def claim(self, txn_id: str, *, now: datetime | None = None) -> PendingAuthorization | None:
        with self._connect() as conn:
            row = conn.execute(
                "UPDATE orrery_oauth_pending SET decided = TRUE "
                f"WHERE txn_id = %s AND expires_at > %s AND NOT decided RETURNING {_COLUMNS}",
                (txn_id, now or datetime.now(tz=UTC)),
            ).fetchone()
        return _row(row) if row else None

    def delete(self, txn_id: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM orrery_oauth_pending WHERE txn_id = %s", (txn_id,))

    def put_return(self, token_digest: str, txn_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO orrery_oauth_returns (token_digest, txn_id, expires_at) "
                "VALUES (%s, %s, %s)",
                (token_digest, txn_id, datetime.now(tz=UTC) + PENDING_TTL),
            )

    def pop_return(self, token_digest: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "DELETE FROM orrery_oauth_returns WHERE token_digest = %s "
                "RETURNING txn_id, expires_at",
                (token_digest,),
            ).fetchone()
        if row is None or row[1] <= datetime.now(tz=UTC):
            return None
        return row[0]


_memory = InMemoryPendingStore()
_pg: dict[str, PostgresPendingStore] = {}


def active_pending_store() -> InMemoryPendingStore | PostgresPendingStore:
    db_url = os.environ.get("DATABASE_URL", "").strip()
    if db_url:
        store = _pg.get(db_url)
        if store is None:
            store = _pg[db_url] = PostgresPendingStore(db_url)
        return store
    return _memory


def reset_pending_store() -> None:
    global _memory
    _memory = InMemoryPendingStore()
