"""Public navigation and exact Skill DNS contracts over HTTP."""

from __future__ import annotations

import json
from dataclasses import replace
from html.parser import HTMLParser
from urllib.parse import urlencode

import pytest
from chirp.testing import TestClient

from auth import issue_caller_token, reset_token_store
from catalog import CATALOG, ResolveRecord
from namespaces import store as namespace_store

pytestmark = pytest.mark.issue(547)

WORLD_TIME = "orrery/world-time"
DETAIL = f"/star/{WORLD_TIME}"
RESOLVE = f"/resolve?name={WORLD_TIME}"


class Links(HTMLParser):
    """Read link destinations without depending on HTML serialization."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.destinations: set[str] = set()
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        href = dict(attrs).get("href")
        if tag == "a" and href:
            self.destinations.add(href)


async def test_public_star_links_reach_the_canonical_record(example_app) -> None:
    async with TestClient(example_app) as client:
        home = await client.get("/")
        assert home.status == 200
        assert {"/gaze", "/stars", "/resolve"} <= Links(home.text).destinations

        for browse_url in ("/stars", "/gaze?intent=world-time", "/resolve"):
            browse = await client.get(browse_url)
            assert browse.status == 200, browse_url
            assert DETAIL in Links(browse.text).destinations, browse_url

        canonical = await client.get(DETAIL)
        legacy = await client.get(f"/stars?name={WORLD_TIME}")
        for detail in (canonical, legacy):
            assert detail.status == 200
            assert {"/stars", RESOLVE} <= Links(detail.text).destinations

        resolve = await client.get(RESOLVE)
        api = await client.get(f"/api/resolve?name={WORLD_TIME}")

    assert resolve.status == api.status == 200
    record = json.loads(resolve.text)
    assert record["name"] == WORLD_TIME
    assert record["visibility"] == "public"
    assert record["endpoint"].endswith("/stars/world-time/mcp")
    assert record["content_digest"].startswith("sha256:")
    assert record.items() <= json.loads(api.text).items()


@pytest.mark.parametrize("route", ["/resolve", "/api/resolve"])
@pytest.mark.parametrize("name", ["orrery/world-tim", "orrery/world-time@0.0.0"])
async def test_exact_resolve_rejects_near_names_and_mismatched_pins(
    example_app, route: str, name: str
) -> None:
    async with TestClient(example_app) as client:
        response = await client.get(f"{route}?{urlencode({'name': name})}")

    assert response.status == 404
    assert json.loads(response.text) == {"error": "not_found", "name": name}


async def test_private_records_stay_out_of_public_browse_and_discovery(example_app) -> None:
    private_star = ResolveRecord(
        name="example/hidden-clock",
        endpoint="mcp://example.invalid/hidden-clock",
        content_digest="sha256:" + "0" * 64,
        description="Synthetic private clock",
        visibility="private",
    )
    private_constellation = "acme/release-gate"

    async with TestClient(example_app) as client:
        records = CATALOG.all()
        assert any(r.name == private_constellation and r.visibility == "private" for r in records)
        CATALOG.reload((*records, private_star))
        try:
            for route, hidden in (
                ("/stars", (private_star.name,)),
                ("/constellations", (private_constellation,)),
                ("/resolve", (private_star.name, private_constellation)),
            ):
                response = await client.get(route)
                assert response.status == 200, route
                for name in hidden:
                    assert name not in response.text, route

            for query in (private_star.name, private_constellation):
                response = await client.get(f"/api/gaze/search?{urlencode({'q': query})}")
                assert response.status == 200
                assert json.loads(response.text)["hits"] == []
        finally:
            CATALOG.reload(records)


@pytest.mark.issue(558)
async def test_gaze_keeps_private_scopes_out_of_full_pages_and_fragments(
    example_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    reset_token_store()
    monkeypatch.setattr(namespace_store, "_configured", namespace_store.InMemoryNamespaceStore())
    namespace_store.register_namespace("example", caller_allowlist=("agent:test",))
    private_constellation = ResolveRecord(
        name="example/hidden-journey",
        kind="constellation",
        endpoint="mcp://example.invalid/hidden-journey",
        content_digest="sha256:" + "0" * 64,
        visibility="private",
        tools=("hidden-operation",),
    )
    private_star = replace(
        private_constellation,
        kind="star",
        name="example/hidden-clock",
        constellation_memberships=(private_constellation.name,),
    )
    hidden = (
        private_star.name,
        private_constellation.name,
        private_constellation.endpoint,
        "example namespace",
        "hidden-operation",
    )

    async with TestClient(example_app) as client:
        records = CATALOG.all()
        CATALOG.reload(
            (
                private_constellation,
                private_star,
                *(
                    replace(r, constellation_memberships=(private_constellation.name,))
                    if r.name == WORLD_TIME
                    else r
                    for r in records
                ),
            )
        )
        try:
            for target in (
                "/gaze?intent=world-time",
                "/gaze?intent=world-time&node=example",
                "/gaze?intent=world-time&node=docs",
            ):
                for headers in ({}, {"HX-Request": "true"}):
                    response = await client.get(target, headers=headers)
                    assert response.status == 200, target
                    assert DETAIL in Links(response.text).destinations, target
                    assert all(value not in response.text for value in hidden), target

            for headers in ({}, {"HX-Request": "true"}):
                scoped = await client.get(
                    "/gaze?node=example",
                    headers={
                        **headers,
                        "Authorization": f"Bearer {issue_caller_token('agent:test').access_token}",
                    },
                )
                assert scoped.status == 200
                assert private_star.href in Links(scoped.text).destinations

            public = await client.get(DETAIL)
            assert public.status == 200
            assert private_constellation.href not in Links(public.text).destinations
            private = await client.get(private_star.href)
            assert private.status == 404
            allowed = await client.get(
                private_star.href,
                headers={
                    "Authorization": f"Bearer {issue_caller_token('agent:test').access_token}"
                },
            )
            assert allowed.status == 200
            assert private_constellation.href in Links(allowed.text).destinations
        finally:
            CATALOG.reload(records)
