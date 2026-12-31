"""PostgreSQL acceptance for three published namespaces across two maintainers."""

import json
from dataclasses import dataclass

import pytest
from chirp.testing import TestClient

from catalog.models import ResolveRecord
from catalog.store import CATALOG, configure_project_publication
from listings.fetch import PublicHTTPSResponse
from listings.store import InMemoryListingStore
from projects.applications import Actor, ProjectApplications
from projects.claims import ClaimError, PrefixClaims
from projects.publication import ProjectPublication
from projects.source import ProjectSource
from projects.store import PostgresClaimStore
from tests.test_project_identity import database_url as database_url
from tests.test_project_publication import APPROVE
from tests.test_project_source import (
    ALPHA,
    COMMIT,
    FIRST,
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
from tests.test_public_journey import Links
from tests.test_sky_map import SkyLinks
from tests.test_star_list import CatalogLinks

pytestmark = pytest.mark.issue(620)
FIRST_MAINTAINER = Actor("github", "100")
SECOND_MAINTAINER = Actor("github", "101")
REVIEWER = Actor("github", "102", reviewer=True)
PRIVATE_STAR = ResolveRecord(
    name="private-portfolio/alpha",
    endpoint="https://private-portfolio.example/mcp",
    content_digest="sha256:" + "0" * 64,
    visibility="private",
)


@dataclass(frozen=True)
class Repository:
    full_name: str
    repo_id: int
    owner_id: int
    prefix: str
    maintainer: Actor

    @property
    def url(self):
        return f"https://github.com/{self.full_name}"

    @property
    def star(self):
        return f"{self.prefix}/alpha"

    @property
    def publisher(self):
        return f"https://{self.prefix}.example"

    @property
    def endpoint(self):
        return f"{self.publisher}/api/mcp"


REPOSITORIES = (
    Repository("example-observatory/first-kit", 11, 22, "clockwork", FIRST_MAINTAINER),
    Repository("example-observatory/second-kit", 12, 22, "telescope", FIRST_MAINTAINER),
    Repository("example-workshop/third-kit", 13, 33, "starlight", SECOND_MAINTAINER),
)


class Provider:
    def __init__(self):
        self.github = {}
        self.consent_documents = {}

    def fetch(self, url, *, max_bytes, timeout):
        body = self.github[url]
        assert 0 < timeout <= 8 and len(body) <= max_bytes
        return body

    def consent(self, url, *, timeout):
        assert 0 < timeout <= 8
        return PublicHTTPSResponse(200, self.consent_documents[url])

    def add_repository(self, project):
        api = f"https://api.github.com/repos/{project.full_name}"
        identity = repo(
            id=project.repo_id,
            full_name=project.full_name,
            owner={"id": project.owner_id, "login": project.full_name.split("/")[0]},
        )
        self.github[api] = json_bytes(identity.body)

    def add_pinned_files(self, project, challenge):
        api = f"https://api.github.com/repos/{project.full_name}"
        document = manifest(ALPHA, prefix=project.prefix)
        star = listing("alpha", name=project.star, endpoint=project.endpoint)
        proof = challenge.encode()
        resources = (
            head(),
            git_commit(),
            root(),
            tree(
                ORRERY,
                metadata("namespace-proof.txt", PROOF, proof),
                metadata("project.json", MANIFEST, document),
                entry("stars", STARS),
            ),
            blob(PROOF, proof),
            blob(MANIFEST, document),
            tree(STARS, metadata("alpha.json", FIRST, star)),
            blob(FIRST, star),
        )
        self.github.update({api + item.path: json_bytes(item.body) for item in resources})
        self.consent_documents[
            f"{project.publisher}/.well-known/orrery-project/{project.star}.json"
        ] = json_bytes(
            {"repo_id": project.repo_id, "name": project.star, "endpoint": project.endpoint}
        )


def submit_release(applications, publication, provider, project):
    provider.add_repository(project)
    source = publication.source
    identity = source.repository_identity(project.url)
    draft = applications.begin(
        project.maintainer,
        repo_id=identity.repo_id,
        owner_id=identity.owner_id,
        prefix=project.prefix,
    )
    provider.add_pinned_files(project, draft.challenge)
    proof = source.verify_proof(
        project.url,
        repo_id=project.repo_id,
        owner_id=project.owner_id,
        prefix=project.prefix,
        commit=COMMIT,
        challenge=draft.challenge,
    )
    app_id = draft.application.id
    assert applications.submit(project.maintainer, app_id, proof).state == "pending"
    assert applications.approve(REVIEWER, app_id, reviewed_commit=COMMIT).state == "approved"
    return publication.submit(project.maintainer, app_id, COMMIT)


async def assert_public_projects(client, published):
    directory = await client.get("/projects")
    assert directory.status == 200
    links = Links(directory.text).destinations
    for project in REPOSITORIES:
        assert (f"/projects/{project.prefix}" in links) == (project in published)
        assert (project.url in links) == (project in published)
    assert PRIVATE_STAR.namespace not in directory.text

    gaze = await client.get("/api/gaze/search?q=alpha")
    assert gaze.status == 200
    names = {hit["name"] for hit in json.loads(gaze.text)["hits"]}
    assert names & {project.star for project in REPOSITORIES} == {
        project.star for project in published
    }
    assert PRIVATE_STAR.name not in names


async def assert_scoped_stars(client, prefix, names):
    scoped = await client.get(f"/stars?project={prefix}")
    assert scoped.status == 200
    assert CatalogLinks(scoped.text).rows == [f"/star/{name}" for name in names]

    sky = await client.get(f"/stars?view=map&project={prefix}")
    assert sky.status == 200
    assert list(SkyLinks(sky.text).planets) == names


async def test_repository_portfolio_publishes_isolated_namespaces(database_url, example_app):
    provider = Provider()
    async with TestClient(example_app) as client:
        records, previous = CATALOG.all(), CATALOG._projects
        claims = PrefixClaims(
            PostgresClaimStore(database_url),
            has_canonical_prefix=lambda prefix: bool(CATALOG.public_stars(prefix)),
            has_private_prefix=lambda prefix: prefix == PRIVATE_STAR.namespace,
        )
        applications = ProjectApplications(claims)
        publication = ProjectPublication(
            claims,
            source=ProjectSource(provider.fetch),
            consent_transport=provider.consent,
            listings=InMemoryListingStore(),
        )
        CATALOG.reload((*records, PRIVATE_STAR))
        configure_project_publication(publication)
        try:
            releases = [
                submit_release(applications, publication, provider, project)
                for project in REPOSITORIES
            ]
            first, second, third = releases
            for release in (first, second):
                approved = publication.decide(
                    REVIEWER, release.application_id, release.generation, **APPROVE
                )
                assert approved.state == "approved"
            assert [
                app.id for app in publication.queue(REVIEWER).applications
            ] == [third.application_id]
            assert {app.id for app in publication.managed(FIRST_MAINTAINER).applications} == {
                first.application_id, second.application_id
            }
            assert [
                app.id for app in publication.managed(SECOND_MAINTAINER).applications
            ] == [third.application_id]
            for manager, other in ((FIRST_MAINTAINER, third), (SECOND_MAINTAINER, first)):
                with pytest.raises(ClaimError, match="application_not_found"):
                    publication.current(manager, other.application_id)

            pending = REPOSITORIES[-1]
            assert third.state == "pending"
            await assert_public_projects(client, REPOSITORIES[:2])
            await assert_scoped_stars(client, pending.prefix, [])
            assert (await client.get(f"/projects/{pending.prefix}")).status == 404
            assert (await client.get(f"/api/resolve?name={pending.star}")).status == 404

            approved = publication.decide(
                REVIEWER, third.application_id, third.generation, **APPROVE
            )
            assert approved.state == "approved"
            await assert_public_projects(client, REPOSITORIES)
            assert (await client.get("/api/resolve?name=alpha")).status == 404
            await assert_scoped_stars(client, PRIVATE_STAR.namespace, [])

            for project, release in zip(REPOSITORIES, releases, strict=True):
                active = publication.current(project.maintainer, release.application_id).active
                assert active.generation == release.generation
                detail = await client.get(f"/projects/{project.prefix}")
                assert detail.status == 200
                detail_links = Links(detail.text).destinations
                assert {project.url, f"/star/{project.star}"} <= detail_links
                assert detail_links.isdisjoint(
                    f"/star/{other.star}" for other in REPOSITORIES if other != project
                )
                await assert_scoped_stars(client, project.prefix, [project.star])

                response = await client.get(f"/api/resolve?name={project.star}")
                assert response.status == 200
                result = json.loads(response.text)
                assert (result["name"], result["endpoint"], result["listing_url"]) == (
                    project.star, project.endpoint, project.url
                )
        finally:
            configure_project_publication(previous)
            CATALOG.reload(records)
