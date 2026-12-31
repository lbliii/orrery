"""Keyboard, clipboard, and layout acceptance for Stars and Connect."""

import re

import pytest
from playwright.sync_api import expect

from tests.browser.test_public_navigation import public_browser  # noqa: F401

pytestmark = [pytest.mark.browser, pytest.mark.issue(593)]


@pytest.mark.parametrize("width", [320, 1440])
def test_reader_journey(public_browser, width: int) -> None:  # noqa: F811
    base_url, browser = public_browser
    context = browser.new_context(
        viewport={"width": width, "height": 900},
        permissions=["clipboard-read", "clipboard-write"],
    )
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        assert page.goto(f"{base_url}/stars").ok
        main = page.get_by_role("main")
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")
        search = main.get_by_role("searchbox", name="Search Stars")
        expect(search).to_be_in_viewport()
        search.focus()
        search.press_sequentially("qqqqxxyyzz")
        expect(main.locator("[data-star-empty]")).to_be_visible()
        expect(main.locator("[data-result-count]")).to_have_text("0 Stars")
        search.fill("orrery/world-time")
        expect(main.locator("[data-result-count]")).to_have_text("1 Star")
        result = main.locator('a[href="/star/orrery/world-time"]')
        expect(result).to_be_visible()

        filters = main.get_by_text("Filters", exact=True)
        filters.focus()
        filters.press("Enter")
        expect(main.get_by_role("checkbox", name="Free", exact=True)).to_be_visible()
        filters.press("Tab")
        expect(main.get_by_role("checkbox").first).to_be_focused()
        documents = main.get_by_role("checkbox", name="Document processing", exact=True)
        documents.press("Space")
        expect(main.locator("[data-star-empty]")).to_be_visible()
        documents.press("Space")
        expect(result).to_be_visible()
        filters.press("Enter")
        result.focus()
        result.press("Enter")
        expect(page).to_have_url(f"{base_url}/star/orrery/world-time")

        assert page.goto(f"{base_url}/connect").ok
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")
        for label, field in (("Copy URL", "Public MCP URL"), ("Copy prompt", "World Time prompt")):
            button = main.get_by_role("button", name=label)
            expect(button).to_be_in_viewport()
            button.focus()
            button.press("Enter")
            expected = main.get_by_label(field).input_value()
            page.wait_for_function(
                "(value) => navigator.clipboard.readText().then(text => text === value)",
                arg=expected,
            )
    finally:
        context.close()


def test_connect_selection_and_advanced_anchors_without_scripts(public_browser) -> None:  # noqa: F811
    base_url, browser = public_browser
    context = browser.new_context(java_script_enabled=False)
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort()
        )
        page = context.new_page()
        assert page.goto(f"{base_url}/connect").ok
        main = page.get_by_role("main")
        for label in ("Public MCP URL", "World Time prompt"):
            field = main.get_by_label(label)
            field.select_text()
            assert field.evaluate("(el) => el.selectionEnd - el.selectionStart") == len(
                field.input_value()
            )
        expect(main.get_by_role("button", name="Copy URL")).to_have_count(0)

        for fragment in ("starter-paths", "kida-demo", "get-listed"):
            page.goto("about:blank")
            assert page.goto(f"{base_url}/connect#{fragment}").ok
            target = main.locator(f"#{fragment}")
            expect(target).to_be_visible()
            expect(target.locator("..")).to_have_attribute("open", "")
    finally:
        context.close()
