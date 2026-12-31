"""Exercise native links on the shared trust pages with and without scripts."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host

pytestmark = [pytest.mark.browser, pytest.mark.issue(608)]


@pytest.fixture(scope="module")
def trust_browser():
    if not _browser_enabled():
        pytest.skip("set ORRERY_BROWSER_ACCEPTANCE=1 after installing Playwright Chromium")
    with _local_host() as base_url, sync_playwright() as engine:
        browser = engine.chromium.launch(headless=True)
        try:
            yield base_url, browser
        finally:
            browser.close()


@pytest.mark.parametrize(("width", "scripts"), [(320, False), (1440, True)])
def test_trust_routes_and_keyboard_navigation(trust_browser, width, scripts) -> None:
    base_url, browser = trust_browser
    context = browser.new_context(
        viewport={"width": width, "height": 900}, java_script_enabled=scripts
    )
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        main = page.get_by_role("main")
        footer = page.get_by_role("navigation", name="Legal and contact")
        assert page.goto(f"{base_url}/").ok

        for label, path, heading in (
            ("Security", "/security", "Security"),
            ("Privacy", "/privacy", "Privacy and retention"),
            ("Terms", "/terms", "Public endpoint terms"),
            ("Contact", "/contact", "Contact"),
        ):
            link = footer.get_by_role("link", name=label, exact=True)
            link.focus()
            expect(link).to_be_focused()
            page.keyboard.press("Enter")
            expect(page).to_have_url(f"{base_url}{path}")
            expect(main.get_by_role("heading", name=heading, level=1)).to_be_visible()
            assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")

        public = main.get_by_role("link", name="Open a public issue")
        private = main.get_by_role("link", name="Report a vulnerability privately")
        public.focus()
        expect(public).to_be_focused()
        page.keyboard.press("Tab")
        expect(private).to_be_focused()
        expect(private).to_have_attribute("href", re.compile(r"/security/advisories/new$"))

        page.keyboard.press("Tab")
        network = main.get_by_role("link", name="network allowlisting guidance")
        expect(network).to_be_focused()
        page.keyboard.press("Enter")
        expect(page).to_have_url(f"{base_url}/trust/allowlist")
        expect(main.get_by_role("heading", name="Network allowlisting", level=1)).to_be_visible()
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")

        disclosure = main.get_by_role("link", name="Machine-readable security disclosure policy")
        disclosure.focus()
        expect(disclosure).to_be_focused()
        page.keyboard.press("Enter")
        expect(page).to_have_url(f"{base_url}/.well-known/security.txt")
        expect(page.get_by_text("Policy:", exact=False)).to_contain_text("/security")
        page.go_back()
        expect(page).to_have_url(f"{base_url}/trust/allowlist")
        page.go_back()
        expect(page).to_have_url(f"{base_url}/contact")
        expect(main.get_by_role("heading", name="Contact", level=1)).to_be_visible()
    finally:
        context.close()
