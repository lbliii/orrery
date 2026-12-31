"""End-to-end OAuth 2.1 flow: registration through GitHub sign-in, consent, tokens."""

import base64
import hashlib
import json
import re
import secrets
from http.cookies import SimpleCookie
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from chirp.testing import TestClient

from projects.oauth import AUTHORIZE_URL, GitHubOAuth
from projects.signin import CALLBACK, _https_transport
from tests.test_project_identity import database_url as database_url
from tests.test_project_signin import configure_signin, fake_github_init

ORIGIN = "https://sky.example"
SUBJECT = "248715"
REDIRECT = "http://127.0.0.1:41234/callback"


@pytest.fixture
def oauth_env(monkeypatch, database_url):
    for key, value in configure_signin(database_url, ORIGIN).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(GitHubOAuth, "__init__", fake_github_init)
    monkeypatch.setenv("ORRERY_PUBLIC_ORIGIN", ORIGIN)
    with _https_transport.set(True):
        yield


class Browser:
    def __init__(self, client):
        self.client = client
        self.cookies = SimpleCookie()

    def headers(self, **extra):
        return {
            "Host": urlsplit(ORIGIN).netloc,
            "Cookie": "; ".join(f"{n}={c.value}" for n, c in self.cookies.items()),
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

    async def get(self, path, **extra):
        return self.accept(await self.client.get(path, headers=self.headers(**extra)))

    async def post(self, path, data=None, **extra):
        return self.accept(
            await self.client.post(path, headers=self.headers(**extra), data=data or {})
        )


def _pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge.rstrip(b"=").decode()


async def _register(client):
    reg = await client.post(
        "/oauth/register",
        json={"client_name": "Codex", "redirect_uris": ["http://127.0.0.1/callback"]},
    )
    assert reg.status == 201
    return json.loads(reg.text)["client_id"]


def _authorize_path(client_id, challenge, **extra):
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
        "resource": ORIGIN + "/mcp",
        **extra,
    }
    return "/oauth/authorize?" + urlencode(params)


async def _github_sign_in(browser, start):
    assert start.status == 303
    location = urlsplit(start.header("Location"))
    assert location.geturl().startswith(AUTHORIZE_URL + "?")
    state = parse_qs(location.query)["state"][0]
    return await browser.get(f"{CALLBACK}?state={state}&code=fake-code")


@pytest.mark.issue(659)
async def test_discovery_metadata_advertises_authorize_and_resource(example_app):
    async with TestClient(example_app) as client:
        meta = json.loads((await client.get("/.well-known/oauth-authorization-server")).text)
        assert meta["authorization_endpoint"].endswith("/oauth/authorize")
        assert meta["code_challenge_methods_supported"] == ["S256"]
        for path in (
            "/.well-known/oauth-protected-resource",
            "/.well-known/oauth-protected-resource/mcp",
        ):
            resource = json.loads((await client.get(path)).text)
            assert resource["resource"].endswith("/mcp")
            assert len(resource["authorization_servers"]) == 1


@pytest.mark.issue(659)
async def test_full_oauth_flow_with_github_signin(oauth_env, example_app):
    async with TestClient(example_app) as client:
        browser = Browser(client)
        client_id = await _register(client)
        verifier, challenge = _pkce()

        consent = await browser.get(_authorize_path(client_id, challenge))
        assert consent.status == 200
        assert "Codex" in consent.text
        assert "Sign in with GitHub" in consent.text
        txn = re.search(r'name="txn" value="([^"]+)"', consent.text).group(1)

        start = await browser.post(
            "/oauth/authorize",
            {"txn": txn, "decision": "signin"},
            Origin=ORIGIN,
        )
        back = await _github_sign_in(browser, start)
        assert back.status == 303
        assert back.header("Location") == "/oauth/consent"

        resumed = await browser.get("/oauth/consent")
        assert resumed.status == 200
        assert "Allow access" in resumed.text
        assert f"github:{SUBJECT}" in resumed.text

        approved = await browser.post(
            "/oauth/authorize",
            {"txn": txn, "decision": "approve"},
            Origin=ORIGIN,
        )
        assert approved.status == 303
        target = urlsplit(approved.header("Location"))
        assert target.netloc == "127.0.0.1:41234"
        query = parse_qs(target.query)
        assert query["state"] == ["xyz"]
        assert query["iss"] == [ORIGIN]
        code = query["code"][0]

        token = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "code": code,
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
        )
        assert token.status == 200, token.text
        pair = json.loads(token.text)
        assert pair["token_type"] == "Bearer"

        created = await client.post(
            "/api/namespaces",
            json={"id": "team-tools", "caller_allowlist": [f"github:{SUBJECT}"]},
        )
        assert created.status == 201
        allowed = await client.get(
            "/api/resolve?name=team-tools/demo",
            headers={"Authorization": f"Bearer {pair['access_token']}"},
        )
        assert allowed.status == 200
        denied = await client.get("/api/resolve?name=team-tools/demo")
        assert denied.status == 403

        refreshed = await client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "refresh_token": pair["refresh_token"],
                "client_id": client_id,
            },
        )
        assert refreshed.status == 200, refreshed.text
        new_pair = json.loads(refreshed.text)
        assert new_pair["access_token"] != pair["access_token"]
        still = await client.get(
            "/api/resolve?name=team-tools/demo",
            headers={"Authorization": f"Bearer {new_pair['access_token']}"},
        )
        assert still.status == 200

        revoked = await client.post("/oauth/revoke", data={"token": new_pair["refresh_token"]})
        assert revoked.status == 200
        after = await client.get(
            "/api/resolve?name=team-tools/demo",
            headers={"Authorization": f"Bearer {new_pair['access_token']}"},
        )
        assert after.status == 403


@pytest.mark.issue(659)
async def test_consent_rejects_other_browser_and_denial_returns_error(oauth_env, example_app):
    async with TestClient(example_app) as client:
        owner = Browser(client)
        other = Browser(client)
        client_id = await _register(client)
        _, challenge = _pkce()
        consent = await owner.get(_authorize_path(client_id, challenge))
        txn = re.search(r'name="txn" value="([^"]+)"', consent.text).group(1)

        stolen = await other.post(
            "/oauth/authorize", {"txn": txn, "decision": "approve"}, Origin=ORIGIN
        )
        assert stolen.status == 403

        bad_redirect = await owner.get(
            _authorize_path(client_id, challenge, redirect_uri="https://evil.example/cb")
        )
        assert bad_redirect.status == 400

        denied = await owner.post(
            "/oauth/authorize", {"txn": txn, "decision": "deny"}, Origin=ORIGIN
        )
        assert denied.status == 303
        assert parse_qs(urlsplit(denied.header("Location")).query)["error"] == ["access_denied"]


@pytest.mark.issue(659)
async def test_namespace_page_explains_granting_access(example_app):
    async with TestClient(example_app) as client:
        page = await client.get("/namespaces")
        assert page.status == 200
        assert "Grant a caller access" in page.text
        assert "github:12345678" in page.text
