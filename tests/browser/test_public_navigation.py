"""Exercise the public browsing journey against a local HTTP host."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import Locator, expect, sync_playwright

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host

DETAIL = "/star/orrery/world-time"
RESOLVE = "/resolve?name=orrery/world-time"


@pytest.fixture(scope="module")
def public_browser():
    if not _browser_enabled():
        pytest.skip("set ORRERY_BROWSER_ACCEPTANCE=1 after installing Playwright Chromium")
    with _local_host() as base_url, sync_playwright() as engine:
        browser = engine.chromium.launch(headless=True)
        try:
            yield base_url, browser
        finally:
            browser.close()


def _click_link(link: Locator) -> None:
    link.scroll_into_view_if_needed()
    expect(link).to_be_in_viewport()
    link.click()


@pytest.mark.browser
@pytest.mark.issue(547)
@pytest.mark.parametrize("width", [320, 1440])
@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_public_links_are_usable(public_browser, width: int, motion: str) -> None:
    base_url, browser = public_browser
    context = browser.new_context(viewport={"width": width, "height": 900}, reduced_motion=motion)
    try:
        # Use locally served assets and ordinary navigation without a CDN.
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        assert page.goto(base_url, wait_until="domcontentloaded").ok
        main = page.get_by_role("main")
        if motion == "reduce":
            assert page.evaluate(
                """() => document.getAnimations().every(animation =>
                    animation.effect.getComputedTiming().iterations !== Infinity)"""
            )

        _click_link(main.locator('a[href="/gaze"]:visible').first)
        expect(page).to_have_url(f"{base_url}/gaze")
        query = main.get_by_role("searchbox").first
        query.fill("world-time")
        query.press("Enter")
        expect(page).to_have_url(re.compile(r"/gaze\?"))
        assert parse_qs(urlsplit(page.url).query)["intent"] == ["world-time"]

        star = main.locator(f'a[href="{DETAIL}"]:visible').first
        _click_link(star)
        expect(page).to_have_url(f"{base_url}{DETAIL}")
        heading = main.get_by_role("heading", name="orrery/world-time", exact=True)
        expect(heading).to_be_visible(timeout=15_000)

        _click_link(main.locator('a[href="/stars"]:visible').first)
        expect(page).to_have_url(f"{base_url}/stars")
        _click_link(star)
        expect(page).to_have_url(f"{base_url}{DETAIL}")
        expect(heading).to_be_visible(timeout=15_000)

        with page.expect_response(f"{base_url}{RESOLVE}") as navigation:
            _click_link(main.locator(f'a[href="{RESOLVE}"]:visible').first)
        assert navigation.value.ok
        assert navigation.value.json()["name"] == "orrery/world-time"

        miss = page.request.get(f"{base_url}/resolve?name=orrery/world-tim", timeout=15_000)
        assert miss.status == 404
        assert miss.json()["error"] == "not_found"
    finally:
        context.close()
