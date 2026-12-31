"""GitHub OAuth web flow for maintainer sign-in."""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.client import HTTPException
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import psycopg

from projects.identity import GitHubIdentity
from projects.sessions import (
    IssuedSession,
    PostgresSessions,
    browser_token_digest,
    new_browser_token,
    secure_cookie,
)

AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
TOKEN_URL = "https://github.com/login/oauth/access_token"
USER_URL = "https://api.github.com/user"
OAUTH_COOKIE = "__Host-orrery-github-oauth"
_BEARER = re.compile(r"[A-Za-z0-9._~+/-]+=*")


class GitHubSignInError(ValueError):
    """A sanitized OAuth error safe to present to the browser."""


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _send(request: Request) -> bytes:
    with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=10) as response:
        return response.read(65537)


@dataclass(frozen=True, slots=True)
class Authorization:
    location: str = field(repr=False)
    cookie_header: str = field(repr=False)


class GitHubOAuth:
    def __init__(
        self,
        database_url: str,
        sessions: PostgresSessions,
        *,
        client_id: str,
        client_secret: str,
        callback_url: str,
        transport: Callable[[Request], bytes] = _send,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        lifetime: timedelta = timedelta(minutes=5),
    ) -> None:
        callback = urlsplit(callback_url)
        if (
            not callback_url.startswith("https://")
            or not callback.hostname
            or not callback.path.startswith("/")
            or callback.username is not None
            or callback.password is not None
            or any(char in callback_url for char in "?#\\")
            or any(char.isspace() or ord(char) < 32 for char in callback_url)
        ):
            raise ValueError("GitHub callback must be an explicit HTTPS URL")
        if not client_id or not client_secret or lifetime < timedelta(seconds=1):
            raise ValueError("Invalid OAuth client configuration or transaction lifetime")
        self._database_url = database_url
        self._sessions = sessions
        self._client_id = client_id
        self._client_secret = client_secret
        self._callback_url = callback_url
        self._transport = transport
        self._clock = clock
        self._lifetime = lifetime

    def initialize(self) -> None:
        with psycopg.connect(self._database_url) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS maintainer_github_oauth_transactions (
                    state_digest BYTEA PRIMARY KEY CHECK (octet_length(state_digest) = 32),
                    browser_digest BYTEA NOT NULL CHECK (octet_length(browser_digest) = 32),
                    verifier TEXT NOT NULL,
                    expires_at TIMESTAMPTZ NOT NULL
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS maintainer_github_oauth_expiry
                ON maintainer_github_oauth_transactions (expires_at)
            """)

    def begin(self) -> Authorization:
        state = new_browser_token()
        browser = new_browser_token()
        verifier = new_browser_token()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        parameters = {
            "client_id": self._client_id,
            "redirect_uri": self._callback_url,
            "scope": "",
            "state": state,
            "code_challenge": challenge.rstrip(b"=").decode("ascii"),
            "code_challenge_method": "S256",
        }
        now = self._clock()
        with psycopg.connect(self._database_url) as conn:
            conn.execute(
                "DELETE FROM maintainer_github_oauth_transactions WHERE expires_at <= %s",
                (now,),
            )
            conn.execute(
                """INSERT INTO maintainer_github_oauth_transactions
                   (state_digest, browser_digest, verifier, expires_at) VALUES (%s, %s, %s, %s)""",
                (
                    browser_token_digest(state),
                    browser_token_digest(browser),
                    verifier,
                    now + self._lifetime,
                ),
            )
        return Authorization(
            f"{AUTHORIZE_URL}?{urlencode(parameters)}",
            secure_cookie(OAUTH_COOKIE, browser, int(self._lifetime.total_seconds())),
        )

    @staticmethod
    def clear_cookie_header() -> str:
        return secure_cookie(OAUTH_COOKIE, "", 0)

    def complete(
        self,
        *,
        state: str | None,
        browser_token: str | None,
        code: str | None,
        error: str | None = None,
        previous_token: str | None = None,
    ) -> IssuedSession:
        verifier = self._consume(state, browser_token)
        if error is not None or not code or len(code) > 1024:
            raise GitHubSignInError("GitHub authorization was denied or incomplete")

        identity = self._fetch_identity(code, verifier)
        return self._sessions.issue_github(identity, previous_token=previous_token)

    def _consume(self, state: str | None, browser_token: str | None) -> str:
        state_digest = browser_token_digest(state)
        browser_digest = browser_token_digest(browser_token)
        if state_digest is None or browser_digest is None:
            raise GitHubSignInError("GitHub sign-in transaction is invalid or expired")
        with psycopg.connect(self._database_url) as conn:
            row = conn.execute(
                """DELETE FROM maintainer_github_oauth_transactions
                   WHERE state_digest = %s AND browser_digest = %s AND expires_at > %s
                   RETURNING verifier""",
                (state_digest, browser_digest, self._clock()),
            ).fetchone()
        if row is None:
            raise GitHubSignInError("GitHub sign-in transaction is invalid or expired")
        return row[0]

    def _fetch_identity(self, code: str, verifier: str) -> GitHubIdentity:
        token_data = self._json(
            Request(
                TOKEN_URL,
                data=urlencode(
                    {
                        "client_id": self._client_id,
                        "client_secret": self._client_secret,
                        "redirect_uri": self._callback_url,
                        "code": code,
                        "code_verifier": verifier,
                    }
                ).encode("ascii"),
                headers={"Accept": "application/json", "User-Agent": "Orrery"},
            )
        )
        token = token_data.get("access_token")
        token_type = token_data.get("token_type")
        if (
            "error" in token_data
            or token_data.get("scope") != ""
            or not isinstance(token_type, str)
            or token_type.lower() != "bearer"
            or not isinstance(token, str)
            or len(token) > 4096
            or not _BEARER.fullmatch(token)
        ):
            raise GitHubSignInError("GitHub returned an invalid or scoped access token")

        user = self._json(
            Request(
                USER_URL,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Authorization": f"Bearer {token}",
                    "User-Agent": "Orrery",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        )
        subject = user.get("id")
        if type(subject) is not int or subject <= 0:
            raise GitHubSignInError("GitHub returned an invalid user identity")
        return GitHubIdentity(str(subject))

    def _json(self, request: Request) -> dict:
        try:
            body = self._transport(request)
            if len(body) > 65536:
                raise ValueError("Response too large")
            payload = json.loads(body)
        except OSError, HTTPException, ValueError, RecursionError:
            raise GitHubSignInError("GitHub sign-in request failed") from None
        if not isinstance(payload, dict):
            raise GitHubSignInError("GitHub returned an invalid sign-in response")
        return payload
