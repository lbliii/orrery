"""Acceptance for application routes over the shared PostgreSQL claim store."""

import asyncio
import json
import os
import re
from pathlib import Path

import psycopg
import pytest
from chirp.testing import TestClient

from catalog.store import CATALOG
from namespaces.store import reset_namespace_store
from projects.identity import GitHubIdentity
from projects.reservations import configure_prefix_reservations
from projects.routes import ApplicationRoutes
from projects.sessions import SESSION_COOKIE, PostgresSessions
from projects.signin import APPLY, _access_log_allowed, _https_transport
from projects.source import ProjectSource
from tests.test_project_identity import database_url as database_url
from tests.test_project_signin import ORIGIN, SUBJECT, Browser
from tests.test_project_signin import signin_env as signin_env
from tests.test_project_source import (
    ALPHA,
    BRANCH,
    COMMIT,
    FIRST,
    HEAD,
    MANIFEST,
    ORRERY,
    PROOF,
    STARS,
    blob,
    entry,
    git_commit,
    head,
    json_bytes,
    listing,
    manifest,
    metadata,
    repo,
    root,
    tree,
)

pytestmark = pytest.mark.issue(552)
REVIEWER = "150535"
OTHER = "295386"
REPO = "https://github.com/example/chirp"
ENDPOINT = "https://publisher-alpha.example/api/mcp"
TOKEN_RE = r'<code id="namespace-challenge">([A-Za-z0-9_-]{43})</code>'
APP_RE = r'name="application_id" value="([a-f0-9-]{36})"'


class LocalProvider:
    """Serve the expected bounded GitHub API calls from synthetic repository data."""

    def __init__(self, proof_dir: Path):
        self.proof_dir = proof_dir
        self.revisions = {}

    def publish_proof(self, repository: str, challenge: str) -> None:
        (self.proof_dir / repository.rsplit("/", 1)[1]).write_text(challenge, encoding="utf-8")

    def __call__(self, url: str, *, max_bytes: int, timeout: float) -> bytes:
        matched = re.fullmatch(
            r"https://api\.github\.com/repos/example/(chirp|chirp-alt|orbit)(/.*)?", url
        )
        assert matched, url
        name, path = matched[1], matched[2] or ""
        current = self.revisions.get(name, COMMIT)
        prefix = name.removesuffix("-alt")
        proof_file = self.proof_dir / name
        proof = proof_file.read_bytes() if proof_file.exists() else b""
        contents = manifest(ALPHA, prefix=prefix)
        star = listing("alpha", name=f"{prefix}/alpha")
        expected = {
            item.path: item.body
            for item in (
                repo(
                    id={"chirp": 11, "chirp-alt": 12, "orbit": 13}[name],
                    full_name=f"example/{name}",
                    default_branch=BRANCH,
                ),
                head(current),
                git_commit(COMMIT),
                git_commit(HEAD),
                root(),
                tree(
                    ORRERY,
                    metadata("project.json", MANIFEST, contents),
                    metadata("namespace-proof.txt", PROOF, proof),
                    entry("stars", STARS),
                ),
                tree(STARS, metadata("alpha.json", FIRST, star)),
                blob(MANIFEST, contents),
                blob(FIRST, star),
                blob(PROOF, proof),
            )
        }
        assert path in expected, (name, path)
        assert 0 < timeout <= 8 and max_bytes >= len(json_bytes(expected[path]))
        return json_bytes(expected[path])


def install_provider(provider: LocalProvider) -> None:
    """Set the synthetic source in a dedicated subprocess."""
    original = ProjectSource.__init__

    def use_provider(self):
        original(self, provider)

    ProjectSource.__init__ = use_provider


@pytest.fixture
def provider(monkeypatch, tmp_path):
    local = LocalProvider(tmp_path)
    original = ProjectSource.__init__
    monkeypatch.setattr(ProjectSource, "__init__", lambda self: original(self, local))
    return local


@pytest.fixture
def application_env(monkeypatch, signin_env, provider):
    monkeypatch.setenv("ORRERY_PROJECT_APPLICATIONS", "1")
    monkeypatch.setenv("ORRERY_PROJECT_REVIEWERS", f"{REVIEWER}, {SUBJECT}")
    reset_namespace_store()
    try:
        yield
    finally:
        configure_prefix_reservations(None)
        reset_namespace_store()


@pytest.fixture
def intake_app(application_env, example_app):
    return example_app


class Maintainer(Browser):
    async def start(self, database: str, subject: str) -> None:
        self.cookies[SESSION_COOKIE] = (
            PostgresSessions(database).issue_github(GitHubIdentity(subject)).token
        )
        await self.account()

    async def command(self, operation, **fields):
        return self.accept(
            await self.client.post(
                f"{APPLY}/{operation}",
                headers=self.headers(Origin=ORIGIN),
                data={"_csrf_token": self.csrf, **fields},
            )
        )

    async def draft(self, repository=REPO, prefix="chirp"):
        response = await self.command("begin", repository=repository, prefix=prefix)
        assert response.status == 200, response.text
        assert response.header("Cache-Control") == "no-store"
        assert response.header("Referrer-Policy") == "same-origin"
        assert response.header("Location") is None
        return re.search(APP_RE, response.text)[1], re.search(TOKEN_RE, response.text)[1]

    async def submit(self, app_id, challenge, repository=REPO):
        return await self.command(
            "submit",
            application_id=app_id,
            repository=repository,
            commit=COMMIT,
            challenge=challenge,
        )


def test_enablement_requires_configured_signin():
    assert ApplicationRoutes.from_env({}, None) is None
    with pytest.raises(ValueError, match="sign-in"):
        ApplicationRoutes.from_env({"ORRERY_PROJECT_APPLICATIONS": "1"}, None)
    assert not _access_log_allowed("POST", f"{APPLY}/submit", 303)
    assert not _access_log_allowed("GET", f"{APPLY}?application=example", 200)
    assert _access_log_allowed("GET", "/projects", 200)


async def test_intake_disabled_on_public_host(example_app):
    async with TestClient(example_app) as client:
        assert (await client.get(APPLY)).status == 404
        assert (await client.post(f"{APPLY}/begin")).status == 404
        assert "Apply for a project" not in (await client.get("/projects")).text


async def test_auth_proof_and_review(intake_app, database_url, provider):
    async with TestClient(intake_app) as client:
        first, reviewer, other = (Maintainer(client) for _ in range(3))
        assert "Sign in" in (await first.get(APPLY)).text
        assert (await first.get(APPLY, Host="other.example")).status == 404
        with _https_transport.set(False):
            assert (await first.get(APPLY)).status == 404
        assert (await first.command("begin")).status == 401
        await first.start(database_url, SUBJECT)
        await reviewer.start(database_url, REVIEWER)
        await other.start(database_url, OTHER)
        assert (await first.command("begin", _csrf_token="wrong")).status == 403
        bad_origin = await client.post(
            f"{APPLY}/begin",
            headers=first.headers(Origin="https://other.example"),
            data={"_csrf_token": first.csrf},
        )
        assert bad_origin.status == 403
        too_large = await client.post(
            f"{APPLY}/begin",
            headers=first.headers(
                Origin=ORIGIN,
                **{
                    "Content-Type": "application/x-www-form-urlencoded",
                },
            ),
            body=b"x" * 4097,
        )
        assert too_large.status == 413
        injected = await other.command("begin", repository=REPO, prefix="chirp", reviewer="true")
        assert injected.status == 400

        app_id, challenge = await first.draft()
        details = f"{APPLY}?application={app_id}"
        assert challenge not in (await first.get(details)).text
        assert (await reviewer.get(details)).status == 404
        assert "Review chirp/" not in (await reviewer.get(APPLY)).text
        with psycopg.connect(database_url) as conn:
            row = conn.execute(
                "SELECT fingerprint, repository FROM project_applications WHERE id = %s",
                (app_id,),
            ).fetchone()
        assert row and len(row[0]) == 64 and challenge not in row[0] and row[1] is None

        provider.publish_proof(REPO, challenge + "\n")
        assert (await first.submit(app_id, challenge)).status == 400
        provider.publish_proof(REPO, challenge)
        result = await first.submit(app_id, challenge)
        assert result.status == 303 and result.header("Location") == details
        assert challenge not in result.text
        assert (await first.submit(app_id, challenge)).status == 409
        assert (await other.get(details)).status == 404
        assert (await other.command("reject", application_id=app_id, commit=COMMIT)).status == 404
        assert (await first.command("approve", application_id=app_id, commit=COMMIT)).status == 403
        assert "Review chirp/" not in (await first.get(APPLY)).text

        queue = await reviewer.get(APPLY)
        assert "Review chirp/" in queue.text and challenge not in queue.text
        preview = await reviewer.get(details)
        assert preview.status == 200 and "chirp/alpha" in preview.text and ENDPOINT in preview.text
        assert challenge not in preview.text
        assert "Pending review" in (await first.get(details)).text
        assert CATALOG.resolve("chirp/alpha") is None
        for surface in (
            "/projects",
            "/stars",
            "/gaze",
            "/api/gaze/search?q=alpha",
            "/api/gaze/match?intent=alpha",
        ):
            public = await first.get(surface)
            assert public.status == 200, surface
            assert "chirp/alpha" not in public.text

        decision = await reviewer.command("request_changes", application_id=app_id, commit=COMMIT)
        assert decision.status == 303
        assert "Changes requested" in (await first.get(details)).text
        provider.revisions["chirp"] = HEAD
        assert (await first.command("amend", application_id=app_id, commit=HEAD)).status == 303
        for operation in ("reject", "request_changes", "approve"):
            result = await reviewer.command(operation, application_id=app_id, commit=COMMIT)
            assert result.status == 409 and "review the current candidate" in result.text
        assert (await reviewer.command("approve", application_id=app_id, commit=HEAD)).status == 303
        assert "Approved" in (await first.get(details)).text
        assert (await reviewer.get(details)).status == 404
        assert CATALOG.resolve("chirp/alpha") is None

        orbit = "https://github.com/example/orbit"
        orbit_id, orbit_proof = await first.draft(orbit, "orbit")
        provider.publish_proof(orbit, orbit_proof)
        assert (await first.submit(orbit_id, orbit_proof, orbit)).status == 303
        assert (
            await reviewer.command("reject", application_id=orbit_id, commit=COMMIT)
        ).status == 303
        assert "Rejected" in (await first.get(f"{APPLY}?application={orbit_id}")).text
        listing_page = await first.get(APPLY)
        assert "chirp/" in listing_page.text and "orbit/" in listing_page.text


async def test_concurrent_claims_expiry_and_withdrawal(intake_app, database_url, provider):
    async with TestClient(intake_app) as client:
        first, other, reviewer = (Maintainer(client) for _ in range(3))
        await first.start(database_url, SUBJECT)
        await other.start(database_url, OTHER)
        await reviewer.start(database_url, REVIEWER)
        variant = f"{REPO}-alt"
        draft = await first.draft()
        alternative = await other.draft(variant)
        for repository, (_, challenge) in ((REPO, draft), (variant, alternative)):
            provider.publish_proof(repository, challenge)
        responses = await asyncio.gather(first.submit(*draft), other.submit(*alternative, variant))
        assert sorted(response.status for response in responses) == [303, 409]
        assert "That project prefix is unavailable." in next(
            response.text for response in responses if response.status == 409
        )
        blocked = await client.post("/api/namespaces", json={"id": "chirp"})
        assert blocked.status == 400
        assert json.loads(blocked.text) == {"error": "prefix_unavailable"}
        index = next(i for i, response in enumerate(responses) if response.status == 303)
        winner, loser = (first, other) if index == 0 else (other, first)
        won_id = (draft, alternative)[index][0]
        lost = (alternative, draft)[index]
        lost_repo = (variant, REPO)[index]

        with psycopg.connect(database_url) as conn:
            conn.execute(
                "UPDATE project_applications SET claim_expires_at = now() WHERE id = %s",
                (won_id,),
            )
        assert "Review chirp/" not in (await reviewer.get(APPLY)).text
        assert "Expired" in (await winner.get(f"{APPLY}?application={won_id}")).text
        assert (await reviewer.get(f"{APPLY}?application={won_id}")).status == 404
        assert (await loser.submit(*lost, lost_repo)).status == 303
        assert (await loser.command("withdraw", application_id=lost[0])).status == 303
        assert "Withdrawn" in (await loser.get(f"{APPLY}?application={lost[0]}")).text

        draft_id, proof = await loser.draft(lost_repo)
        provider.publish_proof(lost_repo, proof)
        with psycopg.connect(database_url) as conn:
            conn.execute(
                "UPDATE project_applications SET proof_expires_at = now() WHERE id = %s",
                (draft_id,),
            )
        expired = await loser.submit(draft_id, proof, lost_repo)
        assert expired.status == 409 and "proof expired" in expired.text
        assert (await client.post("/api/namespaces", json={"id": "chirp"})).status == 201


def browser_provider_setup():
    install_provider(LocalProvider(Path(os.environ["ORRERY_TEST_PROOF_DIR"])))


@pytest.fixture
def paused_intake_env(monkeypatch, signin_env, provider):
    monkeypatch.setenv("ORRERY_PROJECT_APPLICATIONS", "0")
    reset_namespace_store()
    try:
        yield
    finally:
        configure_prefix_reservations(None)
        reset_namespace_store()


async def test_configured_writers_protect_claims_while_intake_is_paused(
    paused_intake_env, example_app, database_url, provider
):
    from listings import job
    from listings.store import InMemoryListingStore
    from projects.applications import Actor, ProjectApplications
    from projects.reservations import prefix_reservation_writer

    actor = Actor(GitHubIdentity.issuer, SUBJECT)
    with prefix_reservation_writer() as claims:
        assert claims is not None
        applications = ProjectApplications(claims)
        draft = applications.begin(actor, repo_id=11, owner_id=22, prefix="chirp")
        provider.publish_proof(REPO, draft.challenge)
        proof = ProjectSource().verify_proof(
            REPO,
            repo_id=11,
            owner_id=22,
            prefix="chirp",
            commit=COMMIT,
            challenge=draft.challenge,
        )
        applications.submit(actor, draft.application.id, proof)

    async with TestClient(example_app) as client:
        assert (await client.get(APPLY, headers={"Host": "sky.example"})).status == 404
        blocked = await client.post("/api/namespaces", json={"id": "chirp"})
        assert blocked.status == 400
        assert json.loads(blocked.text) == {"error": "prefix_unavailable"}

    configure_prefix_reservations(None)
    job.refetch_known(store=InMemoryListingStore())
    with prefix_reservation_writer() as claims:
        assert claims is not None
        with claims.store.transaction() as tx:
            assert tx.has_project_prefix("chirp", claims.clock())


@pytest.mark.parametrize("value", ["0", "001", "-5", "1,2", "22 ", " 22", "٢٢", "owner", "1" * 21])
def test_first_party_owner_setting_rejects_ambiguous_values(value):
    with pytest.raises(ValueError, match="ORRERY_PROJECT_FIRST_PARTY_OWNER_ID"):
        ApplicationRoutes.from_env({"ORRERY_PROJECT_FIRST_PARTY_OWNER_ID": value}, None)
