"""Public teaching examples for the Orrery overview."""

from __future__ import annotations

from chirp import Page

from catalog import CATALOG
from catalog.planet import planet_surface
from discovery import TEACHING_TRIO

_EXAMPLE_COPY = {
    "orrery/world-time": (
        "Get the current UTC time",
        "Use the signed clock reading to record when an observation happened.",
    ),
    "orrery/source-watch": (
        "Check an official source",
        "See whether an approved source changed since an earlier observation.",
    ),
    "orrery/html-to-pdf": (
        "Create a PDF",
        "Render supplied HTML as a downloadable file and keep the receipt for its digest.",
    ),
}


def get() -> Page:
    examples = []
    public_stars = {
        record.name: record for record in CATALOG.public_records() if record.kind == "star"
    }
    for example in TEACHING_TRIO:
        name = example["star"]
        record = public_stars.get(name)
        if record is None:
            continue
        title, description = _EXAMPLE_COPY[name]
        examples.append(
            {
                "title": title,
                "name": name,
                "href": record.href,
                "description": description,
                "surface": planet_surface(name),
                "price": record.pricing_label,
            }
        )
    return Page(
        "product/page.html",
        "content",
        page_block_name="content",
        page_title="Overview — Orrery",
        examples=examples,
    )
