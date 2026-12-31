"""Recover from reader misses over HTTP with a keyboard and scripts disabled."""

import re

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host

pytestmark = [pytest.mark.browser, pytest.mark.issue(617)]


@pytest.fixture(scope="module")
def reader_browser():
    if not _browser_enabled():
        pytest.skip("Set ORRERY_BROWSER_ACCEPTANCE=1 with Playwright Chromium installed")
    with (
        _local_host() as origin,
        sync_playwright() as engine,
        engine.chromium.launch(headless=True) as browser,
    ):
        yield origin, browser


@pytest.mark.parametrize("width", [320, 1440], ids=["mobile", "desktop"])
def test_recovery_links_work_without_scripts(reader_browser, width):
    origin, browser = reader_browser
    with browser.new_context(
        viewport={"width": width, "height": 900},
        java_script_enabled=False,
        reduced_motion="reduce",
    ) as context:
        external = re.compile(rf"^(?!{re.escape(origin)}/)https?://")
        context.route(external, lambda route: route.abort())
        page = context.new_page()

        for path, label, destination in (
            ("/star/example/stale-star", "Browse Stars", "/stars"),
            ("/projects/stale-project", "Find a project", "/projects"),
        ):
            response = page.goto(f"{origin}{path}", wait_until="load")
            assert response.status == 404
            assert response.headers["content-type"].startswith("text/html")
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
            assert response.headers["cache-control"] == "no-store"

            main = page.get_by_role("main")
            expect(main.get_by_role("heading", level=1, name="Page not found")).to_be_visible()
            expect(page.get_by_role("navigation", name="Primary")).to_be_visible()
            expect(main.locator(".reader-error-planet use").first).to_have_attribute(
                "href", "#planet-bands"
            )
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")

            page.keyboard.press("Tab")
            expect(page.get_by_role("link", name="Skip to main content")).to_be_focused()
            page.keyboard.press("Enter")
            expect(main).to_be_focused()
            page.keyboard.press("Tab")
            if destination == "/projects":
                page.keyboard.press("Tab")
            link = main.get_by_role("link", name=label)
            expect(link).to_be_focused()
            assert link.evaluate("el => getComputedStyle(el).outlineStyle") == "solid"
            with page.expect_navigation() as navigation:
                page.keyboard.press("Enter")
            assert navigation.value.ok
            expect(page).to_have_url(f"{origin}{destination}")
