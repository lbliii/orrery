"""Exercise intake and independent review over loopback TLS without scripts."""

import pytest
from playwright.sync_api import expect, sync_playwright

from projects.identity import GitHubIdentity
from projects.sessions import SESSION_COOKIE, PostgresSessions
from projects.signin import ACCOUNT, APPLY
from tests.browser.test_project_signin import (
    _browser_enabled,
    account_host,
    fake_browser_provider,
    launch_account_browser,
)
from tests.test_project_applications import COMMIT, REPO, REVIEWER, LocalProvider
from tests.test_project_identity import database_url as database_url

pytestmark = [pytest.mark.issue(552), pytest.mark.browser]


def test_apply_and_review_with_scripts_disabled(database_url, monkeypatch, tmp_path):
    if not _browser_enabled():
        pytest.skip("Set ORRERY_BROWSER_ACCEPTANCE=1 with Playwright Chromium installed")
    monkeypatch.setenv("ORRERY_PROJECT_APPLICATIONS", "1")
    monkeypatch.setenv("ORRERY_PROJECT_REVIEWERS", REVIEWER)
    monkeypatch.setenv("ORRERY_TEST_PROOF_DIR", str(tmp_path))
    launch = (
        "from tests.test_project_applications import browser_provider_setup; "
        "browser_provider_setup(); "
    )
    with (
        account_host(database_url, passkeys=False, launch_setup=launch) as origin,
        sync_playwright() as engine,
        launch_account_browser(engine) as browser,
    ):
        settings = {
            "java_script_enabled": False,
            "ignore_https_errors": True,
            "viewport": {"width": 320, "height": 780},
            "reduced_motion": "reduce",
        }
        with (
            browser.new_context(**settings) as applicant,
            browser.new_context(**settings) as reviewer,
        ):
            fake_browser_provider(applicant, origin)
            fake_browser_provider(reviewer, origin)
            page = applicant.new_page()
            page.goto(f"{origin}/projects")
            page.get_by_role("link", name="Apply for a project").click()
            page.get_by_role("link", name="Sign in to your maintainer account").click()
            expect(page).to_have_url(f"{origin}{ACCOUNT}")
            page.get_by_role("button", name="Continue with GitHub").click()
            page.get_by_role("link", name="Project applications").click()
            page.get_by_label("Public GitHub repository URL").fill(REPO)
            page.get_by_label("Project prefix").fill("chirp")
            button = page.get_by_role("button", name="Get repository challenge")
            button.focus()
            page.keyboard.press("Enter")
            expect(page.get_by_role("heading", name="Verify repository control")).to_be_visible()
            challenge = page.locator("#namespace-challenge").inner_text()
            assert challenge not in page.url
            LocalProvider(tmp_path).publish_proof(REPO, challenge)
            page.get_by_label("Full commit ID").fill(COMMIT)
            page.get_by_role("button", name="Submit for review").click()
            expect(page.get_by_role("status")).to_have_text("Pending review")
            expect(page.get_by_text("chirp/alpha", exact=True)).to_be_visible()
            assert challenge not in page.content()
            assert page.locator(".shell").evaluate(
                "element => element.scrollWidth <= element.clientWidth"
            )

            issued = PostgresSessions(database_url).issue_github(GitHubIdentity(REVIEWER))
            reviewer.add_cookies(
                [
                    {
                        "name": SESSION_COOKIE,
                        "value": issued.token,
                        "url": origin,
                        "httpOnly": True,
                        "secure": True,
                    }
                ]
            )
            review = reviewer.new_page()
            review.goto(f"{origin}{APPLY}")
            review.get_by_role("link", name="Review chirp/").click()
            expect(review.get_by_text("chirp/alpha", exact=True)).to_be_visible()
            review.get_by_role("button", name="Approve prefix").click()
            expect(review.get_by_text("No pending applications on this page.")).to_be_visible()
            page.reload()
            expect(page.get_by_role("status")).to_have_text("Approved")
