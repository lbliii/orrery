"""The harness guide links the actual receipt, billing and publishing surfaces."""

from __future__ import annotations

import pytest
from chirp.testing import TestClient


@pytest.mark.issue(603)
async def test_for_harnesses_retains_integration_and_listing_reference(example_app) -> None:
    async with TestClient(example_app) as client:
        response = await client.get("/for-harnesses")
        assert response.status == 200
        assert 'href="/for-harnesses" aria-current="page"' in response.text
        assert 'href="/connect#get-listed"' in response.text
        assert "index_ping" in response.text
        connect = await client.get("/connect")
        assert connect.status == 200
        assert 'id="get-listed"' in connect.text
        assert "index_ping" in connect.text
        assert 'href="/llms-full.txt"' in response.text
        assert "tree-handling-rim.md" in response.text


@pytest.mark.issue(603)
async def test_for_harnesses_evidence_and_policy_link_to_public_examples(example_app) -> None:
    async with TestClient(example_app) as client:
        response = await client.get("/for-harnesses")
        assert response.status == 200
        text = response.text
        assert "resolved content digest" in text
        assert "original signed Envelope" in text
        assert "prepaid hold before calling" in text
        for path in (
            "/receipts",
            "/pricing",
            "/star/orrery/source-watch",
            "/constellations?name=orrery/stale-proof",
        ):
            assert f'href="{path}"' in text
            assert (await client.get(path)).status == 200
