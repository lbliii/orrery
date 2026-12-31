"""Chirp entry point for the public Stars list and its legacy detail URLs."""

import asyncio
import os

from chirp import Page, Request, Response
from chirp.middleware.protocol import AnyResponse, Next

from catalog.star_list import (
    StarActivityPresentation,
    StarListQuery,
    sky_map_view,
    star_list_view,
)


def weekly_interest_enabled() -> bool:
    return os.environ.get("ORRERY_SHOW_WEEKLY_INTEREST") == "1"


async def catalog_activity_cache(request: Request, next: Next) -> AnyResponse:
    response = await next(request)
    if (
        isinstance(response, Response)
        and request.path in {"/stars", "/stars/"}
        and not request.query.get("name", "").strip()
        and weekly_interest_enabled()
    ):
        return response.with_header("Cache-Control", "no-store")
    return response


async def get(request: Request, presentation: StarActivityPresentation) -> Page:
    legacy_name = (request.query.get("name") or "").strip()
    if legacy_name:
        from catalog.star_page import page_for_star

        return page_for_star(legacy_name, request=request)

    query = StarListQuery.parse(request.query, activity_enabled=presentation.enabled)
    selected = request.query.get("selected", "")
    show_map = request.query.get("view") == "map"
    handler = sky_map_view if show_map else star_list_view
    args = (request.query.get("sky", ""), selected) if show_map else (selected,)
    view = await asyncio.to_thread(
        handler, query, *args, activity_enabled=presentation.enabled, weekly=presentation.weekly
    )
    return Page(
        "stars/page.html",
        "results",
        page_block_name="content",
        view=view,
        show_map=show_map,
        page_title="Explore Stars — Orrery",
    )
