"""Drive a namespace application through publication over loopback TLS."""

from urllib.parse import urlsplit

import pytest
from playwright.sync_api import expect, sync_playwright

from projects.identity import GitHubIdentity
from projects.sessions import SESSION_COOKIE, PostgresSessions
from projects.signin import APPLY, REVIEW
from tests.browser.test_project_signin import (
    _browser_enabled,
    account_host,
    launch_account_browser,
)
from tests.test_project_applications import COMMIT, REPO, REVIEWER, LocalProvider
from tests.test_project_identity import database_url as database_url
from tests.test_project_signin import SUBJECT

pytestmark = [pytest.mark.issue(553), pytest.mark.browser]


def sign_in(context, database_url, subject, origin):
    issued = PostgresSessions(database_url).issue_github(GitHubIdentity(subject))
    context.add_cookies(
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


def block_external(context, origin):
    host = urlsplit(origin).netloc

    def check(route):
        if urlsplit(route.request.url).netloc == host:
            route.continue_()
        else:
            route.abort()

    context.route("**/*", check)


def test_release_review_at_mobile_width_without_scripts(database_url, monkeypatch, tmp_path):
    if not _browser_enabled():
        pytest.skip("Set ORRERY_BROWSER_ACCEPTANCE=1 with Playwright Chromium installed")
    monkeypatch.setenv("ORRERY_PROJECT_APPLICATIONS", "1")
    monkeypatch.setenv("ORRERY_PROJECT_REVIEWERS", f"{REVIEWER},{SUBJECT}")
    monkeypatch.setenv("ORRERY_TEST_PROOF_DIR", str(tmp_path))
    launch = (
        "from tests.test_project_applications import browser_provider_setup; "
        "from tests.test_publication_routes import browser_consent_setup; "
        "browser_provider_setup(); browser_consent_setup(); "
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
            browser.new_context(**settings) as public,
        ):
            for context in (applicant, reviewer, public):
                block_external(context, origin)
            sign_in(applicant, database_url, SUBJECT, origin)
            sign_in(reviewer, database_url, REVIEWER, origin)
            account = applicant.new_page()
            review = reviewer.new_page()
            stars = public.new_page()

            account.goto(f"{origin}{APPLY}")
            account.get_by_label("Public GitHub repository URL").fill(REPO)
            account.get_by_label("Project prefix").fill("chirp")
            account.get_by_role("button", name="Get repository challenge").click()
            challenge = account.locator("#namespace-challenge").inner_text()
            LocalProvider(tmp_path).publish_proof(REPO, challenge)
            account.get_by_label("Full commit ID").fill(COMMIT)
            account.get_by_role("button", name="Submit for review").click()
            expect(account.get_by_role("status")).to_have_text("Pending review")

            review.goto(f"{origin}{APPLY}")
            review.get_by_role("link", name="Review chirp/").click()
            review.get_by_role("button", name="Approve prefix").click()
            account.reload()
            account.get_by_role("link", name="Manage releases").click()
            project_url = account.url
            account.get_by_label("Full commit ID").fill(COMMIT)
            account.get_by_role("button", name="Preview changes").click()
            expect(account.get_by_role("heading", name="Release preview")).to_be_visible()
            expect(account.get_by_text("chirp/alpha", exact=True)).to_be_visible()
            account.get_by_role("button", name="Submit release for review").click()
            expect(account).to_have_url(project_url)
            expect(account.get_by_text("Pending review", exact=True)).to_be_visible()

            stars.goto(f"{origin}/stars")
            assert "chirp/alpha" not in stars.content()
            response = stars.goto(project_url)
            assert response.header_value("Cache-Control") == "no-store"
            assert "chirp/alpha" not in stars.content()
            expect(
                stars.get_by_role("link", name="Sign in to your maintainer account")
            ).to_be_visible()

            review.get_by_role("link", name="Review releases and repository control").click()
            review.get_by_role("link", name="Review chirp/").click()
            expect(review.get_by_role("heading", name="Decide this release")).to_be_visible()
            expect(review.get_by_text("chirp/alpha", exact=True)).to_be_visible()
            assert review.locator(".shell").evaluate(
                "element => element.scrollWidth <= element.clientWidth"
            )
            review.get_by_label("Decision reason").fill("Verified directory and consent")
            review.get_by_label("I confirm my decision for this revision.").check()
            review.get_by_role("button", name="Approve and publish").click()
            expect(review.get_by_text("Last published revision")).to_be_visible()
            review.get_by_role("link", name="Release review queue").click()
            expect(review).to_have_url(f"{origin}{REVIEW}")
            expect(
                review.get_by_text("No releases or repository control requests awaiting review.")
            ).to_be_visible()
            stars.goto(f"{origin}/stars")
            assert "chirp/alpha" in stars.content()

            account.reload()
            account.get_by_text("Renew repository control", exact=True).click()
            account.get_by_role("button", name="Get renewal challenge").click()
            renewal = account.locator("#control-challenge").inner_text()
            assert renewal not in account.url
            LocalProvider(tmp_path).publish_proof(REPO, renewal)
            expect(
                account.get_by_role("heading", name="Repository control renewal")
            ).to_be_visible()
            renewal_panel = account.get_by_role(
                "heading", name="Repository control renewal"
            ).locator("..")
            renewal_panel.get_by_label("Full commit ID").fill(COMMIT)
            renewal_panel.get_by_role("button", name="Submit renewal proof").click()
            expect(account.get_by_text("Awaiting independent review.")).to_be_visible()
            assert renewal not in account.content()

            review.reload()
            review.get_by_role("link", name="Review chirp/").click()
            review.get_by_label("Decision reason").fill("Renewed repository proof")
            review.get_by_label("I confirm my decision for this control request.").check()
            review.get_by_role("button", name="Approve renewal").click()
            expect(review).to_have_url(f"{origin}{REVIEW}")
            account.reload()
            expect(account.get_by_role("heading", name="Repository control renewal")).to_have_count(
                0
            )


def test_owner_approves_only_after_reviewing_both_revisions(database_url, monkeypatch, tmp_path):
    if not _browser_enabled():
        pytest.skip("Set ORRERY_BROWSER_ACCEPTANCE=1 with Playwright Chromium installed")
    monkeypatch.setenv("ORRERY_PROJECT_APPLICATIONS", "1")
    monkeypatch.delenv("ORRERY_PROJECT_REVIEWERS", raising=False)
    monkeypatch.setenv("ORRERY_PROJECT_FIRST_PARTY_OWNER_ID", "22")
    monkeypatch.setenv("ORRERY_TEST_PROOF_DIR", str(tmp_path))
    launch = (
        "from tests.test_project_applications import browser_provider_setup; "
        "from tests.test_publication_routes import browser_consent_setup; "
        "browser_provider_setup(); browser_consent_setup(); "
    )
    with (
        account_host(database_url, passkeys=False, launch_setup=launch) as origin,
        sync_playwright() as engine,
        launch_account_browser(engine) as browser,
        browser.new_context(
            java_script_enabled=False,
            ignore_https_errors=True,
            viewport={"width": 320, "height": 780},
        ) as owner,
    ):
        block_external(owner, origin)
        sign_in(owner, database_url, "22", origin)
        page = owner.new_page()
        page.goto(f"{origin}{APPLY}")
        page.get_by_label("Public GitHub repository URL").fill(REPO)
        page.get_by_label("Project prefix").fill("chirp")
        page.get_by_role("button", name="Get repository challenge").click()
        LocalProvider(tmp_path).publish_proof(
            REPO, page.locator("#namespace-challenge").inner_text()
        )
        page.get_by_label("Full commit ID").fill(COMMIT)
        page.get_by_role("button", name="Submit for review").click()
        expect(page.get_by_role("heading", name="First-party approval")).to_be_visible()
        expect(page.get_by_text("chirp/alpha", exact=True)).to_be_visible()
        page.get_by_role("button", name="Approve my prefix").click()
        page.get_by_role("link", name="Manage releases").click()
        page.get_by_label("Full commit ID").fill(COMMIT)
        page.get_by_role("button", name="Preview changes").click()
        expect(page.get_by_role("button", name="Approve and publish")).to_have_count(0)
        page.get_by_role("button", name="Submit release for review").click()
        expect(page.get_by_role("heading", name="First-party release approval")).to_be_visible()
        expect(page.get_by_role("button", name="Reject release")).to_have_count(0)
        assert page.locator(".shell").evaluate("el => el.scrollWidth <= el.clientWidth")
        page.get_by_label("Decision reason").fill("Checked repository and publisher consent")
        page.get_by_label("I confirm my decision for this revision.").check()
        page.get_by_role("button", name="Approve and publish").click()
        expect(page.get_by_text("Last published revision")).to_be_visible()
        page.goto(f"{origin}/stars")
        assert "chirp/alpha" in page.content()
