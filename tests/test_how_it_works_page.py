"""The walkthrough follows one real public record from search to verification."""

from __future__ import annotations

import pytest
from chirp.testing import TestClient

_WALKTHROUGH = "/how-it-works"
_WORLD_TIME = "orrery/world-time"


@pytest.mark.issue(603)
async def test_how_it_works_keeps_live_walkthrough_links_and_bookmarks(example_app) -> None:
    async with TestClient(example_app) as client:
        response = await client.get(_WALKTHROUGH)
        assert response.status == 200
        assert 'href="/how-it-works" aria-current="page"' in response.text
        steps = ("gaze", "resolve", "call", "seal")
        anchors = [response.text.index(f'id="{step}"') for step in steps]
        assert anchors == sorted(anchors)
        for path in (
            "/gaze?intent=current+UTC+time",
            f"/resolve?q={_WORLD_TIME}",
            f"/star/{_WORLD_TIME}#example",
            "/receipts",
            "/.well-known/orrery/keys.json",
        ):
            assert f'href="{path}"' in response.text
            destination = await client.get(path.split("#", 1)[0])
            assert destination.status == 200


@pytest.mark.issue(603)
async def test_how_it_works_world_time_and_payment_contract(example_app) -> None:
    async with TestClient(example_app) as client:
        response = await client.get(_WALKTHROUGH)
        search = await client.get("/api/gaze/match?intent=current+UTC+time&node=public")
        assert _WORLD_TIME in {hit["name"] for hit in search.json["hits"]}
        resolved = await client.get(f"/api/resolve?name={_WORLD_TIME}")
        assert resolved.status == 200
        endpoint = "/stars/world-time/mcp"
        assert resolved.json["endpoint"].endswith(endpoint)
        assert endpoint in response.text
        assert "call_skill" in response.text
        assert "envelope_wire" in response.text
        assert "without settling payments" in response.text
        assert "POST /api/envelope/verify" in response.text
