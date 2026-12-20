"""Run the public route journey in Chromium against source or a local runtime image."""

import os
import re
from contextlib import nullcontext
from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host

pytestmark = [pytest.mark.browser, pytest.mark.issue(561)]
DETAIL = "/star/orrery/world-time"


@pytest.fixture(scope="module")
def parity_browser():
    if not _browser_enabled():
        pytest.skip("set ORRERY_BROWSER_ACCEPTANCE=1 after installing Playwright Chromium")
    image_url = os.environ.get("ORRERY_ROUTE_PARITY_URL")
    if image_url:
        url = urlsplit(image_url)
        if (
            url.scheme != "http" or url.hostname not in {"127.0.0.1", "::1", "localhost"}
            or url.username or url.password or url.path not in {"", "/"}
            or url.query or url.fragment
        ):
            pytest.fail("ORRERY_ROUTE_PARITY_URL must be a loopback HTTP origin")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("CHIRP_MANAGED_ASSETS", "bundle")
        host = nullcontext(image_url.rstrip("/")) if image_url else _local_host()
        with host as origin, sync_playwright() as engine:
            browser = engine.chromium.launch(headless=True)
            try:
                yield origin, browser
            finally:
                browser.close()


def local_page(context, origin):
    context.route(
        "**/*",
        lambda route: route.continue_() if route.request.url.startswith(origin + "/")
        else route.abort(),
    )
    return context.new_page()


def test_native_journey_through_both_layouts_and_reader_recovery(parity_browser):
    origin, browser = parity_browser
    with browser.new_context(
        viewport={"width": 320, "height": 800}, java_script_enabled=False, reduced_motion="reduce"
    ) as context:
        page = local_page(context, origin)
        assert page.goto(f"{origin}/").ok
        main = page.get_by_role("main")
        primary = page.get_by_role("navigation", name="Primary")
        primary.locator("summary").press("Enter")
        primary.get_by_role("link", name="Overview").press("Enter")
        expect(page).to_have_url(f"{origin}/product")
        expect(main.get_by_role("heading", level=1)).to_have_text("Find a tool your agent can call")
        main.get_by_role("link", name="Follow a World Time call").click()
        expect(page).to_have_url(f"{origin}/how-it-works")
        page.go_back(wait_until="domcontentloaded")
        expect(primary.get_by_role("link", name="Overview", include_hidden=True)).to_have_attribute(
            "aria-current", "page"
        )
        primary.locator("summary").press("Enter")
        primary.get_by_role("link", name="For harnesses").click()
        expect(page).to_have_url(f"{origin}/for-harnesses")

        footer = page.get_by_role("navigation", name="Legal and contact")
        for label, path in (
            ("Security", "/security"), ("Privacy", "/privacy"),
            ("Terms", "/terms"), ("Contact", "/contact"),
        ):
            footer.get_by_role("link", name=label, exact=True).click()
            expect(page).to_have_url(f"{origin}{path}")
            expect(main.get_by_role("heading", level=1)).to_be_visible()
        main.locator('a[href="/trust/allowlist"]').click()
        expect(page).to_have_url(f"{origin}/trust/allowlist")

        missing = page.goto(f"{origin}/star/example/outdated-link")
        assert missing is not None and missing.status == 404
        expect(main.get_by_role("heading", name="Page not found")).to_be_visible()
        main.get_by_role("link", name="Browse Stars").press("Enter")
        expect(page).to_have_url(f"{origin}/stars")
        expect(page.get_by_role("searchbox", name="Search Stars")).to_be_visible()


def test_enhanced_navigation_back_and_catalog_return_links(parity_browser):
    origin, browser = parity_browser
    with browser.new_context(reduced_motion="reduce") as context:
        page = local_page(context, origin)
        assert page.goto(f"{origin}/", wait_until="domcontentloaded").ok
        page.wait_for_function("() => Boolean(window.htmx)")
        primary = page.get_by_role("navigation", name="Primary")
        with page.expect_response(
            lambda response: response.url == f"{origin}/projects"
            and response.request.headers.get("hx-request") == "true"
        ) as navigation:
            primary.get_by_role("link", name="Projects", exact=True).click()
        assert navigation.value.ok
        expect(primary.get_by_role("link", name="Projects", exact=True)).to_have_attribute(
            "aria-current", "page"
        )
        page.go_back(wait_until="domcontentloaded")
        expect(page).to_have_url(f"{origin}/")
        expect(page.get_by_role("heading", level=1)).to_contain_text("Find a skill")

        main = page.get_by_role("main")
        primary.get_by_role("link", name="Stars", exact=True).click()
        expect(page).to_have_url(f"{origin}/stars")
        search = main.get_by_role("searchbox", name="Search Stars")
        search.fill("world-time")
        search.press("Enter")
        map_link = main.get_by_role("link", name="Map", exact=True)
        expect(map_link).to_have_attribute("href", re.compile(r"[?&]q=world-time(?:&|$)"))
        map_link.click()
        expect(main.get_by_role("heading", name="Project sky")).to_be_visible()
        # The map adds the selected Star to the current history entry after load.
        page.wait_for_url(re.compile(r"[?&]selected=orrery%2Fworld-time(?:&|$)"))
        map_url = page.url
        main.locator("[data-sky-open]", has_text="Open Star").click()
        expect(page).to_have_url(f"{origin}{DETAIL}")
        expect(main.get_by_role("link", name="All Stars")).to_have_attribute("href", "/stars")
        expect(primary.get_by_role("link", name="Stars", exact=True)).to_have_attribute(
            "aria-current", "location"
        )
        page.go_back(wait_until="domcontentloaded")
        expect(page).to_have_url(map_url)
        main.get_by_role("link", name="List", exact=True).click()
        expect(search).to_have_value("world-time")
        expect(main.locator(f'a[href="{DETAIL}"]')).to_be_visible()
