"""PostgreSQL-backed maintainer accounts and opaque browser sessions."""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

import psycopg

from projects.credentials import PostgresPasskeys
from projects.identity import GitHubIdentity

SESSION_COOKIE = "__Host-orrery-session"
_SESSION_FIELDS = "subject, method, authenticated_at, expires_at"
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


def new_browser_token() -> str:
    return secrets.token_urlsafe(32)


def browser_token_digest(token: str | None) -> bytes | None:
    if token is None or not _TOKEN.fullmatch(token):
        return None
    return hashlib.sha256(token.encode("ascii")).digest()


def secure_cookie(name: str, value: str, max_age: int) -> str:
    """Format a host-only cookie for an internally generated browser token."""
    if value and browser_token_digest(value) is None:
        raise ValueError("Invalid browser token")
    return f"{name}={value}; Path=/; Max-Age={max_age}; Secure; HttpOnly; SameSite=Lax"


class RecentGitHubRequired(PermissionError):
    """Credential management requires a current, recent GitHub session."""


class UnknownMaintainer(PermissionError):
    """A passkey session requires an established GitHub account."""


@dataclass(frozen=True, slots=True)
class Session:
    identity: GitHubIdentity
    method: Literal["github", "passkey"]
    authenticated_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class IssuedSession:
    token: str = field(repr=False)
    session: Session

    def cookie_header(self) -> str:
        lifetime = self.session.expires_at - self.session.authenticated_at
        return secure_cookie(SESSION_COOKIE, self.token, int(lifetime.total_seconds()))


class PostgresSessions:
    def __init__(
        self,
        database_url: str,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        lifetime: timedelta = timedelta(hours=12),
        github_freshness: timedelta = timedelta(minutes=10),
    ) -> None:
        if lifetime < timedelta(seconds=1) or not timedelta(0) < github_freshness <= lifetime:
            raise ValueError("Invalid session lifetime or GitHub freshness window")
        self._database_url = database_url
        self._clock = clock
        self._lifetime = lifetime
        self._github_freshness = github_freshness

    def initialize(self) -> None:
        with psycopg.connect(self._database_url) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS maintainer_github_accounts (
                    subject TEXT PRIMARY KEY CHECK (subject ~ '^[1-9][0-9]*$')
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS maintainer_sessions (
                    token_digest BYTEA PRIMARY KEY CHECK (octet_length(token_digest) = 32),
                    subject TEXT NOT NULL REFERENCES maintainer_github_accounts (subject),
                    method TEXT NOT NULL CHECK (method IN ('github', 'passkey')),
                    authenticated_at TIMESTAMPTZ NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL CHECK (expires_at > authenticated_at),
                    revoked_at TIMESTAMPTZ
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS maintainer_sessions_expiry
                ON maintainer_sessions (expires_at)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS maintainer_active_passkey_sessions
                ON maintainer_sessions (subject) WHERE method = 'passkey' AND revoked_at IS NULL
            """)

    def issue_github(
        self, identity: GitHubIdentity, *, previous_token: str | None = None
    ) -> IssuedSession:
        """Establish an account after verifying a new GitHub authorization."""
        return self._issue(identity, "github", previous_token)

    def issue_passkey(
        self,
        identity: GitHubIdentity,
        *,
        previous_token: str | None = None,
        credential_id: bytes | None = None,
    ) -> IssuedSession:
        """Issue a session after verifying a passkey for an established account."""
        return self._issue(identity, "passkey", previous_token, credential_id)

    def _issue(
        self,
        identity: GitHubIdentity,
        method: Literal["github", "passkey"],
        previous_token: str | None,
        credential_id: bytes | None = None,
    ) -> IssuedSession:
        now = self._clock()
        session = Session(identity, method, now, now + self._lifetime)
        token = new_browser_token()
        try:
            with psycopg.connect(self._database_url) as conn:
                if method == "github":
                    conn.execute(
                        "INSERT INTO maintainer_github_accounts VALUES (%s) ON CONFLICT DO NOTHING",
                        (identity.subject,),
                    )
                else:
                    self._lock_account(conn, identity.subject)
                    if credential_id is not None and not conn.execute(
                        """SELECT 1 FROM project_passkey_credentials
                           WHERE credential_id = %s AND github_subject = %s
                             AND revoked_at IS NULL""",
                        (credential_id, identity.subject),
                    ).fetchone():
                        raise UnknownMaintainer("Passkey is no longer active")
                self._revoke(conn, previous_token, now)
                conn.execute(
                    """INSERT INTO maintainer_sessions
                       (token_digest, subject, method, authenticated_at, expires_at)
                       VALUES (%s, %s, %s, %s, %s)""",
                    (
                        browser_token_digest(token),
                        identity.subject,
                        method,
                        now,
                        session.expires_at,
                    ),
                )
        except psycopg.errors.ForeignKeyViolation:
            raise UnknownMaintainer("Maintainer account could not be found") from None
        return IssuedSession(token, session)

    def authenticate(self, token: str | None) -> Session | None:
        with psycopg.connect(self._database_url) as conn:
            return self._authenticate(conn, token, self._clock())

    @staticmethod
    def _authenticate(
        conn: psycopg.Connection, token: str | None, now: datetime, *, lock: bool = False
    ) -> Session | None:
        digest = browser_token_digest(token)
        if digest is None:
            return None
        locking = "FOR UPDATE" if lock else ""
        row = conn.execute(
            f"""SELECT {_SESSION_FIELDS} FROM maintainer_sessions
                WHERE token_digest = %s AND revoked_at IS NULL AND expires_at > %s
                {locking}""",
            (digest, now),
        ).fetchone()
        if row is None:
            return None
        subject, method, authenticated_at, expires_at = row
        return Session(GitHubIdentity(subject), method, authenticated_at, expires_at)

    def require_recent_github(self, token: str | None) -> Session:
        with psycopg.connect(self._database_url) as conn:
            now = self._clock()
            return self._require_recent_github(self._authenticate(conn, token, now), now)

    def _require_recent_github(self, session: Session | None, now: datetime) -> Session:
        if (
            session is None
            or session.method != "github"
            or not timedelta(0) <= now - session.authenticated_at < self._github_freshness
        ):
            raise RecentGitHubRequired("A new GitHub sign-in is required")
        return session

    def revoke_passkey_sessions(self, github_token: str | None) -> None:
        """Invalidate the current account's existing passkey sessions during recovery."""
        self._recover(github_token, credential_id=None)

    def recover_lost_passkey(self, github_token: str | None, credential_id: bytes) -> bool:
        """Revoke a lost credential and its account's passkey sessions atomically."""
        return self._recover(github_token, credential_id=credential_id)

    def _recover(self, github_token: str | None, *, credential_id: bytes | None) -> bool:
        with psycopg.connect(self._database_url) as conn:
            now = self._clock()
            current = self._require_recent_github(self._authenticate(conn, github_token, now), now)
            subject = current.identity.subject
            self._lock_account(conn, subject)
            # Recheck after waiting for any issuance, logout, or session rotation.
            now = self._clock()
            self._require_recent_github(self._authenticate(conn, github_token, now, lock=True), now)
            if credential_id is not None and not PostgresPasskeys.revoke_in_transaction(
                conn, subject, credential_id
            ):
                return False
            conn.execute(
                """UPDATE maintainer_sessions SET revoked_at = %s
                   WHERE subject = %s AND method = 'passkey' AND revoked_at IS NULL""",
                (now, subject),
            )
            return True

    @staticmethod
    def _lock_account(conn: psycopg.Connection, subject: str) -> None:
        # NO KEY UPDATE serializes issuance/recovery without blocking foreign-key inserts.
        if not conn.execute(
            "SELECT 1 FROM maintainer_github_accounts WHERE subject = %s FOR NO KEY UPDATE",
            (subject,),
        ).fetchone():
            raise UnknownMaintainer("Maintainer account could not be found")

    def revoke(self, token: str | None) -> None:
        with psycopg.connect(self._database_url) as conn:
            self._revoke(conn, token, self._clock())

    @staticmethod
    def _revoke(conn: psycopg.Connection, token: str | None, now: datetime) -> None:
        digest = browser_token_digest(token)
        if digest is not None:
            conn.execute(
                """UPDATE maintainer_sessions SET revoked_at = %s
                   WHERE token_digest = %s AND revoked_at IS NULL""",
                (now, digest),
            )

    def logout(self, token: str | None) -> str:
        """Revoke the presented session and return the clearing Set-Cookie value."""
        self.revoke(token)
        return secure_cookie(SESSION_COOKIE, "", 0)

    def prune_expired(self) -> None:
        with psycopg.connect(self._database_url) as conn:
            conn.execute("DELETE FROM maintainer_sessions WHERE expires_at <= %s", (self._clock(),))
