"""Presentation helpers for the browser discovery journey."""

from urllib.parse import urlencode

from catalog.models import ResolveRecord


def pinned_resolve_href(record: ResolveRecord) -> str:
    """Open the browser resolver with the exact digest of the displayed record."""
    return "/resolve?" + urlencode({"q": f"{record.name}@{record.content_digest}"})


def gaze_href_for_lookup(query: str) -> str:
    """Carry the sought name to Gaze without mixing exact and fuzzy results."""
    return "/gaze?" + urlencode({"intent": query.partition("@")[0] or query})


_FEATURED_SUMMARIES = {
    "orrery/world-time": "Get the current UTC time and a signed receipt.",
    "orrery/html-to-pdf": "Turn HTML into a PDF.",
    "orrery/image-transform": "Transform a PNG image.",
    "orrery/pypi-release": "Look up the latest release of a Python package.",
    "orrery/rfc-section": "Read a section of an RFC.",
    "orrery/source-watch": "Check whether an official source has changed.",
    "orrery/csv-report": "Create a downloadable CSV report.",
}


def star_summary(name: str, fallback: str) -> str:
    """Use one short description across the dial, directory and discovery views."""
    return _FEATURED_SUMMARIES.get(name, fallback)
