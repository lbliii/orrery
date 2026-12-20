"""Chirp entry point for the public Stars list and its legacy detail URLs."""

from chirp import Page, Request

from catalog.star_list import StarListQuery, sky_map_view, star_list_view


def get(request: Request) -> Page:
    legacy_name = (request.query.get("name") or "").strip()
    if legacy_name:
        from catalog.star_page import page_for_star

        return page_for_star(legacy_name, request=request)

    query = StarListQuery.parse(request.query)
    selected = request.query.get("selected", "")
    show_map = request.query.get("view") == "map"
    view = (
        sky_map_view(query, request.query.get("sky", ""), selected)
        if show_map
        else star_list_view(query, selected)
    )
    return Page(
        "stars/page.html",
        "results",
        page_block_name="content",
        view=view,
        show_map=show_map,
        page_title="Explore Stars — Orrery",
    )
