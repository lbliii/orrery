"""HTTP acceptance for the paged Stars catalog and its results fragment."""

from contextlib import asynccontextmanager
from dataclasses import dataclass
from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from chirp.testing import TestClient

from catalog.models import ResolveRecord
from catalog.store import CATALOG, configure_project_publication
from tests.test_public_journey import Links

pytestmark = pytest.mark.issue(556)
LATE = "/star/zenith/observe-399"
PROJECTS = ("atlas", "beacon", "zenith")
INELIGIBLE = ("private-sample", "newcomer-sample", "constellation-sample")


def synthetic_records() -> tuple[ResolveRecord, ...]:
    records = []
    for i in range(1200):
        project, short = PROJECTS[i // 400], f"observe-{i % 400:03}"
        eligibility = i % 12
        if eligibility < 3:
            project = INELIGIBLE[eligibility]
            short = f"restricted-{i:04}"
        families = (
            ("data", "document_processing"),
            ("document_processing",),
            ("data",),
            ("time_and_date",),
        )
        records.append(
            ResolveRecord(
                name=f"{project}/{short}",
                endpoint="https://example.test/mcp",
                content_digest="fixture",
                description="A recorded observation" if i < 1199 else "A late sky signal",
                tools=("observe",),
                visibility="private" if eligibility == 0 else "public",
                kind="constellation" if eligibility == 2 else "star",
                index_tier={1: "newcomer", 3: "project"}.get(eligibility),
                capability_families=("security",) if eligibility < 3 else families[i % 4],
                price_per_call="$0.01" if i % 5 == 0 else None,
                freshness="live_at_call" if i % 7 else None,
                oracle_ok=i % 6 != 3,
                constellation_memberships=("atlas/sample-flow",) if i % 5 else (),
            )
        )
    return tuple(records)


@dataclass
class SyntheticProjectSource:
    records: tuple[ResolveRecord, ...]

    def public_records(self) -> tuple[ResolveRecord, ...]:
        return self.records


def seed_star_list() -> None:
    # Reverse insertion order so a passing sort test cannot rely on input order.
    records = synthetic_records()[::-1]
    CATALOG.reload(records)
    configure_project_publication(
        SyntheticProjectSource(tuple(r for r in records if r.index_tier == "project"))
    )


@asynccontextmanager
async def stars_client(example_app):
    async with TestClient(example_app) as client:
        original = CATALOG.all()
        publication = CATALOG._projects
        seed_star_list()
        try:
            yield client
        finally:
            configure_project_publication(publication)
            CATALOG.reload(original)


class CatalogLinks(Links):
    def __init__(self, text: str):
        self.rows = []
        self.pages = {}
        super().__init__(text)

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        attributes = dict(attrs)
        if tag != "a":
            return
        if "data-star-row" in attributes:
            self.rows.append(attributes["href"])
        if attributes.get("rel") in {"prev", "next"}:
            self.pages[attributes["rel"]] = attributes["href"]


async def test_catalog_pages_are_bounded_complete_and_public(example_app):
    async with stars_client(example_app) as client:
        href = "/stars"
        found = []
        page = 0
        while href:
            response = await client.get(href)
            assert response.status == 200
            assert 'data-result-count aria-live="polite">900 Stars</p>' in response.text
            assert not any(name in response.text for name in INELIGIBLE)
            links = CatalogLinks(response.text)
            assert len(links.rows) == 60
            assert response.text.count('class="discovery-planet" data-surface=') == 60
            assert ("prev" in links.pages) == (page > 0)
            assert (LATE in links.rows) == (page == 14)
            found.extend(links.rows)
            href = links.pages.get("next")
            page += 1
        assert page == 15
        assert found == sorted({r.href for r in synthetic_records() if eligible(r)})


def eligible(record: ResolveRecord) -> bool:
    return record.namespace in PROJECTS


async def test_combined_filters_use_the_full_scope_before_sorting_and_paging(example_app):
    async with stars_client(example_app) as client:
        filters = [
            ("project", "atlas"),
            ("q", "observation"),
            ("family", "data"),
            ("family", "document_processing"),
            ("live", "1"),
            ("verified", "1"),
            ("free", "1"),
            ("constellation", "1"),
            ("sort", "skill"),
        ]
        expected = sorted(
            r.href
            for r in synthetic_records()
            if r.namespace == "atlas"
            and r.freshness == "live_at_call"
            and r.oracle_ok
            and r.price_per_call is None
            and r.constellation_memberships
            and ({"document_processing", "data"} & set(r.capability_families))
        )
        assert 60 < len(expected) < 120
        href = "/stars?" + urlencode(filters)
        first = await client.get(href)
        assert f'aria-live="polite">{len(expected)} Stars</p>' in first.text
        links = CatalogLinks(first.text)
        assert links.rows == expected[:60]
        assert parse_qs(urlsplit(links.pages["next"]).query) == parse_qs(
            urlsplit(f"{href}&page=2").query
        )
        second = await client.get(links.pages["next"])
        links = CatalogLinks(second.text)
        assert links.rows == expected[60:]
        assert set(links.pages) == {"prev"}
        assert parse_qs(urlsplit(links.pages["prev"]).query) == parse_qs(urlsplit(href).query)
        assert f'aria-live="polite">{len(expected)} Stars</p>' in second.text

        sorted_href = "/stars?sort=skill&page=2"
        sorted_response = await client.get(sorted_href)
        expected = sorted(
            (r for r in synthetic_records() if eligible(r)), key=lambda r: (r.short_name, r.name)
        )
        assert CatalogLinks(sorted_response.text).rows == [r.href for r in expected[60:120]]


async def test_first_page_search_finds_the_last_page_in_all_render_modes(example_app):
    async with stars_client(example_app) as client:
        for q in ("zenith/observe-399", "LATE sky", "  late   sky  "):
            href = "/stars?" + urlencode({"q": q})
            first = await client.get(href)
            partial = await client.get(href, headers={"HX-Request": "true"})
            restored = await client.get(
                href, headers={"HX-Request": "true", "HX-History-Restore-Request": "true"}
            )
            for response in (first, partial, restored):
                assert response.status == 200
                assert CatalogLinks(response.text).rows == [LATE]
            assert 'aria-live="polite">1 Star</p>' in first.text
            assert 'aria-live="polite">1 Star</p>' in restored.text
            assert 'data-star-results data-count="1 Star"' in partial.text
            assert "<!DOCTYPE html>" not in partial.text
            assert "data-star-form" not in partial.text

        response = await client.get("/stars?q=Verified+Data&project=atlas")
        assert response.status == 200
        assert CatalogLinks(response.text).rows


async def test_empty_and_unknown_project_remain_empty_until_cleared(example_app):
    async with stars_client(example_app) as client:
        empty = await client.get("/stars?q=there+is+no+match")
        assert "data-star-empty" in empty.text
        assert CatalogLinks(empty.text).rows == []
        for project in (*INELIGIBLE, "missing"):
            scoped = await client.get(f"/stars?project={project}&q=observation&free=1")
            assert scoped.status == 200
            assert 'aria-live="polite">0 Stars</p>' in scoped.text
            assert "No Stars in this project" in scoped.text
            assert project not in scoped.text
            assert '<option value="!" selected>' in scoped.text
            assert CatalogLinks(scoped.text).rows == []
            assert "/stars?q=observation&free=1" in unescape(scoped.text)
        unknown_form = await client.get("/stars?project=%21&q=observation")
        assert CatalogLinks(unknown_form.text).rows == []
        unscoped = await client.get("/stars?q=observation&free=1")
        assert CatalogLinks(unscoped.text).rows
