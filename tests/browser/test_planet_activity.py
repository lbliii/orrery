"""Weekly presentation journeys against an isolated Stars catalog."""

import os
import socket
import subprocess
import sys
import time
from urllib.request import urlopen

import pytest
from playwright.sync_api import expect, sync_playwright

from tests.browser.test_public_artifact_delivery import ROOT, _browser_enabled
from tests.browser.test_sky_map import sky_page
from tests.test_planet_activity import LATE_GAIN

pytestmark = [pytest.mark.browser, pytest.mark.issue(563)]
DESCENDING = "atlas/observe-004"

_LAUNCH = """
import app as host
from tests.test_planet_activity import WeeklyFixture, retire_fixture_star
from tests.test_star_list import seed_star_list

host.resolve_activity = WeeklyFixture()
host.app.on_startup(seed_star_list)

@host.app.route("/fixture/retire")
def retire():
    retire_fixture_star()
    return "retired"

host.app.run()
"""


@pytest.fixture(scope="module")
def activity_browser():
    if not _browser_enabled():
        pytest.skip("Set ORRERY_BROWSER_ACCEPTANCE=1 with Playwright Chromium installed")
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    origin = f"http://127.0.0.1:{port}"
    env = {
        **os.environ,
        "PORT": str(port),
        "CHIRP_ENV": "development",
        "WEB_CONCURRENCY": "1",
        "CHIRP_DEBUG": "0",
        "CHIRP_MANAGED_ASSETS": "bundle",
        "CHIRP_SECRET_KEY": "browser-acceptance-test-secret",
        "ORRERY_SKIP_PUBLISH": "1",
        "ORRERY_ARTIFACT_BACKEND": "memory",
        "ORRERY_PROJECT_SIGNIN": "0",
        "ORRERY_PROJECT_APPLICATIONS": "0",
        "ORRERY_PUBLIC_RESOLVE_ACTIVITY": "0",
        "ORRERY_SHOW_WEEKLY_INTEREST": "1",
    }
    process = subprocess.Popen([sys.executable, "-c", _LAUNCH], cwd=ROOT, env=env)
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                with urlopen(f"{origin}/health", timeout=0.2) as response:
                    if response.status == 200:
                        break
            except OSError:
                if process.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Local Orrery test host did not become healthy") from None
                time.sleep(0.1)
        with (
            sync_playwright() as engine,
            engine.chromium.launch(ignore_default_args=["--disable-back-forward-cache"]) as browser,
        ):
            yield origin, browser
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@pytest.mark.parametrize("width", [320, 390, 768, 1440])
def test_weekly_sizes_and_readouts_survive_list_map_handoff(activity_browser, width):
    origin, browser = activity_browser
    with browser.new_context(
        viewport={"width": width, "height": 820},
        has_touch=width < 420,
        reduced_motion="reduce",
    ) as context:
        page = sky_page(context, origin)
        assert page.goto(f"{origin}/stars?project=atlas").ok
        list_planet = page.locator(f'[data-star-name="{DESCENDING}"]')
        surface = list_planet.locator(".discovery-planet").get_attribute("data-surface")
        display = page.get_by_label("Planet display")
        expect(display).to_have_value("")
        display.select_option("weekly")
        expect(list_planet.locator(".activity-planet")).to_have_attribute("data-surface", surface)
        assert list_planet.locator(".activity-planet").bounding_box()["width"] == 63
        assert "100 in the prior week. Change -10." in list_planet.aria_snapshot()
        expect(list_planet.locator(".activity-reading")).to_contain_text("-10")

        page.get_by_role("link", name="Map", exact=True).click()
        expect(display).to_have_value("weekly")
        chart = page.locator("[data-sky-chart]")
        planets = chart.locator(".activity-planet")
        expect(planets).to_have_count(7)
        assert [planet.bounding_box()["width"] for planet in planets.all()] == [
            57, 63, 24, 40, 40, 57, 40,
        ]
        expect(chart.locator(".has-growth.activity-planet")).to_have_count(1)
        assert "30 in the prior week. Change +12." in chart.aria_snapshot()
        shapes = [planet.bounding_box() for planet in planets.all()]
        bounds = chart.bounding_box()
        for i, shape in enumerate(shapes):
            assert bounds["x"] <= shape["x"] <= bounds["x"] + bounds["width"] - shape["width"]
            assert bounds["y"] <= shape["y"] <= bounds["y"] + bounds["height"] - shape["height"]
            for other in shapes[i + 1 :]:
                separation = (
                    (shape["x"] + shape["width"] / 2 - other["x"] - other["width"] / 2) ** 2
                    + (shape["y"] + shape["height"] / 2 - other["y"] - other["height"] / 2) ** 2
                ) ** 0.5
                assert separation > (shape["width"] + other["width"]) / 2
        assert page.get_by_role("main").evaluate("(node) => node.scrollWidth <= node.clientWidth")

        mapped = chart.locator(f'[data-sky-planet="{DESCENDING}"]')
        expect(mapped.locator(".activity-planet")).to_have_attribute("data-surface", surface)
        if width < 420:
            mapped.tap()
        else:
            mapped.press("Enter")
            expect(mapped).to_be_focused()
        expect(page.locator("[data-sky-preview] .activity-comparison")).to_have_text("100 prior")
        page.get_by_label("Sort by").select_option("gain")
        expect(page.get_by_label("Sort by")).to_have_value("gain")
        page.get_by_role("link", name="List", exact=True).click()
        expect(display).to_have_value("weekly")
        expect(page.get_by_label("Sort by")).to_have_value("gain")
        expect(page.locator("[data-star-row]").first).to_have_attribute("href", LATE_GAIN)
        expect(page.locator("[data-star-selected]")).to_have_attribute(
            "href", f"/star/{DESCENDING}"
        )

        display.select_option("")
        expect(page.locator(".activity-planet")).to_have_count(0)
        expect(page.get_by_label("Sort by")).to_have_value("gain")
        expect(page.locator("[data-star-row]").first).to_have_attribute("href", LATE_GAIN)


def test_native_display_controls_and_map_to_list(activity_browser):
    origin, browser = activity_browser
    with browser.new_context(java_script_enabled=False) as context:
        page = sky_page(context, origin)
        assert page.goto(f"{origin}/stars?project=atlas&view=map").ok
        page.get_by_label("Planet display").select_option("weekly")
        page.get_by_label("Sort by").select_option("gain")
        page.get_by_role("button", name="Apply", exact=True).press("Enter")
        expect(page.locator(".activity-planet").first).to_be_visible()
        page.get_by_role("link", name="List", exact=True).click()
        expect(page.get_by_label("Planet display")).to_have_value("weekly")
        expect(page.get_by_label("Sort by")).to_have_value("gain")
        expect(page.locator("[data-star-row]").first).to_have_attribute("href", LATE_GAIN)


def test_back_refetches_activity_after_delisting(activity_browser):
    origin, browser = activity_browser
    with browser.new_context(reduced_motion="reduce") as context:
        page = sky_page(context, origin)
        url = f"{origin}/stars?project=atlas&activity=weekly&sort=gain"
        assert page.goto(url).ok
        expect(page.locator("[data-star-row]").first).to_have_attribute("href", LATE_GAIN)
        page.get_by_role("link", name="Map", exact=True).click()
        expect(page.locator("[data-sky-open]")).to_have_attribute("href", LATE_GAIN)
        page.get_by_label("Planet display").select_option("")
        expect(page.locator(".activity-planet")).to_have_count(0)
        assert page.request.get(f"{origin}/fixture/retire").ok
        page.go_back()
        expect(page.locator("[data-sky-planet='atlas/observe-099']")).to_have_count(0)
        expect(page.locator(".activity-planet").first).to_be_visible()
        page.go_back()
        expect(page.locator("[data-star-row]").first).to_have_attribute(
            "href", "/star/atlas/observe-003"
        )
        expect(page.locator("[data-star-row][href='/star/atlas/observe-099']")).to_have_count(0)
        expect(page.get_by_text("+170", exact=True)).to_have_count(0)
