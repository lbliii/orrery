"""Exercise Plume and the shared navigation in a local Chromium."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host

DETAIL = "/star/orrery/world-time"
pytestmark = [pytest.mark.browser, pytest.mark.issue(551)]


@pytest.fixture(scope="module")
def projects_browser():
    if not _browser_enabled():
        pytest.skip("set ORRERY_BROWSER_ACCEPTANCE=1 after installing Playwright Chromium")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("CHIRP_MANAGED_ASSETS", "bundle")
        with _local_host() as base_url, sync_playwright() as engine:
            browser = engine.chromium.launch(headless=True)
            try:
                yield base_url, browser
            finally:
                browser.close()


@pytest.mark.parametrize("width", [320, 390, 768, 1360])
@pytest.mark.parametrize("javascript", [False, True])
def test_projects_directory_navigation(projects_browser, width: int, javascript: bool) -> None:
    base_url, browser = projects_browser
    context = browser.new_context(
        viewport={"width": width, "height": 900},
        java_script_enabled=javascript,
        reduced_motion="reduce",
    )
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        assert page.goto(f"{base_url}/projects", wait_until="domcontentloaded").ok
        project_nav = page.get_by_role("navigation", name="Primary")
        trigger = project_nav.locator("summary")
        expect(trigger).to_contain_text("More")
        assert page.locator(".shell").evaluate(
            "element => element.scrollWidth <= element.clientWidth"
        )

        trigger.focus()
        page.keyboard.press("Space")
        current = project_nav.get_by_role("link", name="Projects", exact=True)
        expect(current).to_have_attribute("aria-current", "page")
        expect(current).to_be_in_viewport()
        page.keyboard.press("Tab")
        first = project_nav.get_by_role("link", name="Overview")
        expect(first).to_be_focused()
        if javascript:
            page.keyboard.press("Escape")
            expect(trigger).to_be_focused()
            expect(first).to_be_hidden()

        directory = page.get_by_role("main")
        more = directory.locator(".project-more summary")
        more.focus()
        page.keyboard.press("Enter")
        extra = directory.locator(".project-star-list a").first
        expect(extra).to_be_visible()
        assert page.locator(".shell").evaluate(
            "element => element.scrollWidth <= element.clientWidth"
        )

        featured = directory.get_by_role("link", name="world-time", exact=False)
        expect(featured).to_have_attribute("href", DETAIL)
        featured.focus()
        with page.expect_request(f"{base_url}{DETAIL}") as star_request:
            page.keyboard.press("Enter")
        assert star_request.value.is_navigation_request()
        expect(page).to_have_url(f"{base_url}{DETAIL}")
        detail_heading = directory.get_by_role("heading", name="orrery/world-time", exact=True)
        expect(detail_heading).to_be_visible()
        expect(project_nav.get_by_role("link", name="Stars", exact=True)).to_have_attribute(
            "aria-current", "location"
        )
        page.go_back(wait_until="domcontentloaded")
        expect(page).to_have_url(f"{base_url}/projects")
        expect(directory.get_by_role("heading", name="Projects", exact=True)).to_be_visible()
        expect(trigger).to_contain_text("More")
    finally:
        context.close()


def test_star_navigation_does_not_start_a_document_transition(projects_browser) -> None:
    base_url, browser = projects_browser
    context = browser.new_context(reduced_motion="no-preference")
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        assert page.goto(f"{base_url}/projects", wait_until="load").ok
        page.evaluate("""() => {
            window.addEventListener('pageswap', event => {
                sessionStorage.setItem('star-transition', String(Boolean(event.viewTransition)));
            }, { once: true });
        }""")
        page.locator(f'main a[href="{DETAIL}"]').click()
        expect(page).to_have_url(f"{base_url}{DETAIL}")
        assert page.evaluate("() => sessionStorage.getItem('star-transition')") == "false"
    finally:
        context.close()


def test_plume_slot_navigation_refreshes_the_primary_nav(projects_browser) -> None:
    base_url, browser = projects_browser
    context = browser.new_context(reduced_motion="reduce")
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        assert page.goto(f"{base_url}/stars", wait_until="domcontentloaded").ok
        primary = page.get_by_role("navigation", name="Primary")
        trigger = primary.locator("summary")
        primary.get_by_role("link", name="Projects", exact=True).click()
        expect(page).to_have_url(f"{base_url}/projects")

        page.wait_for_function("() => Boolean(window.htmx)")
        original_shell = page.locator(".shell").element_handle()
        assert original_shell is not None
        trigger.click()
        with page.expect_response(
            lambda response: response.url == f"{base_url}/projects"
            and response.request.headers.get("hx-request") == "true"
        ) as navigation:
            primary.get_by_role("link", name="Projects", exact=True).click()
        assert navigation.value.ok
        assert 'id="plume-nav-0" hx-swap-oob="true"' in navigation.value.text()
        expect(primary.locator("details")).not_to_have_attribute("open", "")
        expect(trigger).to_contain_text("More")
        assert original_shell.evaluate("element => element === document.querySelector('.shell')")
        expect(primary.get_by_role("link", name="Projects", exact=True)).to_have_attribute(
            "aria-current", "page"
        )
    finally:
        context.close()


def test_long_secondary_label_fits_at_320_pixels(projects_browser) -> None:
    base_url, browser = projects_browser
    context = browser.new_context(
        viewport={"width": 320, "height": 900}, java_script_enabled=False
    )
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        assert page.goto(f"{base_url}/constellations", wait_until="load").ok
        header = page.get_by_role("banner")
        trigger = header.locator("summary")
        expect(trigger).to_contain_text("Constellations")
        expect(header.get_by_role("link", name="Connect")).to_be_in_viewport()
        assert header.evaluate("element => element.scrollWidth <= element.clientWidth")
        trigger.click()
        overview = header.get_by_role("link", name="Overview")
        expect(overview).to_be_in_viewport(ratio=1)
        overview.click()
        expect(page).to_have_url(f"{base_url}/product")
        expect(trigger).to_contain_text("Overview")
        page.go_back(wait_until="domcontentloaded")
        expect(trigger).to_contain_text("Constellations")
    finally:
        context.close()
