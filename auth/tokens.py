"""OAuth 2.1 + PKCE S256 + hashed rotating bearer tokens (ADR 0013).

Reuses MCPortal patterns: dynamic client registration with any-port loopback
redirects (Codex), PKCE S256, SHA-256 hashed access/refresh tokens, refresh
rotation with family-wide reuse revocation, RFC 7009 revoke, and Postgres
persistence so multiple instances share auth state.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol
from urllib.parse import urlparse

import psycopg
from psycopg.types.json import Jsonb

ACCESS_TOKEN_TTL = timedelta(hours=1)
REFRESH_TOKEN_TTL = timedelta(days=30)
AUTH_CODE_TTL = timedelta(minutes=5)

Role = Literal["user", "admin"]
AccountStatus = Literal["active", "suspended"]
AuthMethod = Literal["oauth_bearer", "session"]


@dataclass(frozen=True, slots=True)
class Actor:
    """Authenticated caller derived from a verified credential."""

    caller_id: str
    subject: str
    scopes: tuple[str, ...] = ("read",)
    method: AuthMethod = "oauth_bearer"
    status: AccountStatus = "active"
    role: Role = "user"


@dataclass(frozen=True, slots=True)
class OAuthClient:
    client_id: str
    client_name: str
    redirect_uris: tuple[str, ...]
    created_at: datetime


@dataclass(frozen=True, slots=True)
class AuthorizationCode:
    code_digest: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    caller_id: str
    subject: str
    scopes: tuple[str, ...]
    expires_at: datetime
    used: bool = False


@dataclass(frozen=True, slots=True)
class TokenRecord:
    token_digest: str
    token_kind: Literal["access", "refresh"]
    family_id: str
    client_id: str
    caller_id: str
    subject: str
    scopes: tuple[str, ...]
    role: Role
    status: AccountStatus
    issued_at: datetime
    expires_at: datetime
    revoked_at: datetime | None = None
    rotated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class IssuedTokenPair:
    access_token: str = field(repr=False)
    refresh_token: str = field(repr=False)
    family_id: str = ""
    expires_in: int = int(ACCESS_TOKEN_TTL.total_seconds())
    token_type: str = "Bearer"
    scope: str = "read"


def token_digest(raw_token: str) -> str:
    """Hex SHA-256 digest of a raw token (tokens are never stored in plaintext)."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def pkce_s256_challenge(code_verifier: str) -> str:
    """Compute RFC 7636 S256 code_challenge from a code_verifier."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def verify_pkce_s256(code_verifier: str, expected_challenge: str) -> bool:
    if not code_verifier or not expected_challenge:
        return False
    computed = pkce_s256_challenge(code_verifier)
    return hmac.compare_digest(computed, expected_challenge)


def is_valid_redirect_uri(uri: str) -> bool:
    """Allow HTTPS or any-port loopback HTTP (127.0.0.1 / localhost / [::1])."""
    parsed = urlparse((uri or "").strip())
    if parsed.fragment:
        return False
    if parsed.scheme == "https" and bool(parsed.hostname):
        return True
    return parsed.scheme == "http" and parsed.hostname in {"127.0.0.1", "localhost", "::1"}


class TokenStore(Protocol):
    def register_client(self, client_name: str, redirect_uris: tuple[str, ...]) -> OAuthClient: ...
    def get_client(self, client_id: str) -> OAuthClient | None: ...
    def create_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        caller_id: str,
        subject: str,
        scopes: tuple[str, ...] = ("read",),
        now: datetime | None = None,
    ) -> str: ...
    def exchange_authorization_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        now: datetime | None = None,
    ) -> IssuedTokenPair: ...
    def issue_token_pair(
        self,
        *,
        client_id: str,
        caller_id: str,
        subject: str,
        scopes: tuple[str, ...] = ("read",),
        role: Role = "user",
        status: AccountStatus = "active",
        family_id: str | None = None,
        now: datetime | None = None,
    ) -> IssuedTokenPair: ...
    def verify_access_token(
        self, raw_token: str, *, now: datetime | None = None
    ) -> Actor | None: ...
    def rotate_refresh_token(
        self,
        raw_refresh_token: str,
        *,
        client_id: str | None = None,
        now: datetime | None = None,
    ) -> IssuedTokenPair: ...
    def revoke_token(self, raw_token: str, *, now: datetime | None = None) -> bool: ...
    def revoke_family(self, family_id: str, *, now: datetime | None = None) -> int: ...


class OAuthError(ValueError):
    def __init__(self, code: str, description: str = "") -> None:
        self.code = code
        self.description = description or code
        super().__init__(self.description)


class InMemoryTokenStore:
    """In-memory OAuth 2.1 store for unit tests and local single-process dev."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._clients: dict[str, OAuthClient] = {}
        self._codes: dict[str, AuthorizationCode] = {}
        self._tokens: dict[str, TokenRecord] = {}

    def register_client(self, client_name: str, redirect_uris: tuple[str, ...]) -> OAuthClient:
        cleaned = tuple(u.strip() for u in redirect_uris if u.strip())
        if not cleaned or not all(is_valid_redirect_uri(u) for u in cleaned):
            raise OAuthError(
                "invalid_redirect_uri", "All redirect_uris must be https or loopback http"
            )
        client = OAuthClient(
            client_id=f"orr_cli_{secrets.token_urlsafe(16)}",
            client_name=(client_name or "orrery-client").strip()[:120] or "orrery-client",
            redirect_uris=cleaned,
            created_at=datetime.now(tz=UTC),
        )
        with self._lock:
            self._clients[client.client_id] = client
        return client

    def get_client(self, client_id: str) -> OAuthClient | None:
        with self._lock:
            return self._clients.get(client_id)

    def create_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        caller_id: str,
        subject: str,
        scopes: tuple[str, ...] = ("read",),
        now: datetime | None = None,
    ) -> str:
        ts = now or datetime.now(tz=UTC)
        raw_code = f"orr_ac_{secrets.token_urlsafe(24)}"
        rec = AuthorizationCode(
            code_digest=token_digest(raw_code),
            client_id=client_id,
            redirect_uri=redirect_uri,
            code_challenge=code_challenge,
            caller_id=caller_id,
            subject=subject,
            scopes=scopes,
            expires_at=ts + AUTH_CODE_TTL,
        )
        with self._lock:
            self._codes[rec.code_digest] = rec
        return raw_code

    def exchange_authorization_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        now: datetime | None = None,
    ) -> IssuedTokenPair:
        ts = now or datetime.now(tz=UTC)
        digest = token_digest(code)
        with self._lock:
            rec = self._codes.get(digest)
            if rec is None or rec.used or rec.expires_at <= ts:
                raise OAuthError("invalid_grant", "Authorization code is invalid or expired")
            if rec.client_id != client_id or rec.redirect_uri != redirect_uri:
                raise OAuthError("invalid_grant", "Authorization code client or redirect mismatch")
            if not verify_pkce_s256(code_verifier, rec.code_challenge):
                raise OAuthError("invalid_grant", "PKCE S256 verification failed")
            self._codes[digest] = AuthorizationCode(
                code_digest=rec.code_digest,
                client_id=rec.client_id,
                redirect_uri=rec.redirect_uri,
                code_challenge=rec.code_challenge,
                caller_id=rec.caller_id,
                subject=rec.subject,
                scopes=rec.scopes,
                expires_at=rec.expires_at,
                used=True,
            )
        return self.issue_token_pair(
            client_id=rec.client_id,
            caller_id=rec.caller_id,
            subject=rec.subject,
            scopes=rec.scopes,
            now=ts,
        )

    def issue_token_pair(
        self,
        *,
        client_id: str,
        caller_id: str,
        subject: str,
        scopes: tuple[str, ...] = ("read",),
        role: Role = "user",
        status: AccountStatus = "active",
        family_id: str | None = None,
        now: datetime | None = None,
    ) -> IssuedTokenPair:
        ts = now or datetime.now(tz=UTC)
        fam = family_id or f"fam_{secrets.token_urlsafe(16)}"
        access_raw = f"orr_at_{secrets.token_urlsafe(32)}"
        refresh_raw = f"orr_rt_{secrets.token_urlsafe(32)}"
        access_rec = TokenRecord(
            token_digest=token_digest(access_raw),
            token_kind="access",
            family_id=fam,
            client_id=client_id,
            caller_id=caller_id,
            subject=subject,
            scopes=scopes,
            role=role,
            status=status,
            issued_at=ts,
            expires_at=ts + ACCESS_TOKEN_TTL,
        )
        refresh_rec = TokenRecord(
            token_digest=token_digest(refresh_raw),
            token_kind="refresh",
            family_id=fam,
            client_id=client_id,
            caller_id=caller_id,
            subject=subject,
            scopes=scopes,
            role=role,
            status=status,
            issued_at=ts,
            expires_at=ts + REFRESH_TOKEN_TTL,
        )
        with self._lock:
            self._tokens[access_rec.token_digest] = access_rec
            self._tokens[refresh_rec.token_digest] = refresh_rec
        return IssuedTokenPair(
            access_token=access_raw,
            refresh_token=refresh_raw,
            family_id=fam,
            expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
            scope=" ".join(scopes),
        )

    def verify_access_token(self, raw_token: str, *, now: datetime | None = None) -> Actor | None:
        if not raw_token:
            return None
        ts = now or datetime.now(tz=UTC)
        digest = token_digest(raw_token)
        with self._lock:
            rec = self._tokens.get(digest)
        if rec is None or rec.token_kind != "access":
            return None
        if rec.revoked_at is not None or rec.expires_at <= ts:
            return None
        return Actor(
            caller_id=rec.caller_id,
            subject=rec.subject,
            scopes=rec.scopes,
            method="oauth_bearer",
            status=rec.status,
            role=rec.role,
        )

    def rotate_refresh_token(
        self,
        raw_refresh_token: str,
        *,
        client_id: str | None = None,
        now: datetime | None = None,
    ) -> IssuedTokenPair:
        ts = now or datetime.now(tz=UTC)
        digest = token_digest(raw_refresh_token)
        with self._lock:
            rec = self._tokens.get(digest)
            if rec is None or rec.token_kind != "refresh":
                raise OAuthError("invalid_grant", "Unknown refresh token")
            if client_id is not None and rec.client_id != client_id:
                raise OAuthError("invalid_grant", "Refresh token client mismatch")
            if rec.rotated_at is not None or rec.revoked_at is not None:
                # Reuse detection: revoke the entire token family immediately.
                for k, existing in list(self._tokens.items()):
                    if existing.family_id == rec.family_id and existing.revoked_at is None:
                        self._tokens[k] = TokenRecord(
                            token_digest=existing.token_digest,
                            token_kind=existing.token_kind,
                            family_id=existing.family_id,
                            client_id=existing.client_id,
                            caller_id=existing.caller_id,
                            subject=existing.subject,
                            scopes=existing.scopes,
                            role=existing.role,
                            status=existing.status,
                            issued_at=existing.issued_at,
                            expires_at=existing.expires_at,
                            revoked_at=ts,
                            rotated_at=existing.rotated_at,
                        )
                raise OAuthError("invalid_grant", "Refresh token reuse detected; family revoked")
            if rec.expires_at <= ts:
                raise OAuthError("invalid_grant", "Refresh token expired")
            self._tokens[digest] = TokenRecord(
                token_digest=rec.token_digest,
                token_kind=rec.token_kind,
                family_id=rec.family_id,
                client_id=rec.client_id,
                caller_id=rec.caller_id,
                subject=rec.subject,
                scopes=rec.scopes,
                role=rec.role,
                status=rec.status,
                issued_at=rec.issued_at,
                expires_at=rec.expires_at,
                revoked_at=rec.revoked_at,
                rotated_at=ts,
            )
        return self.issue_token_pair(
            client_id=rec.client_id,
            caller_id=rec.caller_id,
            subject=rec.subject,
            scopes=rec.scopes,
            role=rec.role,
            status=rec.status,
            family_id=rec.family_id,
            now=ts,
        )

    def revoke_token(self, raw_token: str, *, now: datetime | None = None) -> bool:
        ts = now or datetime.now(tz=UTC)
        digest = token_digest(raw_token)
        with self._lock:
            rec = self._tokens.get(digest)
            if rec is None:
                return False
            fam = rec.family_id
        self.revoke_family(fam, now=ts)
        return True

    def revoke_family(self, family_id: str, *, now: datetime | None = None) -> int:
        ts = now or datetime.now(tz=UTC)
        count = 0
        with self._lock:
            for k, existing in list(self._tokens.items()):
                if existing.family_id == family_id and existing.revoked_at is None:
                    self._tokens[k] = TokenRecord(
                        token_digest=existing.token_digest,
                        token_kind=existing.token_kind,
                        family_id=existing.family_id,
                        client_id=existing.client_id,
                        caller_id=existing.caller_id,
                        subject=existing.subject,
                        scopes=existing.scopes,
                        role=existing.role,
                        status=existing.status,
                        issued_at=existing.issued_at,
                        expires_at=existing.expires_at,
                        revoked_at=ts,
                        rotated_at=existing.rotated_at,
                    )
                    count += 1
        return count


_PG_DDL = (
    """
    CREATE TABLE IF NOT EXISTS orrery_oauth_clients (
        client_id TEXT PRIMARY KEY,
        client_name TEXT NOT NULL,
        redirect_uris JSONB NOT NULL,
        created_at TIMESTAMPTZ NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orrery_oauth_codes (
        code_digest TEXT PRIMARY KEY,
        client_id TEXT NOT NULL,
        redirect_uri TEXT NOT NULL,
        code_challenge TEXT NOT NULL,
        caller_id TEXT NOT NULL,
        subject TEXT NOT NULL,
        scopes JSONB NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        used BOOLEAN NOT NULL DEFAULT FALSE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS orrery_oauth_tokens (
        token_digest TEXT PRIMARY KEY,
        token_kind TEXT NOT NULL,
        family_id TEXT NOT NULL,
        client_id TEXT NOT NULL,
        caller_id TEXT NOT NULL,
        subject TEXT NOT NULL,
        scopes JSONB NOT NULL,
        role TEXT NOT NULL,
        status TEXT NOT NULL,
        issued_at TIMESTAMPTZ NOT NULL,
        expires_at TIMESTAMPTZ NOT NULL,
        revoked_at TIMESTAMPTZ,
        rotated_at TIMESTAMPTZ
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_orrery_oauth_tokens_family ON orrery_oauth_tokens (family_id)",
)


class PostgresTokenStore:
    """PostgreSQL-backed OAuth 2.1 store for multi-instance deployments."""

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

    def register_client(self, client_name: str, redirect_uris: tuple[str, ...]) -> OAuthClient:
        self._ensure()
        cleaned = tuple(u.strip() for u in redirect_uris if u.strip())
        if not cleaned or not all(is_valid_redirect_uri(u) for u in cleaned):
            raise OAuthError(
                "invalid_redirect_uri", "All redirect_uris must be https or loopback http"
            )
        client = OAuthClient(
            client_id=f"orr_cli_{secrets.token_urlsafe(16)}",
            client_name=(client_name or "orrery-client").strip()[:120] or "orrery-client",
            redirect_uris=cleaned,
            created_at=datetime.now(tz=UTC),
        )
        with self._connect(self._database_url, connect_timeout=5) as conn:
            conn.execute(
                "INSERT INTO orrery_oauth_clients (client_id, client_name, "
                "redirect_uris, created_at) "
                "VALUES (%s, %s, %s, %s)",
                (
                    client.client_id,
                    client.client_name,
                    Jsonb(list(client.redirect_uris)),
                    client.created_at,
                ),
            )
            conn.commit()
        return client

    def get_client(self, client_id: str) -> OAuthClient | None:
        self._ensure()
        with self._connect(self._database_url, connect_timeout=5) as conn:
            row = conn.execute(
                "SELECT client_id, client_name, redirect_uris, created_at FROM "
                "orrery_oauth_clients WHERE client_id = %s",
                (client_id,),
            ).fetchone()
        if row is None:
            return None
        uris = row[2] if isinstance(row[2], list) else json.loads(row[2])
        return OAuthClient(
            client_id=row[0], client_name=row[1], redirect_uris=tuple(uris), created_at=row[3]
        )

    def create_authorization_code(
        self,
        *,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        caller_id: str,
        subject: str,
        scopes: tuple[str, ...] = ("read",),
        now: datetime | None = None,
    ) -> str:
        self._ensure()
        ts = now or datetime.now(tz=UTC)
        raw_code = f"orr_ac_{secrets.token_urlsafe(24)}"
        with self._connect(self._database_url, connect_timeout=5) as conn:
            conn.execute(
                "INSERT INTO orrery_oauth_codes (code_digest, client_id, redirect_uri, "
                "code_challenge, caller_id, subject, scopes, expires_at, used) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, FALSE)",
                (
                    token_digest(raw_code),
                    client_id,
                    redirect_uri,
                    code_challenge,
                    caller_id,
                    subject,
                    Jsonb(list(scopes)),
                    ts + AUTH_CODE_TTL,
                ),
            )
            conn.commit()
        return raw_code

    def exchange_authorization_code(
        self,
        *,
        code: str,
        client_id: str,
        redirect_uri: str,
        code_verifier: str,
        now: datetime | None = None,
    ) -> IssuedTokenPair:
        self._ensure()
        ts = now or datetime.now(tz=UTC)
        digest = token_digest(code)
        with self._connect(self._database_url, connect_timeout=5) as conn:
            row = conn.execute(
                "SELECT client_id, redirect_uri, code_challenge, caller_id, subject, "
                "scopes, expires_at, used "
                "FROM orrery_oauth_codes WHERE code_digest = %s FOR UPDATE",
                (digest,),
            ).fetchone()
            if row is None or row[7] or row[6] <= ts:
                raise OAuthError("invalid_grant", "Authorization code is invalid or expired")
            if row[0] != client_id or row[1] != redirect_uri:
                raise OAuthError("invalid_grant", "Authorization code client or redirect mismatch")
            if not verify_pkce_s256(code_verifier, row[2]):
                raise OAuthError("invalid_grant", "PKCE S256 verification failed")
            conn.execute(
                "UPDATE orrery_oauth_codes SET used = TRUE WHERE code_digest = %s", (digest,)
            )
            conn.commit()
        scopes = tuple(row[5] if isinstance(row[5], list) else json.loads(row[5]))
        return self.issue_token_pair(
            client_id=row[0], caller_id=row[3], subject=row[4], scopes=scopes, now=ts
        )

    def issue_token_pair(
        self,
        *,
        client_id: str,
        caller_id: str,
        subject: str,
        scopes: tuple[str, ...] = ("read",),
        role: Role = "user",
        status: AccountStatus = "active",
        family_id: str | None = None,
        now: datetime | None = None,
    ) -> IssuedTokenPair:
        self._ensure()
        ts = now or datetime.now(tz=UTC)
        fam = family_id or f"fam_{secrets.token_urlsafe(16)}"
        access_raw = f"orr_at_{secrets.token_urlsafe(32)}"
        refresh_raw = f"orr_rt_{secrets.token_urlsafe(32)}"
        with self._connect(self._database_url, connect_timeout=5) as conn:
            for raw, kind, ttl in (
                (access_raw, "access", ACCESS_TOKEN_TTL),
                (refresh_raw, "refresh", REFRESH_TOKEN_TTL),
            ):
                conn.execute(
                    "INSERT INTO orrery_oauth_tokens (token_digest, token_kind, family_id, "
                    "client_id, caller_id, subject, scopes, role, status, issued_at, expires_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                    (
                        token_digest(raw),
                        kind,
                        fam,
                        client_id,
                        caller_id,
                        subject,
                        Jsonb(list(scopes)),
                        role,
                        status,
                        ts,
                        ts + ttl,
                    ),
                )
            conn.commit()
        return IssuedTokenPair(
            access_token=access_raw,
            refresh_token=refresh_raw,
            family_id=fam,
            expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
            scope=" ".join(scopes),
        )

    def verify_access_token(self, raw_token: str, *, now: datetime | None = None) -> Actor | None:
        if not raw_token:
            return None
        self._ensure()
        ts = now or datetime.now(tz=UTC)
        with self._connect(self._database_url, connect_timeout=5) as conn:
            row = conn.execute(
                "SELECT caller_id, subject, scopes, role, status, expires_at, revoked_at "
                "FROM orrery_oauth_tokens WHERE token_digest = %s AND token_kind = 'access'",
                (token_digest(raw_token),),
            ).fetchone()
        if row is None or row[6] is not None or row[5] <= ts:
            return None
        scopes = tuple(row[2] if isinstance(row[2], list) else json.loads(row[2]))
        return Actor(
            caller_id=row[0],
            subject=row[1],
            scopes=scopes,
            method="oauth_bearer",
            role=row[3],
            status=row[4],
        )

    def rotate_refresh_token(
        self,
        raw_refresh_token: str,
        *,
        client_id: str | None = None,
        now: datetime | None = None,
    ) -> IssuedTokenPair:
        self._ensure()
        ts = now or datetime.now(tz=UTC)
        digest = token_digest(raw_refresh_token)
        with self._connect(self._database_url, connect_timeout=5) as conn:
            row = conn.execute(
                "SELECT family_id, client_id, caller_id, subject, scopes, role, status, "
                "expires_at, revoked_at, rotated_at "
                "FROM orrery_oauth_tokens WHERE token_digest = %s AND token_kind = "
                "'refresh' FOR UPDATE",
                (digest,),
            ).fetchone()
            if row is None:
                raise OAuthError("invalid_grant", "Unknown refresh token")
            if client_id is not None and row[1] != client_id:
                raise OAuthError("invalid_grant", "Refresh token client mismatch")
            if row[8] is not None or row[9] is not None:
                conn.execute(
                    "UPDATE orrery_oauth_tokens SET revoked_at = %s WHERE family_id = %s AND "
                    "revoked_at IS NULL",
                    (ts, row[0]),
                )
                conn.commit()
                raise OAuthError("invalid_grant", "Refresh token reuse detected; family revoked")
            if row[7] <= ts:
                raise OAuthError("invalid_grant", "Refresh token expired")
            conn.execute(
                "UPDATE orrery_oauth_tokens SET rotated_at = %s WHERE token_digest = %s",
                (ts, digest),
            )
            conn.commit()
        scopes = tuple(row[4] if isinstance(row[4], list) else json.loads(row[4]))
        return self.issue_token_pair(
            client_id=row[1],
            caller_id=row[2],
            subject=row[3],
            scopes=scopes,
            role=row[5],
            status=row[6],
            family_id=row[0],
            now=ts,
        )

    def revoke_token(self, raw_token: str, *, now: datetime | None = None) -> bool:
        self._ensure()
        ts = now or datetime.now(tz=UTC)
        with self._connect(self._database_url, connect_timeout=5) as conn:
            row = conn.execute(
                "SELECT family_id FROM orrery_oauth_tokens WHERE token_digest = %s",
                (token_digest(raw_token),),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "UPDATE orrery_oauth_tokens SET revoked_at = %s WHERE family_id = %s AND "
                "revoked_at IS NULL",
                (ts, row[0]),
            )
            conn.commit()
        return True

    def revoke_family(self, family_id: str, *, now: datetime | None = None) -> int:
        self._ensure()
        ts = now or datetime.now(tz=UTC)
        with self._connect(self._database_url, connect_timeout=5) as conn:
            cur = conn.execute(
                "UPDATE orrery_oauth_tokens SET revoked_at = %s WHERE family_id = %s AND "
                "revoked_at IS NULL",
                (ts, family_id),
            )
            conn.commit()
            return int(cur.rowcount or 0)


_configured_store: TokenStore | None = None
_default_memory_store = InMemoryTokenStore()


def configure_token_store(store: TokenStore | None) -> None:
    global _configured_store
    _configured_store = store


def active_token_store() -> TokenStore:
    if _configured_store is not None:
        return _configured_store
    db_url = os.environ.get("DATABASE_URL", "").strip()
    if db_url:
        return PostgresTokenStore(db_url)
    return _default_memory_store


def reset_token_store() -> None:
    global _configured_store, _default_memory_store
    _configured_store = None
    _default_memory_store = InMemoryTokenStore()


def issue_caller_token(
    caller_id: str,
    *,
    subject: str | None = None,
    scopes: tuple[str, ...] = ("read",),
    role: Role = "user",
    status: AccountStatus = "active",
    store: TokenStore | None = None,
) -> IssuedTokenPair:
    """Issue a real hashed OAuth bearer token pair for a verified caller."""
    target = store or active_token_store()
    return target.issue_token_pair(
        client_id="orrery-direct",
        caller_id=caller_id,
        subject=subject or caller_id,
        scopes=scopes,
        role=role,
        status=status,
    )


def _bearer_from_request(request: Any) -> str | None:
    if request is None:
        return None
    raw = request.headers.get("Authorization") or request.headers.get("authorization")
    if not raw:
        return None
    parts = raw.strip().split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def authenticate_request(
    request: Any,
    *,
    token_store: TokenStore | None = None,
) -> Actor | None:
    """Verify Authorization: Bearer <token>; ignores spoofable X-Orrery-Caller."""
    bearer = _bearer_from_request(request)
    if not bearer:
        return None
    store = token_store or active_token_store()
    return store.verify_access_token(bearer)
