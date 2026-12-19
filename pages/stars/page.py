"""Public Star catalog — a browseable entry point into the Orrery."""

from chirp import Page, Request

from catalog.project_directory import public_stars
from stars._core.definition import CAPABILITY_FAMILY_LABELS


def get(request: Request) -> Page:
    """Render the public sky; legacy ``?name=`` stays usable as a detail view."""
    legacy_name = (request.query.get("name") or "").strip()
    if legacy_name:
        # The canonical page is mounted in app.py; this template retains a
        # usable legacy address for existing links without hiding the catalog.
        from catalog.star_page import page_for_star

        return page_for_star(legacy_name, request=request)

    project = (request.query.get("project") or "").strip().lower()
    stars = public_stars(project or None)
    star_count = len(stars)
    families = tuple(
        (family, CAPABILITY_FAMILY_LABELS[family])
        for family in sorted({family for star in stars for family in star.capability_families})
    )
    return Page(
        "stars/page.html",
        "content",
        page_block_name="content",
        stars=stars,
        result_count=f"{star_count} Star" if star_count == 1 else f"{star_count} Stars",
        project_scope=project if stars else "",
        scoped=bool(project),
        families=families,
        family_labels=CAPABILITY_FAMILY_LABELS,
        page_title="Explore Stars — Orrery",
        footer_note="Public Star catalog",
        footer_meta="browse → understand → point",
    )
