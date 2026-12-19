"""Leaf #338 — /pricing public sky free-label honesty."""

from __future__ import annotations

import pytest
from chirp.testing import TestClient


@pytest.mark.issue(338)
class TestPricingPage:
    async def test_pricing_page_returns_200(self, example_app) -> None:
        async with TestClient(example_app) as client:
            r = await client.get("/pricing")
            assert r.status == 200

    async def test_pricing_distinguishes_catalog_label_from_future_terms(
        self, example_app
    ) -> None:
        async with TestClient(example_app) as client:
            r = await client.get("/pricing")
            text = r.text.lower()
            assert "catalog" in text
            assert "free" in text
            assert "each star and constellation shows its current price" in text
            assert "publishers can change prices in the future" in text

    async def test_pricing_points_to_connect(self, example_app) -> None:
        async with TestClient(example_app) as client:
            r = await client.get("/pricing")
            assert 'href="/connect"' in r.text
            assert "Connect MCP" in r.text

    async def test_pricing_does_not_claim_per_call_stripe(self, example_app) -> None:
        async with TestClient(example_app) as client:
            r = await client.get("/pricing")
            text = r.text.lower()
            assert "stripe handles the top-up" in text
            assert "each call uses the wallet balance" in text
            assert 'href="/wallet"' in r.text
            assert "/api/wallet/stripe/checkout" not in r.text
