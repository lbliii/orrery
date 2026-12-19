"""Star detail examples remain illustrative after browser scripts load."""

from __future__ import annotations

import pytest

from tests.browser.test_public_artifact_delivery import _browser_enabled, _local_host


@pytest.mark.browser
@pytest.mark.issue(548)
@pytest.mark.parametrize(
    ("reduced_motion", "motion_state"), [("no-preference", "full"), ("reduce", "reduce")]
)
def test_example_receipt_does_not_seal(reduced_motion: str, motion_state: str) -> None:
    if not _browser_enabled():
        pytest.skip("set ORRERY_BROWSER_ACCEPTANCE=1 after installing Playwright Chromium")
    playwright = pytest.importorskip("playwright.sync_api")
    with _local_host() as base_url, playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(headless=True)
        try:
            page = browser.new_page(reduced_motion=reduced_motion)
            page.clock.install()
            page.goto(f"{base_url}/star/orrery/world-time")
            playwright.expect(page.locator("html")).to_have_attribute("data-motion", motion_state)
            page.clock.run_for(500)

            receipt = page.locator("[data-receipt]")
            heading = receipt.get_by_role("heading", name="Example receipt")
            playwright.expect(heading).to_be_visible()
            guide = receipt.get_by_role("link", name="How to verify a receipt")
            playwright.expect(guide).to_have_attribute("href", "/receipts")
            playwright.expect(receipt.get_by_text("Verified · not forged")).to_have_count(0)
            assert receipt.evaluate(
                "element => !element.matches('.is-sealing, .is-sealed')"
                " && !element.querySelector('.verify-ok')"
            )
        finally:
            browser.close()
