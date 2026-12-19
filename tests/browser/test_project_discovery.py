"""Public project discovery through the directory and scoped pages without JavaScript."""

import os
import re
import socket
import subprocess
import sys
import time
from urllib.request import urlopen

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.browser.test_public_artifact_delivery import ROOT, _browser_enabled

pytestmark = [pytest.mark.browser, pytest.mark.issue(554)]

CHIRP_PROJECT = "/projects/chirp"
CHIRP_STAR = "/star/chirp/quickstart"
KIDA_STAR = "/star/kida/quickstart"
SOURCE = "https://github.com/example-tools/chirp"


@pytest.fixture(scope="module")
def project_browser():
    if not _browser_enabled():
        pytest.skip("Set ORRERY_BROWSER_ACCEPTANCE=1 with Playwright Chromium installed")

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    launch = (
        "from app import app; "
        "from tests.test_project_discovery import seed_project_discovery; "
        "app.on_startup(seed_project_discovery); app.run()"
    )
    environment = {
        **os.environ,
        "PORT": str(port),
        "CHIRP_ENV": "development",
        "CHIRP_DEBUG": "0",
        "CHIRP_MANAGED_ASSETS": "bundle",
        "CHIRP_SECRET_KEY": "browser-acceptance-test-secret",
        "ORRERY_SKIP_PUBLISH": "1",
        "ORRERY_ARTIFACT_BACKEND": "memory",
        "ORRERY_PROJECT_SIGNIN": "0",
        "ORRERY_PROJECT_APPLICATIONS": "0",
    }
    process = subprocess.Popen([sys.executable, "-c", launch], cwd=ROOT, env=environment)
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with urlopen(f"{origin}/health", timeout=0.2) as response:
                    if response.status == 200:
                        break
            except OSError:
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Local Orrery test host did not become healthy") from None
                time.sleep(0.1)
        with sync_playwright() as engine, engine.chromium.launch(headless=True) as browser:
            yield origin, browser
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@pytest.mark.parametrize("width", [320, 1360], ids=["mobile", "desktop"])
def test_project_discovery_without_scripts(project_browser, width):
    origin, browser = project_browser
    with browser.new_context(
        viewport={"width": width, "height": 900},
        java_script_enabled=False,
        reduced_motion="reduce",
    ) as context:
        context.route(
            re.compile(rf"^(?!{re.escape(origin)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        assert page.goto(f"{origin}/projects").ok
        main = page.get_by_role("main")
        projects = page.get_by_role("navigation", name="Primary").get_by_role(
            "link", name="Projects", exact=True
        )
        expect(projects).to_have_attribute("aria-current", "page")
        chirp = main.get_by_role("region", name="chirp project", exact=True)
        expect(chirp.get_by_text("2 Stars", exact=True)).to_be_visible()
        expect(chirp.get_by_role("link", name="Source for chirp", exact=True)).to_have_attribute(
            "href", SOURCE
        )
        expect(main.locator(f'a[href="{KIDA_STAR}"]')).to_be_visible()
        expect(main.locator(f'a[href="{CHIRP_STAR}"]')).to_be_visible()
        expect(chirp.locator(".discovery-planet")).to_have_count(2)
        assert page.locator(".shell").evaluate("el => el.scrollWidth === el.clientWidth")

        project_link = chirp.get_by_role("link", name="chirp project", exact=True)
        project_link.focus()
        page.keyboard.press("Enter")
        expect(page).to_have_url(f"{origin}{CHIRP_PROJECT}")
        expect(main.get_by_role("heading", name="chirp", exact=True)).to_be_visible()
        expect(projects).to_have_attribute("aria-current", "location")
        expect(main.get_by_role("link", name="Source repository")).to_have_attribute("href", SOURCE)
        expect(main.locator(".discovery-planet")).to_have_count(2)
        expect(main.locator(f'a[href="{KIDA_STAR}"]')).to_have_count(0)
        assert page.locator(".shell").evaluate("el => el.scrollWidth === el.clientWidth")

        main.get_by_role("link", name="Browse in Stars").click()
        expect(page).to_have_url(f"{origin}/stars?project=chirp")
        expect(main.get_by_role("heading", name="Browse Stars in chirp")).to_be_visible()
        expect(main.locator(f'a[href="{CHIRP_STAR}"]')).to_be_visible()
        expect(main.locator(f'a[href="{KIDA_STAR}"]')).to_have_count(0)
        page.go_back()
        expect(page).to_have_url(f"{origin}{CHIRP_PROJECT}")

        main.get_by_role("link", name="Find in Gaze").click()
        expect(page).to_have_url(f"{origin}/gaze?node=chirp")
        expect(main.locator(f'a[href="{CHIRP_STAR}"]')).to_be_visible()
        expect(main.locator(f'a[href="{KIDA_STAR}"]')).to_have_count(0)
        page.go_back()
        expect(page).to_have_url(f"{origin}{CHIRP_PROJECT}")

        main.locator(f'a[href="{CHIRP_STAR}"]').click()
        expect(page).to_have_url(f"{origin}{CHIRP_STAR}")
        expect(main.get_by_role("heading", name="chirp/quickstart", exact=True)).to_be_visible()
        page.go_back()
        expect(page).to_have_url(f"{origin}{CHIRP_PROJECT}")
        main.get_by_role("link", name="All projects").click()
        expect(page).to_have_url(f"{origin}/projects")
        expect(chirp).to_be_visible()


def test_missing_and_disabled_project_pages(project_browser):
    origin, browser = project_browser
    with browser.new_context(java_script_enabled=False) as context:
        context.route(
            re.compile(rf"^(?!{re.escape(origin)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        assert page.goto(f"{origin}/projects").ok
        for name in ("Maintainer account", "Apply for a project"):
            expect(page.get_by_role("link", name=name)).to_have_count(0)
        main = page.get_by_role("main")
        for namespace in ("account", "apply", "review"):
            expect(
                main.get_by_role("link", name=f"{namespace} project", exact=True)
            ).to_have_attribute("href", f"/stars?project={namespace}")
        for namespace in ("unknown-project", "account", "apply", "review"):
            response = page.goto(f"{origin}/projects/{namespace}")
            assert response.status == 404


def test_gaze_keeps_the_typed_query_across_search_and_project_change(project_browser):
    origin, browser = project_browser
    with browser.new_context(reduced_motion="reduce") as context:
        context.route(
            re.compile(rf"^(?!{re.escape(origin)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        script_errors = []
        page.on("pageerror", lambda error: script_errors.append(str(error)))
        assert page.goto(f"{origin}/gaze?node=chirp").ok
        main = page.get_by_role("main")
        search = main.get_by_role("searchbox", name="Search by task")
        scope = main.get_by_role("group", name="Search in")
        kida = scope.get_by_role("link", name="kida", exact=True)
        search.fill("quickstart")
        expect(kida).to_have_attribute("href", "/gaze?node=kida&intent=quickstart")
        with page.expect_response(
            lambda response: (
                response.request.headers.get("hx-request") == "true"
                and response.url == f"{origin}/gaze?node=chirp&intent=quickstart"
            )
        ) as fragment:
            main.get_by_role("button", name="Search", exact=True).click()
        assert fragment.value.ok
        expect(search).to_have_value("quickstart")
        expect(main.locator(f'a[href="{CHIRP_STAR}"]')).to_be_visible()
        expect(main.locator('a[href="/star/chirp/router"]')).to_have_count(0)
        expect(main.locator(f'a[href="{KIDA_STAR}"]')).to_have_count(0)

        search.fill("kida quickstart")
        expect(kida).to_have_attribute("href", "/gaze?node=kida&intent=kida+quickstart")
        kida.click()
        expect(page).to_have_url(f"{origin}/gaze?node=kida&intent=kida+quickstart")
        expect(search).to_have_value("kida quickstart")
        expect(kida).to_have_attribute("aria-current", "page")
        expect(main.locator(f'a[href="{KIDA_STAR}"]')).to_be_visible()
        expect(main.locator(f'a[href="{CHIRP_STAR}"]')).to_have_count(0)
        assert not script_errors
