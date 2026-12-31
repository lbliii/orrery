"""Verify the shared topbar on both rendering layouts."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from tests.browser.test_plume_navigation import projects_browser as projects_browser

pytestmark = [pytest.mark.browser, pytest.mark.issue(592)]


@pytest.mark.parametrize("width", [320, 390, 768, 1360])
@pytest.mark.parametrize("path", ["/", "/constellations"])
def test_topbar_sticks_and_disclosure_fits(projects_browser, width: int, path: str) -> None:
    base_url, browser = projects_browser
    context = browser.new_context(viewport={"width": width, "height": 680}, reduced_motion="reduce")
    context.route(re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort())
    try:
        page = context.new_page()
        assert page.goto(f"{base_url}{path}", wait_until="domcontentloaded").ok
        topbar = page.get_by_role("banner")
        primary = topbar.get_by_role("navigation", name="Primary")
        for label in ["Stars", "Projects", "Gaze", "Resolve", "Connect"]:
            expect(primary.get_by_role("link", name=label, exact=True)).to_be_in_viewport()
        trigger = primary.locator("summary")
        expect(trigger).to_contain_text("More" if path == "/" else "Constellations")

        trigger.focus()
        page.keyboard.press("Enter")
        first = primary.get_by_role("link", name="Overview")
        page.keyboard.press("Tab")
        expect(first).to_be_focused()
        if path == "/constellations":
            current = primary.get_by_role("link", name="Constellations")
            expect(current).to_have_attribute("aria-current", "page")
        panel = primary.locator(".nav-dropdown-panel")
        expect(panel).to_be_in_viewport(ratio=1)

        page.keyboard.press("Escape")
        expect(first).to_be_hidden()
        expect(trigger).to_be_focused()
        trigger.click()
        topbar.get_by_role("link", name="Orrery").focus()
        expect(first).to_be_hidden()
        trigger.click()
        page.get_by_role("main").click(position={"x": 5, "y": 10})
        expect(first).to_be_hidden()

        page.evaluate("window.scrollTo(0, 350)")
        assert page.evaluate("window.scrollY") > 0
        assert topbar.bounding_box()["y"] == pytest.approx(0, abs=1)
        assert topbar.evaluate("element => element.scrollWidth <= element.clientWidth")
    finally:
        context.close()
