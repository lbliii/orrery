"""Copy failure leaves both Connect values available for manual selection."""

import re

import pytest
from playwright.sync_api import expect

from tests.browser.test_public_navigation import public_browser  # noqa: F401

pytestmark = [pytest.mark.browser, pytest.mark.issue(559)]


def test_connect_text_remains_selectable_on_copy_failure(public_browser) -> None:  # noqa: F811
    base_url, browser = public_browser
    context = browser.new_context(viewport={"width": 320, "height": 850})
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort()
        )
        context.add_init_script("""
            Object.defineProperty(navigator.clipboard, "writeText", {
              value: () => Promise.reject(new Error("Clipboard unavailable")),
            });
        """)
        page = context.new_page()
        assert page.goto(f"{base_url}/connect").ok
        main = page.get_by_role("main")
        for button, label in (("Copy URL", "Public MCP URL"), ("Copy prompt", "World Time prompt")):
            row = main.get_by_label(label)
            expect(row).to_be_in_viewport()
            copy = main.get_by_role("button", name=button)
            copy.focus()
            copy.press("Enter")
            expect(copy).to_have_count(0)
            row.select_text()
            assert row.evaluate("(el) => el.selectionEnd - el.selectionStart") == len(
                row.input_value()
            )
        expect(main.get_by_role("button", name="Copy failed")).to_have_count(2)
    finally:
        context.close()
