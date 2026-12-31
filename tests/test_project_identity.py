"""Acceptance coverage for maintainer GitHub sign-in (#572)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from projects.identity import GitHubIdentity
from projects.oauth import (
    AUTHORIZE_URL,
    OAUTH_COOKIE,
    TOKEN_URL,
    USER_URL,
    GitHubOAuth,
    GitHubSignInError,
)
from projects.sessions import (
    SESSION_COOKIE,
    PostgresSessions,
    RecentGitHubRequired,
    UnknownMaintainer,
)

pytestmark = pytest.mark.issue(572)
CALLBACK_URL = "https://orrery.example/maintainers/github/callback"
TOKEN = {"access_token": "fake-bearer", "token_type": "bearer", "scope": ""}


@pytest.fixture
def database_url():
    dsn = os.environ.get("ORRERY_TEST_IDENTITY_POSTGRES")
    if not dsn:
        pytest.skip("Set ORRERY_TEST_IDENTITY_POSTGRES to a disposable PostgreSQL socket DSN")
    params = conninfo_to_dict(dsn)
    if (
        not params.get("host", "").startswith("/")
        or params.get("hostaddr")
        or params.get("service")
    ):
        pytest.fail("The identity tests require a local PostgreSQL Unix socket")
    schema_name = f"identity_test_{uuid.uuid4().hex}"
    schema = sql.Identifier(schema_name)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            yield make_conninfo(dsn, options=f"-csearch_path={schema_name}")
        finally:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


class Harness:
    def __init__(self, database_url):
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.responses = []
        self.requests = []
        self.sessions = PostgresSessions(database_url, clock=lambda: self.now)
        self.oauth = GitHubOAuth(
            database_url,
            self.sessions,
            client_id="fake-client",
            client_secret="fake-secret",
            callback_url=CALLBACK_URL,
            transport=self.send,
            clock=lambda: self.now,
        )
        self.sessions.initialize()
        self.oauth.initialize()

    def send(self, request):
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        if isinstance(response, bytes):
            return response
        return json.dumps(response).encode("utf-8")

    def begin(self):
        authorization = self.oauth.begin()
        params = parse_qs(urlsplit(authorization.location).query, keep_blank_values=True)
        browser = SimpleCookie(authorization.cookie_header)[OAUTH_COOKIE].value
        return params["state"][0], browser

    def complete(self, state, browser, **kwargs):
        return self.oauth.complete(state=state, browser_token=browser, code="fake-code", **kwargs)

    def sign_in(self, *, login="old-handle", previous_token=None):
        self.responses.extend([TOKEN, {"id": 12345, "login": login}])
        return self.complete(*self.begin(), previous_token=previous_token)


@pytest.fixture
def harness(database_url):
    return Harness(database_url)


@pytest.mark.parametrize("subject", ["0", "001", "-1", " 1", "\u0661", "1\n", 123, True])
def test_identity_requires_canonical_subject(subject):
    with pytest.raises(ValueError, match="canonical"):
        GitHubIdentity(subject)


@pytest.mark.parametrize(
    "callback",
    [
        "http://orrery.example/callback",
        "https://orrery.example",
        "https://orrery.example/callback?query",
        "https://user@orrery.example/callback",
        "https://orrery.example/callback#fragment",
    ],
)
def test_callback_requires_explicit_https_url(callback):
    with pytest.raises(ValueError, match="explicit HTTPS"):
        GitHubOAuth(
            "",
            PostgresSessions(""),
            client_id="fake-client",
            client_secret="fake-secret",
            callback_url=callback,
        )


def test_oauth_provider_binding_and_cookie_policy(harness, database_url):
    authorization = harness.oauth.begin()
    redirect, query = authorization.location.split("?", 1)
    parameters = parse_qs(query, keep_blank_values=True)
    cookie = SimpleCookie(authorization.cookie_header)[OAUTH_COOKIE]
    assert redirect == AUTHORIZE_URL
    assert parameters["scope"] == [""]
    assert parameters["redirect_uri"] == [CALLBACK_URL]
    assert parameters["code_challenge_method"] == ["S256"]
    assert cookie["max-age"] == "300"
    assert cookie["path"] == "/"
    assert cookie["samesite"] == "Lax"
    assert cookie["secure"] and cookie["httponly"] and not cookie["domain"]
    assert parameters["state"][0] not in authorization.cookie_header
    assert "fake-secret" not in authorization.location

    harness.responses.extend([TOKEN, {"id": 12345, "login": "alice", "email": "a@example.com"}])
    issued = harness.complete(parameters["state"][0], cookie.value)
    token_request, user_request = harness.requests
    assert (token_request.get_method(), token_request.full_url) == ("POST", TOKEN_URL)
    assert (user_request.get_method(), user_request.full_url) == ("GET", USER_URL)
    data = parse_qs(token_request.data.decode("ascii"))
    assert data["redirect_uri"] == [CALLBACK_URL]
    assert data["code"] == ["fake-code"]
    verifier = data["code_verifier"][0]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
    assert parameters["code_challenge"] == [challenge.rstrip(b"=").decode("ascii")]
    assert user_request.get_header("Authorization") == "Bearer fake-bearer"
    assert issued.session.identity == GitHubIdentity("12345")
    assert issued.session.identity.issuer == "https://github.com"
    assert (
        PostgresSessions(database_url, clock=lambda: harness.now).authenticate(issued.token)
        == issued.session
    )
    session_cookie = SimpleCookie(issued.cookie_header())[SESSION_COOKIE]
    assert session_cookie.value == issued.token
    assert session_cookie["path"] == "/"
    assert session_cookie["samesite"] == "Lax"
    assert session_cookie["secure"] and session_cookie["httponly"] and not session_cookie["domain"]
    assert issued.token not in repr(issued)
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT token_digest FROM maintainer_sessions").fetchone() == (
            hashlib.sha256(issued.token.encode("ascii")).digest(),
        )
        assert conn.execute(
            "SELECT COUNT(*) FROM maintainer_github_oauth_transactions"
        ).fetchone() == (0,)


def test_browser_binding_denial_expiry_and_replay(harness):
    state, browser = harness.begin()
    other_state, other_browser = harness.begin()
    for wrong_state, wrong_browser in ((other_state, browser), (state, other_browser)):
        with pytest.raises(GitHubSignInError, match="invalid or expired"):
            harness.complete(wrong_state, wrong_browser)
    with pytest.raises(GitHubSignInError, match="denied or incomplete"):
        harness.oauth.complete(state=state, browser_token=browser, code=None, error="access_denied")
    with pytest.raises(GitHubSignInError, match="invalid or expired"):
        harness.complete(state, browser)
    harness.now += timedelta(minutes=5)
    with pytest.raises(GitHubSignInError, match="invalid or expired"):
        harness.complete(other_state, other_browser)
    assert not harness.requests


@pytest.mark.parametrize(
    "response",
    [
        OSError("fake-secret"),
        b"invalid JSON",
        {"error": "bad_verification_code", "error_description": "fake-secret"},
        {"access_token": "fake-bearer", "token_type": "bearer", "scope": "repo"},
        {"access_token": "fake-bearer", "token_type": "bearer"},
        {"access_token": "fake-bearer", "token_type": "unknown", "scope": ""},
        {"access_token": "fake\nbearer", "token_type": "bearer", "scope": ""},
    ],
)
def test_token_failures_never_fetch_user_and_consume_transaction(harness, response):
    harness.responses.append(response)
    state, browser = harness.begin()
    with pytest.raises(GitHubSignInError) as error:
        harness.complete(state, browser)
    assert "fake-secret" not in str(error.value)
    with pytest.raises(GitHubSignInError, match="invalid or expired"):
        harness.complete(state, browser)
    assert [request.full_url for request in harness.requests] == [TOKEN_URL]


@pytest.mark.parametrize("provider_id", [None, "42", True, -42, 0, 42.0])
def test_provider_identity_requires_positive_integer(harness, provider_id):
    harness.responses.extend([TOKEN, {"id": provider_id, "login": "octocat"}])
    with pytest.raises(GitHubSignInError, match="invalid user identity"):
        harness.complete(*harness.begin())


def test_only_one_concurrent_callback_can_exchange(harness):
    state, browser = harness.begin()
    harness.responses.extend([TOKEN, {"id": 12345}])

    def attempt():
        try:
            return harness.complete(state, browser)
        except GitHubSignInError:
            return None

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.submit(attempt), executor.submit(attempt)
        assert sum(attempt.result() is not None for attempt in (first, second)) == 1
    assert [request.full_url for request in harness.requests] == [TOKEN_URL, USER_URL]


def test_account_rename_rotation_logout_and_recovery(harness, database_url):
    original = harness.sign_in()
    renamed = harness.sign_in(login="new-handle", previous_token=original.token)
    assert original.session.identity == renamed.session.identity
    assert original.token != renamed.token
    assert harness.sessions.authenticate(original.token) is None
    assert harness.sessions.require_recent_github(renamed.token) == renamed.session
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT subject FROM maintainer_github_accounts").fetchall() == [
            ("12345",),
        ]

    passkey = harness.sessions.issue_passkey(renamed.session.identity, previous_token=renamed.token)
    assert harness.sessions.authenticate(renamed.token) is None
    assert harness.sessions.authenticate(passkey.token) == passkey.session
    with pytest.raises(RecentGitHubRequired):
        harness.sessions.require_recent_github(passkey.token)

    recovery = harness.sign_in(previous_token=passkey.token)
    assert harness.sessions.authenticate(passkey.token) is None
    assert harness.sessions.require_recent_github(recovery.token) == recovery.session
    harness.now += timedelta(minutes=10)
    with pytest.raises(RecentGitHubRequired):
        harness.sessions.require_recent_github(recovery.token)
    assert harness.sessions.authenticate(recovery.token) is not None

    clearing = SimpleCookie(harness.sessions.logout(recovery.token))[SESSION_COOKIE]
    assert clearing.value == "" and clearing["max-age"] == "0"
    assert harness.sessions.authenticate(recovery.token) is None
    with pytest.raises(RecentGitHubRequired):
        harness.sessions.require_recent_github(recovery.token)
    harness.sessions.revoke(recovery.token)

    last = harness.sign_in()
    harness.now += timedelta(hours=12)
    assert harness.sessions.authenticate(last.token) is None
    harness.sessions.prune_expired()
    with psycopg.connect(database_url) as conn:
        assert conn.execute("SELECT COUNT(*) FROM maintainer_sessions").fetchone() == (0,)


def test_passkey_cannot_create_account_or_revoke_other_session_on_failure(harness):
    session = harness.sign_in()
    with pytest.raises(UnknownMaintainer):
        harness.sessions.issue_passkey(GitHubIdentity("999"), previous_token=session.token)
    assert harness.sessions.authenticate(session.token) == session.session


def test_lost_device_recovery_revokes_only_own_passkey_sessions(harness):
    github = harness.sign_in()
    identity = github.session.identity
    lost = [harness.sessions.issue_passkey(identity) for _ in range(2)]
    other_github = harness.sessions.issue_github(GitHubIdentity("12346"))
    other_passkey = harness.sessions.issue_passkey(other_github.session.identity)
    with pytest.raises(RecentGitHubRequired):
        harness.sessions.revoke_passkey_sessions(lost[0].token)

    harness.now += timedelta(minutes=10)
    with pytest.raises(RecentGitHubRequired):
        harness.sessions.revoke_passkey_sessions(github.token)
    assert harness.sessions.authenticate(lost[0].token) is not None

    current = harness.sign_in(previous_token=github.token)
    harness.sessions.revoke_passkey_sessions(current.token)
    assert all(harness.sessions.authenticate(session.token) is None for session in lost)
    assert harness.sessions.require_recent_github(current.token) == current.session
    assert harness.sessions.authenticate(other_passkey.token) == other_passkey.session
