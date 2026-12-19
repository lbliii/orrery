"""Presentation helpers for the browser discovery journey."""

from urllib.parse import urlencode

from catalog.models import ResolveRecord


def pinned_resolve_href(record: ResolveRecord) -> str:
    """Open the browser resolver with the exact digest of the displayed record."""
    return "/resolve?" + urlencode({"q": f"{record.name}@{record.content_digest}"})


def gaze_href_for_lookup(query: str) -> str:
    """Carry the sought name to Gaze without mixing exact and fuzzy results."""
    return "/gaze?" + urlencode({"intent": query.partition("@")[0] or query})
