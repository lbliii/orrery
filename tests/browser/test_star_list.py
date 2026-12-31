"""Scripted and plain-form journeys through a 1,200-record local catalog."""

import os
import re
import socket
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.browser.test_public_artifact_delivery import ROOT, _browser_enabled
from tests.test_star_list import LATE

pytestmark = [pytest.mark.browser, pytest.mark.issue(556)]


@pytest.fixture(scope="module")
def catalog_browser():
    if not _browser_enabled():
        pytest.skip("Set ORRERY_BROWSER_ACCEPTANCE=1 with Playwright Chromium installed")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    launch = (
        "from app import app; "
        "from tests.test_star_list import seed_star_list; "
        "app.on_startup(seed_star_list); app.run()"
    )
    env = {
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
    process = subprocess.Popen([sys.executable, "-c", launch], cwd=ROOT, env=env)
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


@pytest.mark.parametrize("scripts", [False, True], ids=["native", "enhanced"])
def test_keyboard_search_scope_pagination_and_return_from_detail(catalog_browser, scripts):
    origin, browser = catalog_browser
    with browser.new_context(
        viewport={"width": 320, "height": 900},
        java_script_enabled=scripts,
        reduced_motion="reduce",
    ) as context:
        context.route(
            re.compile(rf"^(?!{re.escape(origin)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        page.set_default_timeout(5000)
        assert page.goto(f"{origin}/stars").ok
        main = page.get_by_role("main")
        search = main.get_by_role("searchbox", name="Search Stars")
        rows = main.locator("[data-star-row]")
        count = main.locator("[data-result-count]")
        late = main.locator(f'a[href="{LATE}"]')
        expect(rows).to_have_count(60)
        expect(count).to_have_text("900 Stars")
        expect(late).to_have_count(0)
        expect(search).to_be_in_viewport()
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")

        search.focus()
        search.fill("late sky")
        if not scripts:
            search.press("Enter")
        expect(late).to_be_visible()
        expect(rows).to_have_count(1)
        expect(count).to_have_text("1 Star")
        if scripts:
            expect(search).to_be_focused()
        page.go_back()
        expect(count).to_have_text("900 Stars")
        expect(search).to_have_value("")

        search.fill("observation")
        project = main.get_by_label("Project", exact=True)
        if scripts:
            project.focus()
        project.select_option("atlas")
        sort = main.get_by_label("Sort by")
        sort.select_option("skill")
        main.get_by_text("Filters", exact=True).press("Enter")
        family = main.get_by_role("checkbox", name="Document processing")
        family.press("Space")
        if not scripts:
            main.get_by_role("button", name="Apply filters").press("Enter")
        else:
            expect(family).to_be_focused()
        expect(main.get_by_role("heading", name="Browse Stars in atlas")).to_be_visible()
        expect(page).to_have_url(re.compile(r"family=document_processing"))
        next_page = main.get_by_role("link", name="Next")
        href = next_page.get_attribute("href")
        assert parse_qs(urlsplit(href).query) == {
            "project": ["atlas"],
            "q": ["observation"],
            "sort": ["skill"],
            "family": ["document_processing"],
            "page": ["2"],
        }
        next_page.press("Enter")
        expect(page).to_have_url(f"{origin}{href}")
        expect(search).to_have_value("observation")
        expect(project).to_have_value("atlas")
        expect(sort).to_have_value("skill")
        expect(family).to_be_checked()

        selected = rows.first
        destination = selected.get_attribute("href")
        selected.press("Enter")
        expect(page).to_have_url(f"{origin}{destination}")
        expect(main.get_by_role("heading", name=destination.removeprefix("/star/"))).to_be_visible()
        page.go_back()
        expect(page).to_have_url(f"{origin}{href}")
        expect(search).to_have_value("observation")
        expect(family).to_be_checked()
        expect(selected).to_have_attribute("href", destination)
        if scripts:
            expect(selected).to_be_focused()


def test_rapid_search_and_unknown_project_never_show_out_of_scope_results(catalog_browser):
    origin, browser = catalog_browser
    with browser.new_context(reduced_motion="reduce") as context:
        context.route(
            re.compile(rf"^(?!{re.escape(origin)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        page.set_default_timeout(5000)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        page.add_init_script("""
            const originalFetch = window.fetch;
            window.fetch = async (url, options) => {
              const delayed = new URL(url).searchParams.get("q") === "observe-001";
              if (!delayed) return await originalFetch(url, options);
              const response = await originalFetch(url, { headers: options.headers });
              await new Promise(resolve => {
                window.releaseEarlierSearch = resolve;
                document.documentElement.setAttribute("data-delayed-search", "");
              });
              return response;
            };
        """)
        assert page.goto(f"{origin}/stars").ok
        main = page.get_by_role("main")
        search = main.get_by_role("searchbox", name="Search Stars")
        count = main.locator("[data-result-count]")
        rows = main.locator("[data-star-row]")
        search.focus()
        search.fill("observe-001")
        expect(page.locator("html")).to_have_attribute("data-delayed-search", "")
        search.fill("late sky")
        expect(count).to_have_text("1 Star")
        page.evaluate("""
            async () => {
                window.releaseEarlierSearch();
                await new Promise(requestAnimationFrame);
            }
        """)
        expect(rows).to_have_count(1)
        expect(rows.first).to_have_attribute("href", LATE)
        expect(search).to_be_focused()
        search.fill("no such Star")
        expect(count).to_have_text("0 Stars")
        expect(main.locator("[data-star-empty]")).to_be_visible()
        page.go_back()
        expect(page).to_have_url(f"{origin}/stars")
        expect(search).to_have_value("")
        expect(count).to_have_text("900 Stars")

        assert page.goto(f"{origin}/stars?project=private-sample").ok
        search.fill("late sky")
        expect(page).to_have_url(re.compile(r"project=private-sample"))
        expect(page).to_have_url(re.compile(r"q=late\+sky"))
        expect(rows).to_have_count(0)
        expect(count).to_have_text("0 Stars")
        main.get_by_role("link", name="Browse all Stars").click()
        expect(rows.first).to_have_attribute("href", LATE)
        assert not errors
