"""Maintainer sign-in acceptance at the public HTTP boundary."""

import json
import re
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlsplit

import pytest
from chirp.testing import TestClient
from webauthn.helpers import bytes_to_base64url

from projects.identity import GitHubIdentity
from projects.oauth import AUTHORIZE_URL, OAUTH_COOKIE, TOKEN_URL, USER_URL, GitHubOAuth
from projects.sessions import SESSION_COOKIE, PostgresSessions, UnknownMaintainer
from projects.signin import ACCOUNT, CALLBACK, _access_log_allowed, _https_transport
from tests.test_project_identity import database_url as database_url
from tests.test_project_passkeys import VirtualAuthenticator

pytestmark = pytest.mark.issue(574)
ORIGIN = "https://sky.example"
SUBJECT = "248715"
BROWSER_COOKIE = "__Host-orrery-browser"


def fake_github(request) -> bytes:
    if request.full_url == TOKEN_URL:
        fields = parse_qs(request.data.decode("ascii"))
        assert fields["code"] == ["fake-code"]
        assert fields["code_verifier"]
        return json.dumps(
            {"access_token": "fake-token", "token_type": "bearer", "scope": ""}
        ).encode()
    assert request.full_url == USER_URL
    assert request.headers["Authorization"] == "Bearer fake-token"
    return json.dumps({"id": int(SUBJECT), "login": "fake-maintainer"}).encode()


def configure_signin(database: str, origin: str) -> dict[str, str]:
    return {
        "ORRERY_PROJECT_SIGNIN": "1",
        "ORRERY_PROJECT_PASSKEYS": "1",
        "ORRERY_PROJECT_SIGNIN_POSTGRES": database,
        "ORRERY_PROJECT_SIGNIN_ORIGIN": origin,
        "ORRERY_PROJECT_GITHUB_CLIENT_ID": "fake-client",
        "ORRERY_PROJECT_GITHUB_CLIENT_SECRET": "fake-test-secret",
    }


@pytest.fixture
def signin_env(monkeypatch, database_url):
    for key, value in configure_signin(database_url, ORIGIN).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(GitHubOAuth, "__init__", fake_github_init)
    with _https_transport.set(True):
        yield


original_github_init = GitHubOAuth.__init__


def fake_github_init(self, *args, **kwargs):
    original_github_init(self, *args, **kwargs, transport=fake_github)


@pytest.fixture
def signin_app(signin_env, example_app):
    return example_app


class Browser:
    def __init__(self, client):
        self.client = client
        self.cookies = SimpleCookie()
        self.csrf = ""

    def headers(self, **extra) -> dict[str, str]:
        return {
            "Host": urlsplit(ORIGIN).netloc,
            "Cookie": "; ".join(f"{name}={entry.value}" for name, entry in self.cookies.items()),
            **extra,
        }

    def accept(self, response):
        for key, value in response.headers:
            if key.lower() != "set-cookie":
                continue
            for name, cookie in SimpleCookie(value).items():
                if cookie["max-age"] == "0":
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = cookie.value
        return response

    async def get(self, path=ACCOUNT, **extra):
        return self.accept(await self.client.get(path, headers=self.headers(**extra)))

    async def account(self):
        response = await self.get()
        assert response.status == 200
        self.csrf = re.search(r'data-csrf="([^"]+)"', response.text).group(1)
        return response

    async def form(self, path, **data):
        return self.accept(
            await self.client.post(
                f"{ACCOUNT}/{path}",
                headers=self.headers(Origin=ORIGIN),
                data={"_csrf_token": self.csrf, **data},
            )
        )

    async def credential(self, path, body=None):
        return self.accept(
            await self.client.post(
                f"{ACCOUNT}/passkeys/{path}",
                headers=self.headers(Origin=ORIGIN, **{"X-CSRF-Token": self.csrf}),
                json=body or {},
            )
        )

    async def start_github(self):
        await self.account()
        begin = await self.form("github", next="https://evil.example", subject="1")
        assert begin.status == 400
        begin = await self.form("github")
        assert begin.status == 303
        location = urlsplit(begin.header("Location"))
        assert location.geturl().startswith(f"{AUTHORIZE_URL}?")
        values = parse_qs(location.query, keep_blank_values=True)
        assert values["redirect_uri"] == [f"{ORIGIN}{CALLBACK}"]
        assert values["scope"] == [""]
        return f"{CALLBACK}?state={values['state'][0]}&code=fake-code"

    async def github(self):
        callback = await self.start_github()
        response = await self.get(callback)
        assert response.status == 303
        assert response.header("Location") == ACCOUNT
        return await self.account()


async def test_disabled_and_wrong_host_hide_signin(example_app):
    async with TestClient(example_app) as client:
        directory = await client.get("/projects")
        assert "Maintainer account" not in directory.text
        assert (await client.get(ACCOUNT)).status == 404
        assert (await client.get(CALLBACK)).status == 404
        assert (await client.post(f"{ACCOUNT}/github")).status == 404


async def test_insecure_transport_hides_configured_signin(signin_app):
    async with TestClient(signin_app) as client:
        browser = Browser(client)
        with _https_transport.set(False):
            assert "Maintainer account" not in (await browser.get("/projects")).text
            assert (await browser.get()).status == 404
            assert (await browser.get(CALLBACK)).status == 404


async def test_oauth_session_isolation_rotation_logout_and_redirect(signin_app, database_url):
    sessions = PostgresSessions(database_url)
    async with TestClient(signin_app) as client:
        first, second = Browser(client), Browser(client)
        home = await first.get("/")
        assert 'sse-connect="/feed"' in home.text
        directory = await first.get("/projects")
        assert "Maintainer account" in directory.text
        assert "Maintainer account" not in (await first.get("/projects", Host="wrong.test")).text
        assert (await first.get(Host="wrong.test")).status == 404
        assert (await first.get(**{"HX-Request": "true"})).header("HX-Redirect") == ACCOUNT

        callback = await first.start_github()
        initial_browser = first.cookies[BROWSER_COOKIE].value
        oauth_cookie = first.cookies[OAUTH_COOKIE].value
        ambiguous = await first.get(f"{callback}&state=other")
        assert ambiguous.header("Location") == ACCOUNT
        assert not ambiguous.header("Location").endswith("fake-code")
        assert OAUTH_COOKIE not in first.cookies
        assert SESSION_COOKIE not in first.cookies

        first.cookies[OAUTH_COOKIE] = oauth_cookie
        assert (await second.get(callback)).header("Location") == ACCOUNT
        assert SESSION_COOKIE not in second.cookies
        result = await first.get(f"{callback}&next=https://evil.example&subject=1")
        assert result.header("Location") == ACCOUNT
        assert result.header("Cache-Control") == "no-store"
        assert result.header("Referrer-Policy") == "no-referrer"
        assert first.cookies[BROWSER_COOKIE].value != initial_browser
        account = await first.account()
        assert f"<span>{SUBJECT}</span>" in account.text
        assert first.cookies[SESSION_COOKIE].value
        assert "Signed in with GitHub" in account.text
        assert "Signed in with GitHub" not in (await second.account()).text

        second.cookies[OAUTH_COOKIE] = oauth_cookie
        await second.get(callback)
        assert SESSION_COOKIE not in second.cookies
        prior = first.cookies[SESSION_COOKIE].value
        await first.github()
        current = first.cookies[SESSION_COOKIE].value
        assert prior != current and sessions.authenticate(prior) is None
        csrf = first.csrf
        assert (await first.form("logout", _csrf_token="fake")).status == 403
        first.csrf = csrf
        invalid = await client.post(
            f"{ACCOUNT}/logout",
            headers=first.headers(Origin="https://evil.example"),
            data={"_csrf_token": csrf},
        )
        assert invalid.status == 403
        assert sessions.authenticate(current) is not None
        prior_browser = first.cookies[BROWSER_COOKIE].value
        assert (await first.form("logout")).header("Location") == ACCOUNT
        assert (await first.account()).status == 200
        assert first.cookies[BROWSER_COOKIE].value != prior_browser
        assert SESSION_COOKIE not in first.cookies
        assert sessions.authenticate(current) is None


async def test_limits_apply_before_parse_and_forwarded_ip_cannot_reset(signin_app):
    async with TestClient(signin_app) as client:
        browser = Browser(client)
        await browser.account()
        endpoint = f"{ACCOUNT}/passkeys/login/finish"
        headers = browser.headers(
            Origin=ORIGIN,
            **{"X-CSRF-Token": browser.csrf, "Content-Type": "application/json"},
        )
        assert (await client.post(endpoint, headers=headers, body=b"{" * 33_000)).status == 413
        assert (await client.post(endpoint, headers=headers, body=b"[" * 3000)).status == 400
        for attempt in range(13):
            result = await client.post(
                endpoint,
                headers={**headers, "X-Forwarded-For": f"192.0.2.{attempt}"},
                body=b"broken",
            )
            assert result.status == 400
        rejected = await client.post(endpoint, headers=headers, body=b"broken")
        assert rejected.status == 429
        assert rejected.header("Retry-After") == "60"


def test_access_log_excludes_account_queries():
    assert not _access_log_allowed("GET", f"{CALLBACK}?code=secret&state=secret", 303)
    assert not _access_log_allowed("GET", "/projects/%61ccount", 200)
    assert _access_log_allowed("GET", "/projects", 200)


async def test_passkey_one_use_and_atomic_recovery(signin_app, database_url):
    sessions = PostgresSessions(database_url)
    async with TestClient(signin_app) as client:
        owner, other, key_browser = Browser(client), Browser(client), Browser(client)
        await owner.github()
        await other.account()
        await key_browser.account()
        authenticator = VirtualAuthenticator()
        begin = await owner.credential("register/begin")
        assert begin.status == 200, begin.text
        registration = authenticator.register(json.loads(begin.body))
        assert (await other.credential("register/finish", registration)).status == 403
        assert (await owner.credential("register/finish", registration)).status == 200
        assert (await owner.credential("register/finish", registration)).status == 400

        begin = await key_browser.credential("login/begin")
        assert begin.status == 200
        assertion = authenticator.authenticate(json.loads(begin.body), count=1)
        assert (await other.credential("login/finish", assertion)).status == 400
        replay = Browser(client)
        for name, cookie in key_browser.cookies.items():
            replay.cookies[name] = cookie.value
        replay.csrf = key_browser.csrf
        assert (await key_browser.credential("login/finish", assertion)).status == 200
        assert (await replay.credential("login/finish", assertion)).status == 400
        assert SUBJECT in (await key_browser.account()).text
        assert "Signed in with a passkey" in (await key_browser.account()).text
        passkey_token = key_browser.cookies[SESSION_COOKIE].value
        owner_token = owner.cookies[SESSION_COOKIE].value
        credential_id = bytes_to_base64url(authenticator.credential_id)
        assert (
            await key_browser.form("passkeys/recover", credential_id=credential_id)
        ).status == 403
        recovered = await owner.form("passkeys/recover", credential_id=credential_id)
        assert recovered.header("Location") == ACCOUNT
        assert sessions.authenticate(passkey_token) is None
        assert sessions.authenticate(owner_token) is not None
        with pytest.raises(UnknownMaintainer):
            sessions.issue_passkey(
                GitHubIdentity(SUBJECT), credential_id=authenticator.credential_id
            )
        assert "No passkeys added" in (await owner.account()).text
