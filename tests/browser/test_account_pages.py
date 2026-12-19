"""Exercise the account and constellation pages in Chromium."""

from __future__ import annotations

import re

import pytest
from playwright.sync_api import expect

from tests.browser.test_public_navigation import public_browser  # noqa: F401

pytestmark = [pytest.mark.browser, pytest.mark.issue(560)]


@pytest.mark.parametrize("width", [320, 1440])
def test_account_navigation_and_workflow_evidence(public_browser, width: int) -> None:  # noqa: F811
    base_url, browser = public_browser
    context = browser.new_context(viewport={"width": width, "height": 900})
    try:
        context.route(
            re.compile(rf"^(?!{re.escape(base_url)}/)https?://"), lambda route: route.abort(),
        )
        page = context.new_page()
        main = page.get_by_role("main")
        assert page.goto(f"{base_url}/pricing").ok
        expect(main.get_by_role("link", name="Browse Stars")).to_be_in_viewport()
        main.get_by_role("link", name="Open the wallet").click()
        expect(page).to_have_url(f"{base_url}/wallet")
        main.get_by_role("link", name="Top up balance").click()
        expect(page).to_have_url(f"{base_url}/wallet/top-up")
        expect(main.get_by_role("button", name="Continue to Stripe")).to_be_in_viewport()
        packs = main.get_by_role("group", name="Prepaid packs · USD")
        expect(packs.get_by_role("radio", name=re.compile(r"\$5\.00"))).to_be_checked()
        standard = packs.get_by_role("radio", name=re.compile(r"\$20\.00"))
        standard.focus()
        standard.press("Space")
        expect(standard).to_be_checked()
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")

        assert page.goto(f"{base_url}/constellations").ok
        expect(main.get_by_role("heading", name="Constellations")).to_be_visible()
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")
        main.get_by_role("link", name="orrery/board-memo").focus()
        page.keyboard.press("Enter")
        expect(page).to_have_url(f"{base_url}/constellations?name=orrery/board-memo")
        expect(main.get_by_role("heading", name="What to pass")).to_be_visible()
        steps = main.locator(".constellation-evidence > li")
        assert steps.count() >= 2
        receipt = main.get_by_text("Composite receipt example")
        receipt.focus()
        receipt.press("Enter")
        example = main.locator("pre")
        expect(example).to_be_visible()
        ordered = steps.locator("strong").all_text_contents()
        receipt_text = example.text_content()
        assert [receipt_text.index(label) for label in ordered] == sorted(
            receipt_text.index(label) for label in ordered
        )
        assert main.evaluate("(el) => el.scrollWidth <= el.clientWidth")
    finally:
        context.close()


@pytest.mark.parametrize("scripts", [False, True])
def test_namespace_validation_returns_focus(public_browser, scripts: bool) -> None:  # noqa: F811
    base_url, browser = public_browser
    context = browser.new_context(java_script_enabled=scripts)
    try:
        page = context.new_page()
        assert page.goto(f"{base_url}/namespaces").ok
        if scripts:
            page.wait_for_function("Boolean(window.htmx)")
        label = page.get_by_label("Namespace ID", exact=True)
        label.fill("orrery")
        expected = 422 if scripts else 303
        with page.expect_response(
            lambda response: response.request.method == "POST" and response.status == expected
        ):
            page.get_by_role("button", name="Create namespace").press("Enter")
        expect(page.get_by_role("alert")).to_contain_text("reserved")
        expect(label).to_be_focused()
        expect(label).to_have_value("orrery")
        label.fill(f"browser-team-{int(scripts)}")
        page.get_by_role("button", name="Create namespace").press("Enter")
        heading = page.get_by_role("heading", name="Namespace created")
        expect(heading).to_be_focused()
        expect(page.get_by_role("link", name="Browse namespace")).to_be_visible()

        assert page.goto(f"{base_url}/wallet/top-up").ok
        with page.expect_response(
            lambda response: response.request.method == "POST" and response.status == expected
        ):
            page.get_by_role("button", name="Continue to Stripe").press("Enter")
        expect(page.get_by_role("alert")).to_contain_text("Enter a wallet owner ID")
        expect(page.locator("#checkout_owner_id")).to_be_focused()

        if scripts:
            assert page.goto(f"{base_url}/constellations").ok
            search = page.get_by_role("searchbox", name="Search constellations")
            search.fill("no-such-workflow")
            expect(page.get_by_text("No matches.", exact=False)).to_be_visible()
            search.fill("board-memo")
            expect(page.get_by_text("1 constellation", exact=True)).to_be_visible()
    finally:
        context.close()
