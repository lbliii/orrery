"""Acceptance for the public weekly interest presentation and its gates."""

from contextlib import asynccontextmanager
from dataclasses import replace
from sys import modules

import pytest

from catalog.store import CATALOG, configure_project_publication
from sky.activity import WeeklyActivity, WeeklyTotal
from tests.test_sky_map import SkyLinks
from tests.test_star_list import (
    INELIGIBLE,
    CatalogLinks,
    SyntheticProjectSource,
    stars_client,
    synthetic_records,
)

pytestmark = pytest.mark.issue(563)
LATE_GAIN = "/star/atlas/observe-099"
FIXTURES = {
    "atlas/observe-003": WeeklyActivity(WeeklyTotal("complete", 42), WeeklyTotal("complete", 30)),
    "atlas/observe-004": WeeklyActivity(WeeklyTotal("complete", 90), WeeklyTotal("complete", 100)),
    "atlas/observe-005": WeeklyActivity(WeeklyTotal("complete", 0), WeeklyTotal("complete", 0)),
    "atlas/observe-006": WeeklyActivity(WeeklyTotal("unknown"), WeeklyTotal("unknown")),
    "atlas/observe-007": WeeklyActivity(WeeklyTotal("suppressed"), WeeklyTotal("complete", 30)),
    "atlas/observe-008": WeeklyActivity(WeeklyTotal("complete", 42), WeeklyTotal("unknown")),
    "atlas/observe-009": WeeklyActivity(WeeklyTotal("gap"), WeeklyTotal("complete", 30)),
    "atlas/observe-099": WeeklyActivity(WeeklyTotal("complete", 200), WeeklyTotal("complete", 30)),
}


def retire_fixture_star():
    name = LATE_GAIN.removeprefix("/star/")
    records = tuple(
        replace(row, visibility="private") if row.name == name else row
        for row in synthetic_records()
    )
    configure_project_publication(SyntheticProjectSource(
        tuple(row for row in records if row.index_tier == "project")
    ))
    CATALOG.reload(records)


class WeeklyFixture:
    def __init__(self):
        self.reads = []

    def top_resolved(self):
        return None

    def weekly(self, names):
        self.reads.append(names)
        assert not any(name.split("/")[0] in INELIGIBLE for name in names)
        return {name: FIXTURES[name] for name in names & FIXTURES.keys()}


@asynccontextmanager
async def activity_client(example_app, monkeypatch, *, enabled=True):
    monkeypatch.setenv("ORRERY_SHOW_WEEKLY_INTEREST", "1" if enabled else "0")
    fixture = WeeklyFixture()
    monkeypatch.setattr(modules["orrery_app_under_test"], "resolve_activity", fixture)
    async with stars_client(example_app) as client:
        yield client, fixture


async def test_display_off_ignores_activity_parameters_and_preserves_navigation(
    example_app, monkeypatch
):
    async with activity_client(example_app, monkeypatch, enabled=False) as (client, fixture):
        identity = await client.get("/stars?project=atlas")
        attempted = await client.get("/stars?project=atlas&activity=weekly&sort=gain")
        assert identity.status == attempted.status == 200
        assert CatalogLinks(identity.text).rows == CatalogLinks(attempted.text).rows
        assert "Weekly interest" not in attempted.text
        assert 'class="discovery-planet" data-surface=' in attempted.text
        href = SkyLinks(attempted.text).actions["star-map-link"]
        assert href == "/stars?project=atlas&view=map"
        mapped = await client.get(href)
        assert SkyLinks(mapped.text).actions["sky-list-link"].startswith("/stars?project=atlas")
        assert not fixture.reads


async def test_sizes_coverage_and_numbers_in_both_views(example_app, monkeypatch):
    async with activity_client(example_app, monkeypatch) as (client, fixture):
        identity = await client.get("/stars?project=atlas")
        assert identity.status == 200
        assert "Identity only" in identity.text and "Weekly interest" in identity.text
        assert "data-activity-readout" not in identity.text
        assert not fixture.reads

        for url in ("/stars?project=atlas&activity=weekly", "/stars?view=map&activity=weekly"):
            response = await client.get(url)
            assert response.status == 200
            assert dict(response.headers)["cache-control"] == "no-store"
            assert 'hx-history="false"' in response.text
            assert "<!DOCTYPE html>" in response.text
            assert response.text.count("<main") == 1
            root = "data-sky-map " if "view=map" in url else "data-star-catalog "
            assert response.text.count(root) == 1
            for label in (
                "42 weekly public MCP resolves on this host.",
                "30 in the prior week. Change +12.",
                "100 in the prior week. Change -10.",
                "0 in the prior week. Change 0.",
                "Awaiting history",
                "Coverage gap",
                "Below reporting threshold",
            ):
                assert label in response.text
            for diameter in (24, 40, 57, 63):
                assert f'width="{diameter}" height="{diameter}"' in response.text
            assert response.text.count('class="activity-planet has-growth"') == 1
        assert len(fixture.reads) == 2


async def test_activity_sorts_before_paging_and_visibility_is_rechecked(example_app, monkeypatch):
    async with activity_client(example_app, monkeypatch) as (client, fixture):
        base = "/stars?project=atlas"
        page_1 = await client.get(base)
        page_2 = await client.get(CatalogLinks(page_1.text).pages["next"])
        assert LATE_GAIN not in CatalogLinks(page_1.text).rows
        assert LATE_GAIN in CatalogLinks(page_2.text).rows

        sorted_page = await client.get(f"{base}&sort=gain")
        assert dict(sorted_page.headers)["cache-control"] == "no-store"
        assert "data-activity-readout" not in sorted_page.text
        assert CatalogLinks(sorted_page.text).rows[:4] == [
            LATE_GAIN,
            "/star/atlas/observe-003",
            "/star/atlas/observe-005",
            "/star/atlas/observe-004",
        ]
        assert fixture.reads[-1] == {record.name for record in CATALOG.public_stars("atlas")}

        url = f"{base}&activity=weekly&sort=recent"
        response = await client.get(url)
        assert CatalogLinks(response.text).rows[:5] == [
            LATE_GAIN, "/star/atlas/observe-004", "/star/atlas/observe-003",
            "/star/atlas/observe-008", "/star/atlas/observe-005",
        ]
        assert 'width="64" height="64"' in response.text
        assert "Change +170." in response.text
        record_name = LATE_GAIN.removeprefix("/star/")
        retire_fixture_star()
        for headers in (
            {"HX-Request": "true"},
            {"HX-Request": "true", "HX-History-Restore-Request": "true"},
        ):
            response = await client.get(url, headers=headers)
            assert dict(response.headers)["cache-control"] == "no-store"
            assert record_name not in response.text
            assert record_name not in fixture.reads[-1]
            assert "Change +170." not in response.text
