"""Local browser acceptance for the Gaze, Resolve, and Star detail journey."""

from urllib.parse import urlencode

import pytest

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host

STAR = "orrery/world-time"


@pytest.mark.browser
@pytest.mark.issue(558)
@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_discovery_follows_exact_star_record(motion: str) -> None:
    if not _browser_enabled():
        pytest.skip("set ORRERY_BROWSER_ACCEPTANCE=1 after installing Playwright Chromium")
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    with _local_host() as base_url, playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(headless=True)
        try:
            page = browser.new_page(reduced_motion=motion)
            page.route(
                "**/*",
                lambda route: route.continue_()
                if route.request.url.startswith(base_url + "/")
                else route.abort(),
            )

            page.goto(f"{base_url}/gaze?intent=world-time")
            gaze = page.get_by_role("main")
            gaze.get_by_role("link", name=STAR, exact=False).first.click()
            expect(page.get_by_role("heading", name=STAR)).to_be_visible()
            expect(page.locator('nav[aria-label="Primary"] a[href="/stars"]')).to_have_attribute(
                "aria-current", "location"
            )
            surface = page.locator("header [data-surface]").get_attribute("data-surface")
            assert surface == "corona"

            receipt = page.locator("[data-receipt]")
            expect(receipt.get_by_text("Illustrative sample · unchecked")).to_be_visible()
            expect(receipt.get_by_role("link")).to_have_attribute("href", "/receipts")
            expect(page.locator(".is-sealing, .is-sealed")).to_have_count(0)

            page.get_by_role("link", name="Resolve this digest").click()
            exact = page.locator("[data-resolve-matched]")
            expect(exact.get_by_role("heading", name=STAR)).to_be_visible()
            expect(exact.locator("[data-surface]")).to_have_attribute("data-surface", surface)
            expect(exact.locator("[data-publisher]")).to_be_visible()
            expect(exact.get_by_text("Receipt signature unchecked.", exact=False)).to_be_visible()
            digest = exact.locator("[data-digest]")
            final_digest = digest.get_attribute("data-final")
            assert final_digest is not None
            expect(digest).to_have_text(final_digest)
            expect(page.locator(".is-sealing, .is-sealed")).to_have_count(0)

            lookup = page.get_by_role("textbox", name="Lookup skill")
            lookup.fill(f"{STAR}@sha256:{'0' * 64}")
            page.get_by_role("button", name="Lookup").click()
            expect(page.get_by_role("heading", name="Pin mismatch")).to_be_visible()
            expect(exact).to_have_count(0)
            expect(page.get_by_role("link", name="Search separately in Gaze")).to_have_attribute(
                "href", "/gaze?intent=orrery%2Fworld-time"
            )

            escaped_query = 'clock "example" <script>alert(1)</script>'
            lookup.fill(escaped_query)
            page.get_by_role("button", name="Lookup").click()
            expect(page.get_by_role("heading", name="No exact record")).to_be_visible()
            expect(lookup).to_have_value(escaped_query)
            page.get_by_role("link", name="Search separately in Gaze").click()
            expect(page.get_by_role("searchbox")).to_have_value(escaped_query)
            expect(page.locator("script").filter(has_text="alert(1)")).to_have_count(0)

            wrong_pin = urlencode({"name": f"{STAR}@0.0.0"})
            response = page.request.get(f"{base_url}/resolve?{wrong_pin}")
            assert response.status == 404
            assert response.json() == {"error": "not_found", "name": f"{STAR}@0.0.0"}
        finally:
            browser.close()
