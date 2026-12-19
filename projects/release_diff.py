"""Compare pinned project releases and flag possible standalone overlaps (ADR 0014)."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Literal

from listings.store import ListingRow

from .source import ReleasePreview, StarPreview


@dataclass(frozen=True, slots=True)
class EndpointChange:
    name: str
    current_endpoint: str
    proposed_endpoint: str


@dataclass(frozen=True, slots=True)
class StandaloneOverlap:
    """Match evidence for a reviewer to assess publisher and Star continuity."""

    name: str
    snapshot: Literal["current", "historical"]
    listing_url: str
    listing_digest: str
    matching_names: tuple[str, ...]
    matching_endpoint: str | None
    matching_tools: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReleaseDiff:
    """Both pinned previews, with their Stars sorted by qualified name."""

    current: ReleasePreview | None
    proposed: ReleasePreview
    added: tuple[str, ...]
    changed: tuple[str, ...]
    removed: tuple[str, ...]
    unchanged: tuple[str, ...]
    endpoint_changes: tuple[EndpointChange, ...]
    standalone_overlaps: tuple[StandaloneOverlap, ...]


def compare_releases(
    proposed: ReleasePreview,
    *,
    current: ReleasePreview | None = None,
    current_listings: Iterable[ListingRow] = (),
    historical_listings: Iterable[ListingRow] = (),
) -> ReleaseDiff:
    """Compare exact Star file digests and flag matches against supplied public listings."""
    before = {}
    if current is not None:
        if current.prefix != proposed.prefix:
            raise ValueError("release prefixes do not match")
        if current.identity.repo_id != proposed.identity.repo_id:
            raise ValueError("release repository IDs do not match")
        if current.identity.owner_id != proposed.identity.owner_id:
            raise ValueError("release owner IDs do not match")
        before = _index_stars(current)
        current = replace(current, stars=tuple(before.values()))
    after = _index_stars(proposed)
    proposed = replace(proposed, stars=tuple(after.values()))

    shared = sorted(before.keys() & after.keys())
    changed = tuple(
        name for name in shared if before[name].content_digest != after[name].content_digest
    )
    changed_names = set(changed)
    endpoint_changes = tuple(
        EndpointChange(name, before[name].endpoint, after[name].endpoint)
        for name in shared
        if before[name].endpoint != after[name].endpoint
    )
    overlaps = _standalone_overlaps(proposed.stars, current_listings, "current")
    overlaps.update(_standalone_overlaps(proposed.stars, historical_listings, "historical"))
    return ReleaseDiff(
        current=current,
        proposed=proposed,
        added=tuple(sorted(after.keys() - before.keys())),
        changed=changed,
        removed=tuple(sorted(before.keys() - after.keys())),
        unchanged=tuple(name for name in shared if name not in changed_names),
        endpoint_changes=endpoint_changes,
        standalone_overlaps=tuple(sorted(overlaps, key=_overlap_sort_key)),
    )


def _index_stars(release: ReleasePreview) -> dict[str, StarPreview]:
    stars = {}
    for star in sorted(release.stars, key=lambda star: star.name):
        if star.name != f"{release.prefix}/{star.listing.slug}":
            raise ValueError("Star name does not match the release prefix and slug")
        if star.name in stars:
            raise ValueError("duplicate Star name in release")
        stars[star.name] = star
    return stars


def _standalone_overlaps(
    stars: tuple[StarPreview, ...],
    rows: Iterable[ListingRow],
    snapshot: Literal["current", "historical"],
) -> set[StandaloneOverlap]:
    overlaps = set()
    if not stars:
        return overlaps
    for row in rows:
        names = {
            name
            for name in (
                row.live_name,
                row.claimed_name,
                row.promoted_to,
                row.listing_json.get("name"),
            )
            if isinstance(name, str)
        }
        stored_tools = row.listing_json.get("tools")
        tools = (
            {tool for tool in stored_tools if isinstance(tool, str)}
            if isinstance(stored_tools, list)
            else set()
        )
        for star in stars:
            matching_names = tuple(sorted(names & {star.name, star.listing.live_name}))
            matching_endpoint = row.endpoint if row.endpoint == star.endpoint else None
            matching_tools = tuple(sorted(tools.intersection(star.listing.tools)))
            if matching_names or matching_endpoint or matching_tools:
                overlaps.add(
                    StandaloneOverlap(
                        name=star.name,
                        snapshot=snapshot,
                        listing_url=row.listing_url,
                        listing_digest=row.content_digest,
                        matching_names=matching_names,
                        matching_endpoint=matching_endpoint,
                        matching_tools=matching_tools,
                    )
                )
    return overlaps


def _overlap_sort_key(overlap: StandaloneOverlap) -> tuple:
    return (
        overlap.name,
        overlap.snapshot,
        overlap.listing_url,
        overlap.listing_digest,
        overlap.matching_names,
        overlap.matching_endpoint or "",
        overlap.matching_tools,
    )
