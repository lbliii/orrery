"""The overview leads with real, public teaching Stars."""

from __future__ import annotations

import pytest
from chirp.testing import TestClient

from discovery import TEACHING_TRIO


@pytest.mark.issue(603)
async def test_product_overview_examples_use_public_star_records(example_app) -> None:
    async with TestClient(example_app) as client:
        response = await client.get("/product")
        assert response.status == 200
        for teaching in TEACHING_TRIO:
            name = teaching["star"]
            href = f"/star/{name}"
            assert f'href="{href}"' in response.text
            detail = await client.get(href)
            assert detail.status == 200
            assert name in detail.text
        assert 'href="/how-it-works"' in response.text
        assert 'href="/connect"' in response.text
        assert 'href="/constellations?name=orrery/stale-proof"' in response.text
        assert 'href="/product" aria-current="page"' in response.text
