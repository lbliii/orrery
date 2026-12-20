"""Chirp entry point for the public Stars list and its legacy detail URLs."""

from chirp import Page, Request

from catalog.star_list import StarListQuery, star_list_view


def get(request: Request) -> Page:
    legacy_name = (request.query.get("name") or "").strip()
    if legacy_name:
        from catalog.star_page import page_for_star

        return page_for_star(legacy_name, request=request)

    view = star_list_view(StarListQuery.parse(request.query))
    return Page(
        "stars/page.html",
        "results",
        page_block_name="content",
        view=view,
        page_title="Explore Stars — Orrery",
    )
