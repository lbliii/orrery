"""Verify public catalog coverage and deterministic planet identity."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest
from chirp.testing import TestClient

from catalog import CATALOG, ResolveRecord
from catalog.planet import planet_surface
from catalog.project_directory import planet_groups, public_stars

pytestmark = pytest.mark.issue(555)


def test_planet_marks_cover_the_live_catalog(example_app) -> None:
    expected = {record.name for record in public_stars() if record.namespace}
    groups = planet_groups()
    planets = [planet for group in groups for planet in group]
    assert len(planets) == len(expected)
    assert {planet["name"] for planet in planets} == expected
    assert len({planet["surface"] for planet in groups[0]}) == 7
    assert len({planet["surface"] for planet in planets}) == 7
    assert all(len(group) <= 7 for group in groups)


def test_marks_follow_qualified_names_across_processes() -> None:
    names = ["orrery/world-time", "workshop/world-time", "orrery/other-star"]
    command = [
        sys.executable,
        "-c",
        "import sys; from catalog.planet import planet_surface;"
        " print(*(planet_surface(name) for name in sys.argv[1:]))",
        *names,
    ]
    expected = " ".join(map(planet_surface, names))
    for seed in ("5", "888"):
        result = subprocess.check_output(command, env={**os.environ, "PYTHONHASHSEED": seed})
        assert result.decode().strip() == expected


async def test_home_handles_zero_and_one_visible_star(example_app) -> None:
    def record(name: str, **kwargs) -> ResolveRecord:
        return ResolveRecord(name=name, endpoint="mcp://example.test", content_digest="d", **kwargs)

    hidden = (
        record("private/unlisted", visibility="private"),
        record("sky/pending", index_tier="newcomer"),
        record("sky/workflow", kind="constellation"),
    )
    star = record("sky/found", description="<script>purpose</script>")
    original = CATALOG.all()
    try:
        async with TestClient(example_app) as client:
            CATALOG.reload(hidden)
            empty = await client.get("/")
            assert empty.status == 200
            assert "Published Stars will appear here." in empty.text
            assert "data-dial-planet=" not in empty.text

            CATALOG.reload((*hidden, star))
            one = await client.get("/")
            assert one.status == 200
            assert one.text.count("data-dial-planet=") == 1
            assert "data-dial-pagination" not in one.text
            assert 'href="/star/sky/found"' in one.text
            assert "&lt;script&gt;purpose&lt;/script&gt;" in one.text
            assert star.description not in one.text
            assert all(record.name not in one.text for record in hidden)
    finally:
        CATALOG.reload(original)
