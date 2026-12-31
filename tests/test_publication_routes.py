"""Exercise the release workflow through the real private HTTP boundary."""

import json
import re

import pytest
from chirp.testing import TestClient

from catalog.store import CATALOG
from listings.fetch import PublicHTTPSResponse
from projects.publication import ProjectPublication
from projects.signin import APPLY, REVIEW, _access_log_allowed, _https_transport
from tests.test_project_applications import COMMIT, REVIEWER, Maintainer
from tests.test_project_applications import application_env as application_env
from tests.test_project_applications import provider as provider
from tests.test_project_applications import signin_env as signin_env
from tests.test_project_identity import database_url as database_url
from tests.test_project_signin import ORIGIN, SUBJECT

pytestmark = pytest.mark.issue(553)


class Consent:
    available = True

    def __call__(self, url: str, *, timeout: float) -> PublicHTTPSResponse:
        assert url == "https://publisher-alpha.example/.well-known/orrery-project/chirp/alpha.json"
        assert 0 < timeout <= 8
        if not self.available:
            return PublicHTTPSResponse(404)
        return PublicHTTPSResponse(
            200,
            json.dumps(
                {
                    "repo_id": 11,
                    "name": "chirp/alpha",
                    "endpoint": "https://publisher-alpha.example/api/mcp",
                }
            ).encode(),
        )


_original_publication_init = ProjectPublication.__init__


def consent_fixture(*args, **kwargs):
    return _original_publication_init(*args, **kwargs, consent_transport=Consent())


def browser_consent_setup():
    ProjectPublication.__init__ = consent_fixture


@pytest.fixture
def consent(monkeypatch):
    consent = Consent()

    def local(self, *args, **kwargs):
        _original_publication_init(self, *args, **kwargs, consent_transport=consent)

    monkeypatch.setattr(ProjectPublication, "__init__", local)
    return consent


@pytest.fixture
def publication_app(application_env, consent, example_app):
    return example_app


async def register_prefix(manager, reviewer, provider):
    app_id, challenge = await manager.draft()
    provider.publish_proof("https://github.com/example/chirp", challenge)
    assert (await manager.submit(app_id, challenge)).status == 303
    assert (await reviewer.command("approve", application_id=app_id, commit=COMMIT)).status == 303
    return app_id


def fields(html, *names):
    return {name: re.search(rf'name="{name}" value="([^"]*)"', html)[1] for name in names}


async def release_post(browser, operation, **values):
    return browser.accept(
        await browser.client.post(
            f"{REVIEW}/{operation}",
            headers=browser.headers(Origin=ORIGIN),
            data={"_csrf_token": browser.csrf, **values},
        )
    )


async def test_release_boundary_and_independent_review(
    publication_app, database_url, provider, consent
):
    async with TestClient(publication_app) as client:
        manager, reviewer, outsider = (Maintainer(client) for _ in range(3))
        await manager.start(database_url, SUBJECT)
        await reviewer.start(database_url, REVIEWER)
        await outsider.start(database_url, "147")
        app_id = await register_prefix(manager, reviewer, provider)
        detail = f"{REVIEW}?application={app_id}"

        entry = await manager.get(f"{APPLY}?application={app_id}")
        assert f'href="{detail}">Manage releases' in entry.text
        assert (await outsider.get(detail)).status == 404
        assert (await manager.get(detail, Host="other.example")).status == 404
        with _https_transport.set(False):
            assert (await manager.get(detail)).status == 404
        with _https_transport.set(True):
            redirect = await manager.get(detail, **{"HX-Request": "true"})
        assert redirect.header("HX-Redirect") == detail
        assert redirect.header("Cache-Control") == "no-store"
        assert not _access_log_allowed("GET", detail, 200)

        args = {"application_id": app_id, "commit": COMMIT}
        assert (await release_post(manager, "preview", **args, reviewer="true")).status == 400
        assert (await release_post(manager, "preview", **args, _csrf_token="invalid")).status == 403
        cross_origin = await client.post(
            f"{REVIEW}/preview",
            headers=manager.headers(Origin="https://other.example"),
            data={"_csrf_token": manager.csrf, **args},
        )
        assert cross_origin.status == 403
        preview = await release_post(manager, "preview", **args)
        assert preview.status == 200, preview.text
        assert preview.header("Cache-Control") == "no-store"
        assert preview.header("Referrer-Policy") == "same-origin"
        assert "chirp/alpha" in preview.text and "Added" in preview.text
        assert "chirp/alpha" not in (await reviewer.get(REVIEW)).text
        assert "Review chirp/" not in (await reviewer.get(REVIEW)).text
        submission = {
            **args,
            **fields(preview.text, "manifest_digest", "active_generation", "star_digests"),
        }
        bad_submission = {**submission, "manifest_digest": "a" * 64}
        assert (await release_post(manager, "submit", **bad_submission)).status == 409
        bad_submission = {**submission, "star_digests": "a" * 64}
        assert (await release_post(manager, "submit", **bad_submission)).status == 409
        assert (await release_post(manager, "submit", **submission)).status == 303

        assert "Review chirp/" in (await reviewer.get(REVIEW)).text
        assert "Review chirp/" not in (await manager.get(REVIEW)).text
        candidate = await reviewer.get(detail)
        assert candidate.status == 200 and "Verified" in candidate.text
        assert "chirp/alpha" in candidate.text and candidate.header("Cache-Control") == "no-store"
        decision = {
            "application_id": app_id,
            **fields(candidate.text, "generation"),
            "reason": "Metadata checked",
        }
        assert (await release_post(reviewer, "approve", **decision)).status == 400
        assert (await release_post(manager, "approve", **decision, confirm="yes")).status == 403
        assert CATALOG.resolve("chirp/alpha") is None
        for surface in ("/projects", "/stars", "/gaze", "/api/gaze/search?q=alpha"):
            public = await reviewer.get(surface)
            assert public.status == 200 and "chirp/alpha" not in public.text, surface

        assert (
            await release_post(reviewer, "request_changes", **decision, confirm="yes")
        ).status == 303
        assert (await release_post(manager, "submit", **submission)).status == 303
        assert (await release_post(reviewer, "approve", **decision, confirm="yes")).status == 409
        decision.update(fields((await reviewer.get(detail)).text, "generation"))

        consent.available = False
        unavailable = await release_post(reviewer, "approve", **decision, confirm="yes")
        assert unavailable.status == 409
        assert CATALOG.resolve("chirp/alpha") is None
        consent.available = True
        assert (await release_post(reviewer, "approve", **decision, confirm="yes")).status == 303
        assert (await release_post(reviewer, "approve", **decision, confirm="yes")).status == 303
        assert CATALOG.resolve("chirp/alpha") is not None
        assert "Review chirp/" not in (await reviewer.get(REVIEW)).text
        for surface in ("/projects", "/stars", "/api/gaze/search?q=alpha", "/star/chirp/alpha"):
            public = await outsider.get(surface)
            assert public.status == 200 and "chirp/alpha" in public.text, surface

        fresh = await release_post(manager, "preview", **args)
        replacement = {**submission, **fields(fresh.text, "active_generation")}
        assert (await release_post(manager, "submit", **replacement)).status == 303
        generation = fields((await manager.get(detail)).text, "generation")
        withdrawn = await release_post(
            manager, "withdraw", application_id=app_id, **generation, confirm="yes"
        )
        assert withdrawn.status == 303
        assert "Withdrawn" in (await manager.get(detail)).text
        assert "Review chirp/" not in (await reviewer.get(REVIEW)).text
        assert CATALOG.resolve("chirp/alpha") is not None


async def test_review_disabled_on_public_host(example_app):
    async with TestClient(example_app) as client:
        for response in (
            await client.get(REVIEW),
            await client.post(f"{REVIEW}/submit"),
        ):
            assert response.status == 404 and response.header("Cache-Control") == "no-store"
        assert f'href="{REVIEW}"' not in (await client.get("/projects")).text


async def test_repository_control_transfer_requires_the_invited_account(
    publication_app, database_url, provider
):
    async with TestClient(publication_app) as client:
        manager, reviewer, incoming = (Maintainer(client) for _ in range(3))
        await manager.start(database_url, SUBJECT)
        await reviewer.start(database_url, REVIEWER)
        await incoming.start(database_url, "147")
        app_id = await register_prefix(manager, reviewer, provider)
        detail = f"{REVIEW}?application={app_id}"
        revision = fields((await reviewer.get(detail)).text, "revision")
        pause = {"application_id": app_id, "reason": "Repository contact changed", **revision}
        assert (await release_post(reviewer, "pause", **pause)).status == 400
        assert (await release_post(reviewer, "pause", **pause, confirm="yes")).status == 303
        assert "Paused" in (await reviewer.get(detail)).text

        invite = {
            "application_id": app_id,
            "repository": "https://github.com/example/chirp",
            "incoming_subject": "147",
            "reason": "Repository contact changed",
            "confirm": "yes",
        }
        assert (await release_post(reviewer, "begin_control", **invite, **revision)).status == 409
        revision = fields((await reviewer.get(detail)).text, "revision")
        invited = await release_post(reviewer, "begin_control", **invite, **revision)
        assert invited.status == 200 and "Transfer request link" in invited.text
        assert 'id="control-challenge"' not in invited.text

        transfer = await incoming.get(detail)
        assert transfer.status == 200 and "Get transfer challenge" in transfer.text, (
            transfer.text.partition('<main id="main"')[2].partition("</main>")[0]
        )
        assert "Current release" not in transfer.text
        ids = {"application_id": app_id, **fields(transfer.text, "control_id")}
        assert (await release_post(manager, "start_control", **ids)).status == 409
        proof = await release_post(incoming, "start_control", **ids)
        assert proof.status == 200 and proof.header("Referrer-Policy") == "same-origin"
        challenge = fields(proof.text, "challenge")["challenge"]
        provider.publish_proof(invite["repository"], challenge)
        assert (
            await release_post(
                incoming, "submit_control", **ids, commit=COMMIT, challenge=challenge
            )
        ).status == 303
        assert "Review chirp/" in (await reviewer.get(REVIEW)).text
        assert challenge not in (await reviewer.get(detail)).text
        accepted = await release_post(
            reviewer, "approve_control", **ids, reason="Verified incoming manager", confirm="yes"
        )
        assert accepted.status == 303
        assert (await manager.get(detail)).status == 404
        assert "Manage chirp/" in (await incoming.get(REVIEW)).text
        revision = fields((await incoming.get(detail)).text, "revision")
        retired = await release_post(
            incoming,
            "retire",
            application_id=app_id,
            **revision,
            reason="Project ended",
            confirm="yes",
        )
        assert retired.status == 303
        assert "Retired" in (await incoming.get(detail)).text
        blocked = await client.post("/api/namespaces", json={"id": "chirp"})
        assert blocked.status == 400 and json.loads(blocked.text) == {"error": "prefix_unavailable"}


@pytest.fixture
def owner_app(application_env, monkeypatch, consent, request):
    # The GitHub fixture owns repositories as user 22. No reviewer role is granted.
    monkeypatch.setenv("ORRERY_PROJECT_FIRST_PARTY_OWNER_ID", "22")
    monkeypatch.delenv("ORRERY_PROJECT_REVIEWERS")
    return request.getfixturevalue("example_app")


async def test_owner_approval_requires_proof_and_two_explicit_decisions(
    owner_app, database_url, provider, consent
):
    async with TestClient(owner_app) as client:
        owner, other = Maintainer(client), Maintainer(client)
        await owner.start(database_url, "22")
        await other.start(database_url, SUBJECT)
        assert "Review queue" not in (await owner.get(APPLY)).text
        app_id, challenge = await owner.draft()
        url = f"{APPLY}?application={app_id}"
        args = {"application_id": app_id, "commit": COMMIT}
        assert "Approve my prefix" not in (await owner.get(url)).text
        assert (await owner.command("approve", **args)).status == 403
        provider.publish_proof("https://github.com/example/chirp", challenge)
        assert (await owner.submit(app_id, challenge)).status == 303
        page = await owner.get(url)
        assert "Approve my prefix" in page.text and "First-party approval" in page.text
        assert "Reject application" not in page.text
        assert (await other.get(url)).status == 404
        assert (await owner.command("approve", **args, first_party_owner_id="22")).status == 400
        assert (await owner.command("approve", **args, _csrf_token="bad")).status == 403
        assert (await owner.command("request_changes", **args)).status == 403
        assert (await owner.command("reject", **args)).status == 403
        assert (await owner.command("approve", **{**args, "commit": "a" * 40})).status == 409
        assert (await owner.command("approve", **args)).status == 303
        assert "Manage releases" in (await owner.get(url)).text
        assert CATALOG.resolve("chirp/alpha") is None

        detail = f"{REVIEW}?application={app_id}"
        preview = await release_post(owner, "preview", **args)
        assert "Approve and publish" not in preview.text
        submission = fields(preview.text, "manifest_digest", "active_generation", "star_digests")
        assert (await release_post(owner, "submit", **args, **submission)).status == 303
        candidate = await owner.get(detail)
        assert "First-party release approval" in candidate.text
        assert "Approve and publish" in candidate.text
        assert "Reject release" not in candidate.text and "Request changes" not in candidate.text
        assert "Approve and publish" not in (await release_post(owner, "preview", **args)).text
        decision = {
            "application_id": app_id,
            "reason": "Reviewed guide sources",
            **fields(candidate.text, "generation"),
        }
        assert (await release_post(owner, "approve", **decision)).status == 400
        decision["confirm"] = "yes"
        assert (await release_post(owner, "reject", **decision)).status == 403
        assert (await release_post(owner, "request_changes", **decision)).status == 403
        consent.available = False
        assert (await release_post(owner, "approve", **decision)).status == 409
        assert CATALOG.resolve("chirp/alpha") is None
        consent.available = True
        assert (await release_post(owner, "approve", **decision)).status == 303
        assert CATALOG.resolve("chirp/alpha").index_tier == "project"
        assert "Approve and publish" not in (await owner.get(detail)).text


async def test_configured_owner_cannot_review_another_applicant(owner_app, database_url, provider):
    async with TestClient(owner_app) as client:
        owner, other = Maintainer(client), Maintainer(client)
        await owner.start(database_url, "22")
        await other.start(database_url, SUBJECT)
        app_id, challenge = await other.draft()
        provider.publish_proof("https://github.com/example/chirp", challenge)
        assert (await other.submit(app_id, challenge)).status == 303
        url = f"{APPLY}?application={app_id}"
        assert "Approve my prefix" not in (await other.get(url)).text
        assert (await owner.get(url)).status == 404
        args = {"application_id": app_id, "commit": COMMIT}
        assert (await owner.command("approve", **args)).status == 404
        assert (await other.command("approve", **args)).status == 403
