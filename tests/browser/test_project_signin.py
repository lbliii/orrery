"""Exercise the Plume account page with a real browser and a fake OAuth provider."""

import json
import os
import re
import socket
import ssl
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import urlopen

import pytest
from playwright.sync_api import expect, sync_playwright

from projects.oauth import AUTHORIZE_URL
from projects.sessions import SESSION_COOKIE, PostgresSessions
from projects.signin import ACCOUNT, CALLBACK
from tests.browser.test_public_artifact_delivery import _browser_enabled
from tests.conftest import ROOT
from tests.test_project_identity import database_url as database_url
from tests.test_project_signin import SUBJECT, configure_signin

pytestmark = [pytest.mark.issue(574), pytest.mark.browser]


@contextmanager
def account_host(database: str, *, passkeys: bool = True, launch_setup: str = ""):
    """Serve the real app over loopback TLS with a fake server-side OAuth transport."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"https://localhost:{port}"
    with TemporaryDirectory(prefix="orrery-account-browser-") as directory:
        cert, key, log = (Path(directory) / name for name in ("cert.pem", "key.pem", "server.log"))
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-out",
                str(cert),
                "-keyout",
                str(key),
            ],
            capture_output=True,
            check=True,
        )
        env = {
            **os.environ,
            **configure_signin(database, origin),
            "ORRERY_PROJECT_PASSKEYS": "1" if passkeys else "0",
            "ORRERY_PROJECT_SIGNIN_TLS_CERTFILE": str(cert),
            "ORRERY_PROJECT_SIGNIN_TLS_KEYFILE": str(key),
            "CHIRP_ENV": "development",
            "CHIRP_DEBUG": "0",
            "CHIRP_SECRET_KEY": "account-browser-test-only-secret",
            "CHIRP_MANAGED_ASSETS": "bundle",
            "CHIRP_HOST": "127.0.0.1",
            "CHIRP_PORT": str(port),
            "WEB_CONCURRENCY": "1",
            "CHIRP_LOG_FORMAT": "json",
            "ORRERY_SKIP_PUBLISH": "1",
            "ORRERY_ARTIFACT_BACKEND": "memory",
            "ORRERY_WORLD_TIME_JSON": json.dumps({"dateTime": "2026-08-09T12:00:00"}),
        }
        launch = (
            "import runpy; "
            "from tests.test_project_signin import GitHubOAuth, fake_github_init; "
            "GitHubOAuth.__init__ = fake_github_init; "
            f"{launch_setup}"
            "runpy.run_path('app.py', run_name='__main__')"
        )
        with log.open("wb") as output:
            process = subprocess.Popen(
                [sys.executable, "-c", launch], env=env, cwd=ROOT, stdout=output, stderr=output
            )
            try:
                ssl_context = ssl._create_unverified_context()
                for _ in range(100):
                    if process.poll() is not None:
                        break
                    try:
                        with urlopen(f"{origin}/health", timeout=0.25, context=ssl_context):
                            break
                    except OSError:
                        time.sleep(0.1)
                else:
                    raise RuntimeError("Account test host did not become healthy")
                if process.poll() is not None:
                    raise RuntimeError(f"Account test host exited:\n{log.read_text()[-6000:]}")
                yield origin
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                assert "code=fake-code" not in log.read_text()


def fake_browser_provider(context, origin: str) -> None:
    """Intercept authorization in the browser, and block all other off-site requests."""
    context.route(re.compile(rf"^(?!{re.escape(origin)}/)https?://"), lambda route: route.abort())

    def authorize(route):
        response = route.fetch(max_redirects=0)
        assert response.status == 303
        outbound = response.headers["location"]
        assert outbound.startswith(f"{AUTHORIZE_URL}?")
        params = parse_qs(urlsplit(outbound).query)
        assert params["redirect_uri"] == [f"{origin}{CALLBACK}"]
        query = urlencode({"code": "fake-code", "state": params["state"][0]})
        route.fulfill(
            response=response,
            headers={**response.headers, "Location": f"{origin}{CALLBACK}?{query}"},
        )

    context.route(f"{origin}{ACCOUNT}/github", authorize)


def launch_account_browser(engine):
    return engine.chromium.launch(
        headless=True,
        args=["--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE localhost"],
    )


@pytest.fixture
def account_browser(database_url):
    if not _browser_enabled():
        pytest.skip("set ORRERY_BROWSER_ACCEPTANCE=1 after installing Playwright Chromium")
    with account_host(database_url) as origin, sync_playwright() as engine:
        browser = launch_account_browser(engine)
        try:
            yield origin, browser
        finally:
            browser.close()


def test_account_works_without_scripts_with_keyboard_on_mobile(account_browser):
    origin, browser = account_browser
    context = browser.new_context(
        viewport={"width": 320, "height": 780},
        java_script_enabled=False,
        ignore_https_errors=True,
        reduced_motion="reduce",
    )
    try:
        fake_browser_provider(context, origin)
        page = context.new_page()
        assert page.goto(f"{origin}/projects").ok
        link = page.get_by_role("link", name="Maintainer account")
        link.focus()
        page.keyboard.press("Enter")
        expect(page).to_have_url(f"{origin}{ACCOUNT}")
        expect(page.get_by_role("button", name="Use a passkey")).to_have_count(0)
        assert page.locator(".shell").evaluate(
            "element => element.scrollWidth <= element.clientWidth"
        )
        github = page.get_by_role("button", name="Continue with GitHub")
        github.focus()
        expect(github).to_be_focused()
        page.keyboard.press("Enter")
        expect(page.get_by_role("heading", name=f"GitHub account {SUBJECT}")).to_be_visible()
        expect(page.get_by_text("No passkeys added.")).to_be_visible()
        assert page.locator(".shell").evaluate(
            "element => element.scrollWidth <= element.clientWidth"
        )
        sign_out = page.get_by_role("button", name="Sign out")
        sign_out.focus()
        page.keyboard.press("Enter")
        expect(github).to_be_visible()
    finally:
        context.close()


def test_virtual_authenticator_enrollment_return_removal_and_recovery(
    account_browser, database_url
):
    origin, browser = account_browser
    context = browser.new_context(ignore_https_errors=True, reduced_motion="reduce")
    try:
        fake_browser_provider(context, origin)
        page = context.new_page()
        devtools = context.new_cdp_session(page)
        devtools.send("WebAuthn.enable")

        def new_authenticator():
            return devtools.send(
                "WebAuthn.addVirtualAuthenticator",
                {
                    "options": {
                        "protocol": "ctap2",
                        "transport": "internal",
                        "hasResidentKey": True,
                        "hasUserVerification": True,
                        "isUserVerified": True,
                        "automaticPresenceSimulation": True,
                    },
                },
            )

        virtual = new_authenticator()
        page.goto(f"{origin}{ACCOUNT}")
        github = page.get_by_role("button", name="Continue with GitHub")
        github.click()
        expect(page.get_by_role("heading", name=f"GitHub account {SUBJECT}")).to_be_visible()
        add = page.get_by_role("button", name="Add a passkey")
        add.click()
        expect(page.get_by_text("Passkey added.", exact=True)).to_be_visible()
        assert len(devtools.send("WebAuthn.getCredentials", virtual)["credentials"]) == 1

        page.get_by_role("button", name="Sign out").click()
        expect(github).to_be_visible()
        use = page.get_by_role("button", name="Use a passkey")
        use.click()
        expect(page.get_by_text("Signed in with a passkey")).to_be_visible()
        token = next(
            cookie["value"] for cookie in context.cookies() if cookie["name"] == SESSION_COOKIE
        )
        expect(page.get_by_role("button", name="Remove passkey", exact=False)).to_have_count(0)

        with browser.new_context(ignore_https_errors=True) as recovery:
            fake_browser_provider(recovery, origin)
            recovery_page = recovery.new_page()
            recovery_page.goto(f"{origin}{ACCOUNT}")
            recovery_page.get_by_role("button", name="Continue with GitHub").click()
            recovery_page.locator("summary", has_text="Manage passkey").click()
            recovery_page.get_by_role("button", name="Report lost passkey", exact=False).click()
            expect(recovery_page.get_by_text("No passkeys added.")).to_be_visible()
            assert PostgresSessions(database_url).authenticate(token) is None

            recovery_page.close()
        page.reload()
        expect(github).to_be_visible()
        github.click()
        devtools.send("WebAuthn.removeVirtualAuthenticator", virtual)
        new_authenticator()
        add.click()
        expect(page.get_by_text("Passkey added.", exact=True)).to_be_visible()
        page.locator("summary", has_text="Manage passkey").click()
        page.get_by_role("button", name="Remove passkey", exact=False).click()
        expect(page.get_by_text("No passkeys added.")).to_be_visible()
    finally:
        context.close()


def test_cancellation_keeps_github_available(account_browser):
    origin, browser = account_browser
    context = browser.new_context(ignore_https_errors=True)
    try:
        fake_browser_provider(context, origin)
        page = context.new_page()
        page.add_init_script("""
            navigator.credentials.get = async () => {
                throw new DOMException("Dismissed", "NotAllowedError");
            };
        """)
        page.goto(f"{origin}{ACCOUNT}")
        use = page.get_by_role("button", name="Use a passkey")
        use.click()
        expect(page.get_by_text("Passkey request cancelled.")).to_be_visible()
        expect(use).to_be_enabled()
        page.get_by_role("button", name="Continue with GitHub").click()
        expect(page.get_by_text("Signed in with GitHub")).to_be_visible()
    finally:
        context.close()
