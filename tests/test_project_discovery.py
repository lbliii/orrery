"""Acceptance for shared discovery of reviewed public projects."""

import json
from contextlib import asynccontextmanager

import pytest
from chirp.testing import TestClient

from catalog.models import ResolveRecord
from catalog.project_directory import project_directory, public_stars
from catalog.store import CATALOG, configure_project_publication
from listings.schema import parse_listing
from projects.claims import PrefixClaims
from projects.publication import ProjectPublication
from projects.source import ReleasePreview, RepositoryIdentity, StarPreview

pytestmark = pytest.mark.issue(554)
CHIRP_SOURCE = "https://github.com/example-tools/chirp"
KIDA_SOURCE = "https://github.com/example-tools/kida"
SKYLINE_SOURCE = "https://github.com/other-tools/skyline"
HIDDEN = (
    "sample-vault",
    "unlisted-clock",
    "awaiting-review",
    "declined-entry",
    "suppressed-tool",
)


def _release(repository, repo_id, owner_id, prefix, *short_names):
    stars = tuple(
        StarPreview(
            path=f".orrery/stars/{short}.json",
            listing=parse_listing(
                json.dumps(
                    {
                        "spec": "orrery-listing/0.2",
                        "kind": "endpoint",
                        "name": f"{prefix}/{short}",
                        "endpoint": f"https://{prefix}.example/{short}/mcp",
                        "summary": f"{prefix} {short} Star",
                        "use_when": ["Try the Star"],
                        "tools": ["check"],
                    }
                ).encode()
            ),
            consent_url=f"https://{prefix}.example/.well-known/{short}.json",
        )
        for short in short_names
    )
    return ReleasePreview(
        RepositoryIdentity(repo_id, owner_id, repository, "main"),
        prefix,
        "1" * 40,
        "1" * 40,
        "2" * 64,
        stars,
    )


class _PublicationStore:
    def __init__(self):
        self.approved = (
            _release(CHIRP_SOURCE, 11, 22, "chirp", "quickstart", "router", "suppressed-tool"),
            _release(KIDA_SOURCE, 12, 22, "kida", "quickstart"),
            _release(SKYLINE_SOURCE, 13, 33, "skyline", "weather"),
            _release("https://github.com/other-tools/account", 16, 33, "account", "profile"),
            _release("https://github.com/other-tools/review", 17, 33, "review", "notes"),
            _release("https://github.com/other-tools/apply", 18, 33, "apply", "guide"),
        )
        self.pending = _release(
            "https://github.com/example-tools/awaiting-review", 14, 22, "awaiting-review", "preview"
        )
        self.rejected = _release(
            "https://github.com/other-tools/declined-entry", 15, 33, "declined-entry", "preview"
        )

    def eligible_releases(self, _now):
        return tuple(
            (
                preview.identity.repository,
                preview,
                frozenset(
                    star.name for star in preview.stars if star.name != "chirp/suppressed-tool"
                ),
            )
            for preview in self.approved
        )


def seed_project_discovery() -> None:
    """Populate local acceptance with fictional public and private entries."""
    store = _PublicationStore()
    claims = PrefixClaims(
        store, has_canonical_prefix=lambda _: False, has_private_prefix=lambda _: False
    )
    private_star = ResolveRecord(
        name="sample-vault/unlisted-clock",
        endpoint="https://sample-vault.example/unlisted-clock",
        content_digest="sha256:" + "0" * 64,
        visibility="private",
    )
    CATALOG.reload((*CATALOG.all(), private_star))
    configure_project_publication(ProjectPublication(claims))


@asynccontextmanager
async def discovery_client(app):
    async with TestClient(app) as client:
        records = CATALOG.all()
        publication = CATALOG._projects
        seed_project_discovery()
        try:
            yield client
        finally:
            configure_project_publication(publication)
            CATALOG.reload(records)


def _visible_only(response):
    assert response.status == 200
    assert all(marker not in response.text for marker in HIDDEN)
    return response.text


async def test_directory_and_scoped_stars_use_eligible_counts(example_app):
    async with discovery_client(example_app) as client:
        projects = {project["namespace"]: project for project in project_directory()}
        for namespace, url, count in (
            ("chirp", CHIRP_SOURCE, 2),
            ("kida", KIDA_SOURCE, 1),
            ("skyline", SKYLINE_SOURCE, 1),
        ):
            project = projects[namespace]
            assert (project["source_url"], project["star_count"]) == (url, count)
            assert len(public_stars(namespace)) == count
        assert all(marker not in json.dumps(projects) for marker in HIDDEN)
        for prefix in ("account", "apply", "review"):
            assert projects[prefix]["href"] == f"/stars?project={prefix}"
            scoped = _visible_only(await client.get(projects[prefix]["href"]))
            assert f"Browse Stars in {prefix}" in scoped


        catalog = _visible_only(await client.get("/stars"))
        assert "chirp/quickstart" in catalog and "kida/quickstart" in catalog
        for prefix, other, count in (("chirp", "kida", "2 Stars"), ("kida", "chirp", "1 Star")):
            scoped = _visible_only(await client.get(f"/stars?project={prefix}"))
            assert f"Browse Stars in {prefix}" in scoped
            assert "Browse all Stars" in scoped
            assert f"{prefix}/quickstart" in scoped
            assert f"{other}/quickstart" not in scoped
            assert f'aria-live="polite">{count}</p>' in scoped

        unknown = _visible_only(await client.get("/stars?project=awaiting-review"))
        assert 'aria-live="polite">0 Stars</p>' in unknown
        assert "data-star-row data-search" not in unknown
        assert (await client.get("/stars?name=orrery/world-time")).status == 200


async def test_gaze_scopes_full_pages_fragments_and_agent_results(example_app):
    async with discovery_client(example_app) as client:

        gaze = _visible_only(await client.get("/gaze?intent=quickstart"))
        assert "chirp/quickstart" in gaze and "kida/quickstart" in gaze

        for prefix, other in (("chirp", "kida"), ("kida", "chirp")):
            for headers in ({}, {"HX-Request": "true"}):
                scoped = _visible_only(
                    await client.get(f"/gaze?node={prefix}&intent=quickstart", headers=headers)
                )
                assert f"{prefix}/quickstart" in scoped and f"{other}/quickstart" not in scoped
            match = await client.get(f"/api/gaze/match?node={prefix}&intent=quickstart")
            assert [hit["name"] for hit in json.loads(_visible_only(match))["hits"]] == [
                f"{prefix}/quickstart"
            ]

        for headers in ({}, {"HX-Request": "true"}):
            unknown = _visible_only(await client.get("/gaze?node=awaiting-review", headers=headers))
            assert "No results in this scope" in unknown
            assert "Search the public sky" in unknown
            assert "orrery/world-time" not in unknown
            assert "chirp/quickstart" not in unknown
        unknown = await client.get("/api/gaze/search?node=awaiting-review&q=quickstart")
        assert json.loads(unknown.text)["hits"] == []


async def test_resolve_preserves_exact_names_and_pins(example_app):
    async with discovery_client(example_app) as client:

        results = {}
        for name in ("chirp/quickstart", "kida/quickstart"):
            result = json.loads(_visible_only(await client.get(f"/api/resolve?name={name}")))
            assert result["name"] == name
            assert result["oracle_ok"] is False
            assert result["provider_card"]["connection_route"] == "direct-mcp"
            pin = await client.get(f"/api/resolve?name={name}@{result['content_digest']}")
            assert json.loads(_visible_only(pin)) == result
            results[name] = result["endpoint"]
        assert len(set(results.values())) == 2

        for miss in (
            "quickstart",
            "unknown/quickstart",
            "chirp/quickstart@unmatched",
            "awaiting-review/preview",
            "declined-entry/preview",
            "chirp/suppressed-tool",
        ):
            response = await client.get(f"/api/resolve?name={miss}")
            assert response.status == 404
            assert json.loads(response.text)["error"] == "not_found"
