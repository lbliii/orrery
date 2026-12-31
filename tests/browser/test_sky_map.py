"""Desktop and touch journeys through the project sky and exact Star records."""

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect

from tests.browser import test_star_list
from tests.test_star_list import LATE

pytestmark = [pytest.mark.browser, pytest.mark.issue(557)]
catalog_browser = test_star_list.catalog_browser


def sky_page(context, origin):
    context.route(re.compile(rf"^(?!{re.escape(origin)}/)https?://"), lambda route: route.abort())
    page = context.new_page()
    page.set_default_timeout(5000)
    return page


def swipe(context, page, chart):
    bounds = chart.bounding_box()
    x = bounds["x"] + bounds["width"] / 2
    y = bounds["y"] + bounds["height"] * 0.7
    session = context.new_cdp_session(page)
    try:
        session.send(
            "Input.dispatchTouchEvent",
            {
                "type": "touchStart",
                "touchPoints": [{"x": x, "y": y}],
            },
        )
        for offset in (24, 48, 76):
            session.send(
                "Input.dispatchTouchEvent",
                {
                    "type": "touchMove",
                    "touchPoints": [{"x": x, "y": y - offset}],
                },
            )
        session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    finally:
        session.detach()


@pytest.mark.parametrize("width", [768, 1440])
def test_desktop_projects_wheel_arrows_jump_back_and_remember(catalog_browser, width):
    origin, browser = catalog_browser
    reduced_motion = "reduce" if width == 768 else "no-preference"
    with browser.new_context(
        viewport={"width": width, "height": 780},
        reduced_motion=reduced_motion,
    ) as context:
        page = sky_page(context, origin)
        errors = []
        page.on("pageerror", lambda error: errors.append(str(error)))
        assert page.goto(f"{origin}/stars?view=map").ok
        chart = page.locator("[data-sky-chart]")
        position = page.locator("[data-sky-position]")
        expect(position).to_have_text("1 / 3")
        expect(chart.locator("[data-sky-planet]")).to_have_count(7)
        chart.focus()
        chart.press("ArrowDown")
        expect(position).to_have_text("2 / 3")
        expect(chart).to_be_focused()
        animation_name = chart.locator(".sky-map-chart-content").evaluate(
            "(node) => getComputedStyle(node).animationName"
        )
        assert animation_name == ("none" if reduced_motion == "reduce" else "sky-project-arrive")

        expect(page.get_by_role("link", name="Open Star beacon/observe-000")).to_be_visible()
        planet = chart.get_by_role("link", name="Preview beacon/observe-005")
        before = page.evaluate("history.length")
        planet.press("Enter")
        expect(page.get_by_role("link", name="Open Star beacon/observe-005")).to_be_visible()
        expect(planet).to_be_focused()
        assert page.evaluate("history.length") == before

        chart.hover()
        page.mouse.wheel(0, 400)
        expect(position).to_have_text("3 / 3")
        expect(page.get_by_role("link", name="Next project")).to_have_count(0)
        before_scroll = page.evaluate("window.scrollY")
        page.mouse.wheel(0, 450)
        page.wait_for_function("previous => window.scrollY > previous", arg=before_scroll)
        expect(position).to_have_text("3 / 3")

        page.locator("[data-sky-project=atlas]").click()
        expect(position).to_have_text("1 / 3")
        expect(page.locator("[data-sky-project=atlas]")).to_be_focused()
        page.go_back()
        expect(position).to_have_text("3 / 3")
        page.go_back()
        expect(page.get_by_role("link", name="Open Star beacon/observe-005")).to_be_visible()

        page.get_by_role("link", name="Previous project").click()
        expect(position).to_have_text("1 / 3")
        page.get_by_role("link", name="Next project").click()
        expect(page.get_by_role("link", name="Open Star beacon/observe-005")).to_be_visible()

        page.get_by_role("link", name="Next Stars").click()
        expect(position).to_have_text("2 / 3")
        expect(page.locator("[data-sky-orbit]")).to_contain_text("8")
        expect(chart.locator("[data-sky-planet]")).to_have_count(7)
        assert not errors


@pytest.mark.parametrize("width", [320, 390])
def test_mobile_swipe_tap_jump_and_end_scroll(catalog_browser, width):
    origin, browser = catalog_browser
    with browser.new_context(
        viewport={"width": width, "height": 760},
        has_touch=True,
        is_mobile=True,
        reduced_motion="reduce",
    ) as context:
        page = sky_page(context, origin)
        assert page.goto(f"{origin}/stars?view=map").ok
        chart = page.locator("[data-sky-chart]")
        position = page.locator("[data-sky-position]")
        expect(chart).to_be_in_viewport()
        expect(page.locator("[data-sky-open]")).to_be_in_viewport()
        assert page.get_by_role("main").evaluate("(node) => node.scrollWidth <= node.clientWidth")
        swipe(context, page, chart)
        expect(position).to_have_text("2 / 3")
        chart.get_by_role("link", name="Preview beacon/observe-005").tap()
        expect(page.locator("[data-sky-open]")).to_have_attribute(
            "href", "/star/beacon/observe-005"
        )
        expect(page.locator("[data-sky-planet][aria-current]")).to_have_attribute(
            "data-sky-planet", "beacon/observe-005"
        )
        jump = page.get_by_label("Jump to project")
        jump.select_option("zenith")
        expect(position).to_have_text("3 / 3")
        expect(jump).to_be_focused()
        before_scroll = page.evaluate("window.scrollY")
        swipe(context, page, chart)
        page.wait_for_function("previous => window.scrollY > previous", arg=before_scroll)
        expect(position).to_have_text("3 / 3")
        page.go_back()
        expect(position).to_have_text("2 / 3")
        expect(page.locator("[data-sky-open]")).to_have_attribute(
            "href", "/star/beacon/observe-005"
        )


@pytest.mark.parametrize("scripts", [False, True], ids=["native", "enhanced"])
def test_list_map_and_exact_late_selection_after_search(catalog_browser, scripts):
    origin, browser = catalog_browser
    with browser.new_context(
        viewport={"width": 390, "height": 760},
        java_script_enabled=scripts,
        reduced_motion="reduce",
    ) as context:
        page = sky_page(context, origin)
        assert page.goto(f"{origin}/stars?q=observation&project=beacon&page=2&sort=skill").ok
        listing = page.locator("[data-star-row]")
        focused = listing.nth(5 if scripts else 0)
        href = focused.get_attribute("href")
        if scripts:
            focused.click()
            page.go_back()
            expect(focused).to_be_focused()
        page.locator("[data-star-map-link]").click()
        expect(page.locator("[data-sky-open]")).to_have_attribute("href", href)
        expect(page.locator("[data-sky-results]")).to_have_attribute("data-sky-current", "beacon")
        page.locator("[data-sky-open]").click()
        expect(page).to_have_url(origin + href)
        page.go_back()
        if scripts:
            expect(page.locator("[data-sky-open]")).to_be_focused()
        page.locator("[data-sky-list-link]").click()
        expect(page.locator("#selected-star")).to_have_attribute("href", href)
        if scripts:
            expect(page.locator("#selected-star")).to_be_focused()
        query = parse_qs(urlsplit(page.url).query)
        assert query["page"] == ["2"] and query["sort"] == ["skill"]
        assert query["project"] == ["beacon"] and query["q"] == ["observation"]

        assert page.goto(f"{origin}/stars").ok
        search = page.get_by_role("searchbox", name="Search Stars")
        search.fill("late sky")
        if not scripts:
            search.press("Enter")
        expect(listing).to_have_count(1)
        switch = page.get_by_role("navigation", name="Star view")
        expect(switch.locator('span[aria-current="page"]')).to_have_text("List")
        expect(switch.get_by_role("link")).to_have_count(1)
        switch.get_by_role("link", name="Map").click()
        expect(switch.locator('span[aria-current="page"]')).to_have_text("Map")
        expect(switch.get_by_role("link")).to_have_count(1)
        expect(page.locator("[data-sky-open]")).to_have_attribute("href", LATE)
        expect(page.locator("[data-sky-planet]")).to_have_count(1)
        expect(page.locator("[data-sky-orbit]")).to_have_text("1 Star")
        expect(page.get_by_role("link", name="Next project")).to_have_count(0)
        assert parse_qs(urlsplit(page.url).query)["q"] == ["late sky"]

        if not scripts:
            assert page.goto(f"{origin}/stars?view=map").ok
            page.get_by_label("Jump to project").select_option("zenith")
            page.get_by_role("button", name="Go").press("Enter")
            expect(page.locator("[data-sky-position]")).to_have_text("3 / 3")
            page.get_by_role("link", name="Preview zenith/observe-007").press("Enter")
            expect(page.locator("[data-sky-open]")).to_have_attribute(
                "href", "/star/zenith/observe-007"
            )

        assert page.goto(f"{origin}/stars?view=map&project=unknown&q=late+sky").ok
        expect(page.locator("[data-sky-empty]")).to_be_visible()
        expect(page.locator("[data-sky-planet]")).to_have_count(0)
        page.locator("[data-sky-list-link]").click()
        expect(page.locator("[data-star-empty]")).to_be_visible()
        expect(listing).to_have_count(0)
