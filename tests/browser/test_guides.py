"""Visit the public guides and verify the receipt from a local World Time call."""

from __future__ import annotations

import json
import re
import secrets

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host

pytestmark = [pytest.mark.browser, pytest.mark.issue(603)]


@pytest.fixture(scope="module")
def guide_browser():
    if not _browser_enabled():
        pytest.skip("set ORRERY_BROWSER_ACCEPTANCE=1 after installing Playwright Chromium")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("ORRERY_WORLD_TIME_PRIVATE_KEY", secrets.token_hex(32))
        with _local_host() as base_url, sync_playwright() as engine:
            browser = engine.chromium.launch(headless=True)
            try:
                yield base_url, browser
            finally:
                browser.close()


@pytest.mark.parametrize(("width", "scripts"), [(320, False), (1440, True)])
def test_guides_navigation_and_layout(guide_browser, width: int, scripts: bool) -> None:
    base_url, browser = guide_browser
    context = browser.new_context(
        viewport={"width": width, "height": 900}, java_script_enabled=scripts,
    )
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"),
            lambda route: route.abort(),
        )
        page = context.new_page()
        main = page.get_by_role("main")
        primary = page.get_by_role("navigation", name="Primary")
        assert page.goto(f"{base_url}/product").ok
        expect(main.get_by_role("link", name="Browse Stars")).to_be_in_viewport()
        example = main.locator('a[href="/star/orrery/world-time"]')
        example.focus()
        expect(example).to_be_focused()
        example.press("Enter")
        expect(page).to_have_url(f"{base_url}/star/orrery/world-time")
        page.go_back()
        expect(page).to_have_url(f"{base_url}/product")
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")
        expect(primary.locator("summary")).to_have_text("Overview")

        primary.locator("summary").press("Enter")
        primary.get_by_role("link", name="How it works").press("Enter")
        expect(page).to_have_url(f"{base_url}/how-it-works")
        expect(primary.locator("summary")).to_have_text("How it works")
        expect(main.get_by_role("link", name="Find World Time in Gaze")).to_be_in_viewport()
        request = main.get_by_text("See the World Time MCP request")
        request.press("Enter")
        expect(main.locator("#call pre")).to_be_visible()
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")

        assert page.goto(f"{base_url}/for-harnesses").ok
        expect(primary.locator("summary")).to_have_text("For harnesses")
        expect(main.get_by_role("link", name="Connect your agent")).to_be_in_viewport()
        expect(main.get_by_role("heading", name="What to store")).to_be_visible()
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")
        main.get_by_role("link", name="See the listing instructions").press("Enter")
        expect(page).to_have_url(f"{base_url}/connect#get-listed")
        expect(main.locator("#get-listed")).to_be_visible()
        expect(main.locator("#get-listed")).to_contain_text("index_ping")
        page.go_back()
        expect(page).to_have_url(f"{base_url}/for-harnesses")
        expect(primary.locator("summary")).to_have_text("For harnesses")
    finally:
        context.close()


def test_guides_world_time_receipt(guide_browser) -> None:
    base_url, browser = guide_browser
    context = browser.new_context(viewport={"width": 390, "height": 844})
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"),
            lambda route: route.abort(),
        )
        page = context.new_page()
        main = page.get_by_role("main")
        assert page.goto(f"{base_url}/how-it-works").ok
        main.get_by_role("link", name="Find World Time in Gaze").click()
        expect(page).to_have_url(re.compile(r"/gaze\?intent="))
        expect(main.locator('a[href="/star/orrery/world-time"]').first).to_be_visible()
        page.go_back()
        main.get_by_role("link", name="Resolve World Time").click()
        expect(main.locator("[data-resolve-matched]")).to_contain_text("orrery/world-time")

        called = page.request.post(
            base_url + "/stars/world-time/mcp",
            headers={"mcp-protocol-version": "2025-06-18"},
            data={
                "jsonrpc": "2.0",
                "id": 603,
                "method": "tools/call",
                "params": {"name": "answer", "arguments": {}},
            },
        )
        assert called.ok
        payload = json.loads(called.json()["result"]["content"][0]["text"])
        assert "2026-08-09" in json.dumps(payload)
        page.go_back()
        main.get_by_role("link", name="Check a receipt").click()
        expect(page).to_have_url(f"{base_url}/receipts")
        main.get_by_label("Envelope JSON").fill(json.dumps(payload["envelope_wire"]))
        main.get_by_role("button", name="Check signature").press("Enter")
        expect(main.locator("[data-receipt-status]")).to_have_attribute("data-state", "verified")
    finally:
        context.close()
