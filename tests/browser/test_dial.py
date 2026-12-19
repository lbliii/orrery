"""Exercise the live home dial in Chromium."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host

pytestmark = [pytest.mark.browser, pytest.mark.issue(555)]


@pytest.fixture(scope="module")
def dial_browser():
    if not _browser_enabled():
        pytest.skip("set ORRERY_BROWSER_ACCEPTANCE=1 after installing Playwright Chromium")
    with pytest.MonkeyPatch.context() as env:
        env.setenv("CHIRP_MANAGED_ASSETS", "bundle")
        # The fixture's tool-event bus is in memory for each worker process.
        env.setenv("WEB_CONCURRENCY", "1")
        with _local_host() as base_url, sync_playwright() as engine:
            browser = engine.chromium.launch(headless=True)
            try:
                yield base_url, browser
            finally:
                browser.close()


def _offline_assets(context, base_url: str) -> None:
    context.route(re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort())


@pytest.mark.parametrize("touch", [False, True])
def test_dial_previews_on_keyboard_focus_and_touch(dial_browser, touch: bool) -> None:
    base_url, browser = dial_browser
    context = browser.new_context(
        viewport={"width": 320 if touch else 1440, "height": 760 if touch else 900},
        has_touch=touch,
        reduced_motion="reduce" if touch else "no-preference",
    )
    try:
        _offline_assets(context, base_url)
        page = context.new_page()
        path_errors = []
        page.on(
            "console",
            lambda message: (
                path_errors.append(message.text) if "attribute d:" in message.text else None
            ),
        )
        assert page.goto(f"{base_url}/", wait_until="domcontentloaded").ok
        dial = page.locator("[data-star-dial]")
        expect(dial).to_have_attribute("data-dial-ready", "")
        expect(dial.locator(".dial-chart")).to_be_in_viewport()
        assert page.locator("body").evaluate("body => body.scrollWidth <= body.clientWidth")
        assert not path_errors
        expect(page.get_by_role("banner").get_by_role("link", name="Connect")).to_be_in_viewport()
        for name in ("Find tools by task", "Explore Stars"):
            expect(page.get_by_role("main").get_by_role("link", name=name)).to_be_in_viewport()
        expect(page.get_by_role("button", name="Resolve", exact=True)).to_be_in_viewport()

        first_group = dial.locator("[data-dial-group]:not([hidden])")
        assert first_group.locator("[data-dial-planet]").count() == 7
        assert (
            len(
                set(
                    first_group.locator("[data-surface]").evaluate_all(
                        "(planets) => planets.map(planet => planet.dataset.surface)"
                    )
                )
            )
            == 7
        )
        planet = dial.get_by_role("link", name="orrery/html-to-pdf", exact=True)
        if touch:
            planet.tap()
        else:
            planet.focus()
        expect(planet).to_have_attribute("aria-current", "true")
        reading = dial.locator(".dial-reading:visible")
        expect(reading.get_by_role("heading", name="orrery/html-to-pdf")).to_be_visible()
        assert reading.locator("p").inner_text()
        expect(page).to_have_url(f"{base_url}/")
        if not touch:
            page.keyboard.press("Enter")
            expect(page).to_have_url(f"{base_url}/")
            expect(reading.get_by_role("link", name="Open Star orrery/html-to-pdf")).to_be_focused()

        if touch:
            chart = dial.locator(".dial-chart")
            pointer = {"isPrimary": True, "pointerType": "touch", "pointerId": 4}
            chart.dispatch_event("pointerdown", {**pointer, "clientX": 215, "clientY": 160})
            chart.dispatch_event("pointerup", {**pointer, "clientX": 115, "clientY": 170})
        else:
            dial.get_by_role("button", name="Next Stars").click()
        expect(dial.locator("[data-dial-count]")).to_contain_text("2 / ")
        assert dial.locator('[aria-current="true"]').count() == 1
        assert dial.locator("[data-dial-group]:not([hidden]) [data-dial-planet]").count() == 7
        dial.get_by_role("button", name="Previous Stars").click()
        expect(dial.locator("[data-dial-count]")).to_contain_text("1 / ")
        if touch:
            planet.tap()
        else:
            planet.focus()
        link = reading.get_by_role("link", name="Open Star orrery/html-to-pdf")
        expect(link).to_have_attribute("href", "/star/orrery/html-to-pdf")
        with page.expect_request(f"{base_url}/star/orrery/html-to-pdf") as visit:
            link.click()
        assert visit.value.is_navigation_request()
    finally:
        context.close()


def test_dial_links_have_meaning_without_scripts(dial_browser) -> None:
    base_url, browser = dial_browser
    context = browser.new_context(
        viewport={"width": 320, "height": 740}, java_script_enabled=False, reduced_motion="reduce"
    )
    try:
        _offline_assets(context, base_url)
        page = context.new_page()
        assert page.goto(f"{base_url}/", wait_until="load").ok
        dial = page.locator("[data-star-dial]")
        expect(dial.get_by_role("button", name="Next Stars")).to_have_count(0)
        expect(dial.get_by_role("link", name="Browse all Stars by name")).to_have_attribute(
            "href", "/stars"
        )
        planet = dial.get_by_role("link", name="orrery/html-to-pdf", exact=True)
        planet.focus()
        page.keyboard.press("Enter")
        expect(dial.locator(".dial-reading:visible")).to_have_count(1)
        expect(dial.get_by_role("link", name="Open Star orrery/html-to-pdf")).to_be_visible()
        expect(page).to_have_url(re.compile(r"/#dial-reading-"))
    finally:
        context.close()


def test_dial_initializes_after_a_plume_slot_swap(dial_browser) -> None:
    base_url, browser = dial_browser
    context = browser.new_context(reduced_motion="reduce")
    try:
        _offline_assets(context, base_url)
        page = context.new_page()
        assert page.goto(f"{base_url}/projects", wait_until="domcontentloaded").ok
        page.wait_for_function("() => Boolean(window.htmx)")
        with page.expect_response(
            lambda response: (
                response.url == f"{base_url}/"
                and response.request.headers.get("hx-request") == "true"
            )
        ) as partial:
            page.get_by_role("link", name="Orrery", exact=True).click()
        assert partial.value.ok
        dial = page.locator("[data-star-dial]")
        expect(dial).to_have_attribute("data-dial-ready", "")
        dial.get_by_role("button", name="Next Stars").click()
        expect(dial.locator("[data-dial-count]")).to_contain_text("2 / ")
    finally:
        context.close()


def test_home_feed_renders_a_live_invocation(dial_browser) -> None:
    base_url, browser = dial_browser
    context = browser.new_context(reduced_motion="reduce")
    try:
        _offline_assets(context, base_url)
        page = context.new_page()
        # The tool-event bus only delivers to active subscriptions. A request
        # notification can arrive before the host starts its stream producer.
        page.add_init_script("""
            document.addEventListener("htmx:sseOpen", ({ target, detail }) => {
                if (target.matches('.activity[sse-connect="/feed"]')) {
                    window.homeInvocationStream = detail.source;
                }
            });
        """)
        assert page.goto(f"{base_url}/", wait_until="domcontentloaded").ok
        # An idle stream can open on Chirp's first 15-second heartbeat.
        page.wait_for_function(
            "() => window.homeInvocationStream?.readyState === EventSource.OPEN",
            timeout=25_000,
        )
        response = page.request.post(
            f"{base_url}/mcp/dogfood",
            headers={"mcp-protocol-version": "2025-06-18"},
            data={
                "jsonrpc": "2.0",
                "method": "tools/call",
                "id": 1,
                "params": {"name": "convert", "arguments": {"html": "<p>Orrery</p>"}},
            },
        )
        assert response.ok
        invocation = page.locator(".activity .activity-item").first
        expect(invocation).to_contain_text("Calling html-to-pdf")
        with page.expect_request(f"{base_url}/star/orrery/html-to-pdf") as visit:
            invocation.get_by_role("link", name="orrery/html-to-pdf").click()
        assert visit.value.is_navigation_request()
    finally:
        context.close()
