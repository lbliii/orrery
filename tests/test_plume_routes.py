"""Verify the Plume directory and its boundary with Chirp routes."""

from __future__ import annotations

import re
from html import escape

import pytest
from chirp.testing import TestClient

from catalog import CATALOG, ResolveRecord

pytestmark = pytest.mark.issue(551)
PROJECTS = "/projects"
DETAIL = "/star/orrery/world-time"


async def test_directory_links_to_live_stars_and_host_routes(example_app) -> None:
    async with TestClient(example_app) as client:
        directory = await client.get(PROJECTS)
        assert directory.status == 200
        assert directory.header("Cache-Control") == "no-store"
        assert "<h1>Projects</h1>" in directory.text
        assert '<a href="/projects" aria-current="page">Projects</a>' in directory.text
        expected = {
            record.href
            for record in CATALOG.public_records()
            if record.kind == "star" and record.namespace and not record.index_tier
        }
        hrefs = set(re.findall(r'href="(/[^"]*)"', directory.text))
        assert {href for href in hrefs if href.startswith("/star/")} == expected
        detail = await client.get(DETAIL)
        assert detail.status == 200
        assert 'href="/stars" aria-current="location"' in detail.text
        assert 'href="/projects"' in detail.text
        for href in sorted(hrefs - expected - {PROJECTS}):
            response = await client.get(href)
            assert response.status == 200, href


async def test_project_slot_swaps_and_cross_layout_navigation(example_app) -> None:
    async with TestClient(example_app) as client:
        headers = {"HX-Request": "true", "HX-Target": "plume-slot-0"}
        partial = await client.get(
            PROJECTS, headers={**headers, "HX-Current-URL": "http://test/projects"}
        )
        assert partial.status == 200
        assert "<!doctype html>" not in partial.text
        assert "<h1>Projects</h1>" in partial.text
        assert 'id="plume-nav-0" hx-swap-oob="true"' in partial.text
        assert 'href="/projects" aria-current="page"' in partial.text
        assert set(partial.header("Vary").split(", ")) >= set(headers) | {"HX-Current-URL"}

        legacy = await client.get(
            PROJECTS, headers={**headers, "HX-Current-URL": "http://test/stars"}
        )
        assert legacy.header("HX-Redirect") == PROJECTS

        restore = await client.get(
            PROJECTS, headers={**headers, "HX-History-Restore-Request": "true"}
        )
        assert "<!doctype html>" in restore.text
        assert 'href="/projects" aria-current="page"' in restore.text


def _record(name: str, **kwargs) -> ResolveRecord:
    return ResolveRecord(name=name, endpoint="mcp://example.test", content_digest="d", **kwargs)


async def test_directory_updates_from_public_eligible_records_and_escapes_html(example_app) -> None:
    payload = '<script data-test="directory">alert(1)</script>'
    public = _record("field-guide/check", description=payload, capability_families=("data",))
    other_project = _record("workshop/check", capability_families=("data",))
    hidden = (
        _record("private-example/unlisted", visibility="private"),
        _record("new-example/pending", index_tier="newcomer"),
        _record("graph-example/policy", kind="constellation"),
    )
    async with TestClient(example_app) as client:
        original = CATALOG.all()
        try:
            CATALOG.reload(hidden)
            empty = await client.get(PROJECTS)
            assert empty.status == 200
            assert "No public projects yet" in empty.text
            assert all(record.name.partition("/")[0] not in empty.text for record in hidden)

            CATALOG.reload((*hidden, public))
            one = await client.get(PROJECTS)
            assert one.status == 200
            assert "No public projects yet" not in one.text
            assert re.search(
                r'<h2 id="project-field-guide">\s*<a [^>]*href="/projects/field-guide"[^>]*>'
                r'\s*field-guide\s*<',
                one.text,
            )
            assert 'class="project-count">1 Star</p>' in one.text
            assert public.href in one.text
            assert escape(payload) in one.text.replace("&#34;", "&quot;")
            assert payload not in one.text
            for record in hidden:
                assert record.name.partition("/")[0] not in one.text

            CATALOG.reload((*hidden, public, other_project))
            multiple = await client.get(PROJECTS)
            assert re.search(
                r'<h2 id="project-workshop">\s*<a [^>]*href="/projects/workshop"[^>]*>'
                r'\s*workshop\s*<',
                multiple.text,
            )
            assert multiple.text.count(f'href="{public.href}"') == 1
            assert multiple.text.count(f'href="{other_project.href}"') == 1

            stars = await client.get("/stars")
            assert stars.status == 200
            assert public.href in stars.text
            assert other_project.href in stars.text
            assert all(record.href not in stars.text for record in hidden)
        finally:
            CATALOG.reload(original)
