"""HTTP acceptance for the project sky and its handoff to the Stars list."""

from html import unescape
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from catalog.store import CATALOG, configure_project_publication
from tests.test_public_journey import Links
from tests.test_star_list import LATE, CatalogLinks, stars_client, synthetic_records

pytestmark = pytest.mark.issue(557)


class SkyLinks(Links):
    def __init__(self, html):
        self.planets = {}
        self.projects = {}
        self.actions = {}
        super().__init__(html)

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        attributes = dict(attrs)
        if tag != "a":
            return
        for key, collection in (
            ("data-sky-planet", self.planets),
            ("data-sky-project", self.projects),
            ("data-sky-project-step", None),
            ("data-sky-orbit-step", None),
        ):
            if key not in attributes:
                continue
            if collection is None:
                self.actions[f"{key}:{attributes[key]}"] = attributes["href"]
            else:
                collection[attributes[key]] = attributes["href"]
        for action in ("star-map-link", "sky-open", "sky-list-link"):
            if f"data-{action}" in attributes:
                self.actions[action] = attributes["href"]


async def test_project_navigation_and_dense_orbits_are_bounded(example_app):
    async with stars_client(example_app) as client:
        response = await client.get("/stars?view=map")
        assert response.status == 200
        links = SkyLinks(response.text)
        assert list(links.projects) == ["atlas", "beacon", "zenith"]
        assert list(links.planets) == [
            f"atlas/{short}"
            for short in (
                "observe-003",
                "observe-004",
                "observe-005",
                "observe-006",
                "observe-007",
                "observe-008",
                "observe-009",
            )
        ]
        atlas_count = sum(row.namespace == "atlas" for row in synthetic_records())
        assert f"Stars 1\u20137 of {atlas_count}" in unescape(response.text)
        assert 'data-sky-position aria-label="Project 1 of 3"' in response.text

        orbit = links.actions["data-sky-orbit-step:next"]
        page = await client.get(orbit, headers={"HX-Request": "true"})
        assert f"Stars 8\u201314 of {atlas_count}" in unescape(page.text)
        assert "data-sky-results" in page.text and "data-sky-map" not in page.text
        assert len(SkyLinks(page.text).planets) == 7
        assert all(name.startswith("atlas/") for name in SkyLinks(page.text).planets)

        jump = await client.get(links.projects["zenith"])
        assert 'data-sky-position aria-label="Project 3 of 3"' in jump.text
        assert 'data-sky-project-step="next"' not in jump.text
        assert all(name.startswith("zenith/") for name in SkyLinks(jump.text).planets)


async def test_late_list_page_and_qualified_selection_round_trip(example_app):
    filters = {
        "q": "observation",
        "project": "beacon",
        "family": "data",
        "free": "1",
        "sort": "skill",
        "page": "2",
    }
    async with stars_client(example_app) as client:
        listing = await client.get("/stars?" + urlencode(filters))
        list_rows = CatalogLinks(listing.text).rows
        assert list_rows
        map_href = SkyLinks(listing.text).actions["star-map-link"]
        assert parse_qs(urlsplit(map_href).query) == {
            **{key: [value] for key, value in filters.items()},
            "view": ["map"],
        }
        response = await client.get(map_href)
        result_links = SkyLinks(response.text)
        assert 'data-sky-current="beacon"' in response.text
        assert not result_links.projects
        assert result_links.actions["sky-open"] == list_rows[0]
        first_name = list_rows[0].removeprefix("/star/")
        list_href = result_links.actions["sky-list-link"]
        assert parse_qs(urlsplit(list_href).query) == {
            **{key: [value] for key, value in filters.items()},
            "selected": [first_name],
        }
        assert urlsplit(list_href).fragment == "selected-star"
        returned = await client.get(list_href.split("#", 1)[0])
        assert CatalogLinks(returned.text).rows == list_rows
        assert (
            f'href="{list_rows[0]}" data-star-row data-star-name="{first_name}" id='
            in returned.text
        )

        for name in ("atlas/observe-399", "zenith/observe-399"):
            map_url = "/stars?" + urlencode({"view": "map", "sort": "skill", "selected": name})
            dense = await client.get(map_url)
            links = SkyLinks(dense.text)
            assert name in links.planets
            assert links.actions["sky-open"] == f"/star/{name}"
            returned = await client.get(links.actions["sky-list-link"].split("#", 1)[0])
            assert f'data-star-name="{name}" id="selected-star"' in returned.text

        mismatched = await client.get("/stars?view=map&project=atlas&selected=zenith%2Fobserve-399")
        assert 'data-sky-current="atlas"' in mismatched.text
        assert "zenith/observe-399" not in mismatched.text


async def test_late_match_and_unavailable_projects_do_not_widen_scope(example_app):
    async with stars_client(example_app) as client:
        found = await client.get("/stars?view=map&q=late+sky")
        links = SkyLinks(found.text)
        assert links.actions["sky-open"] == LATE
        assert list(links.planets) == [LATE.removeprefix("/star/")]
        assert "1 Star" in found.text
        assert "data-sky-project-step" not in found.text

        for query in ("project=private-sample", "project=unknown-sample", "sky=unknown-sample"):
            unavailable = await client.get(f"/stars?view=map&{query}&q=late+sky")
            assert unavailable.status == 200
            assert "data-sky-empty" in unavailable.text
            assert "sample" not in unavailable.text
            assert not SkyLinks(unavailable.text).planets
        no_results = await client.get("/stars?view=map&q=unknown")
        assert "No Stars match" in no_results.text
        legacy = await client.get("/stars?view=map&name=zenith%2Fobserve-399")
        assert legacy.status == 200
        assert "data-sky-results" not in legacy.text


async def test_map_with_no_public_rows_or_activity(example_app, monkeypatch):
    monkeypatch.setenv("ORRERY_PUBLIC_RESOLVE_ACTIVITY", "0")
    async with stars_client(example_app) as client:
        configure_project_publication(None)
        CATALOG.reload(())
        empty = await client.get("/stars?view=map")
        assert "No Stars are available to map yet." in empty.text
        assert "data-sky-chart" not in empty.text
        CATALOG.reload((synthetic_records()[-1],))
        single = await client.get("/stars?view=map")
        assert SkyLinks(single.text).actions["sky-open"] == LATE
        assert "Stars on the dial" in single.text
        assert "data-sky-project-step" not in single.text
        assert "invocations" not in single.text and "activity" not in single.text
