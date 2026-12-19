"""Public navigation and exact Skill DNS contracts over HTTP."""

from __future__ import annotations

import json
from html.parser import HTMLParser
from urllib.parse import urlencode

import pytest
from chirp.testing import TestClient

from catalog import CATALOG, ResolveRecord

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
