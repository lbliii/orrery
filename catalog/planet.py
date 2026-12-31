"""Illustrated marks and browse groups for the public Star dial."""

from collections.abc import Iterable
from itertools import batched
from typing import TypedDict
from zlib import crc32

from plume.loaders import LoadContext

from stars.builtins import builtin_registry

from .discovery_pages import star_summary
from .models import ResolveRecord

# Preserve this order so existing names retain their surfaces.
_SURFACES = ("corona", "bands", "arcs", "rim", "spots", "rays", "grain")

# Keep the opening dial varied and familiar as the catalog grows.
_FEATURED = {
    "orrery/world-time": "corona",
    "orrery/html-to-pdf": "bands",
    "orrery/image-transform": "arcs",
    "orrery/pypi-release": "rim",
    "orrery/rfc-section": "spots",
    "orrery/source-watch": "rays",
    "orrery/csv-report": "grain",
}
_POSITIONS = ((116, 126), (262, 81), (377, 144), (389, 277), (294, 387), (145, 373), (84, 252))


class Planet(TypedDict):
    number: int
    name: str
    href: str
    description: str
    surface: str
    x: int
    y: int


def planet_surface(qualified_name: str) -> str:
    """Keep a Star's mark through catalog changes and worker restarts."""
    if qualified_name in _FEATURED:
        return _FEATURED[qualified_name]
    return _SURFACES[crc32(qualified_name.encode()) % len(_SURFACES)]


def group_planets(records: Iterable[ResolveRecord]) -> list[list[Planet]]:
    """Place eligible catalog entries into groups of up to seven Stars."""
    available = {record.name: record for record in records if record.namespace}
    ordered = [available.pop(name) for name in _FEATURED if name in available]
    ordered.extend(available[name] for name in sorted(available))
    groups: list[list[Planet]] = []
    number = 0
    for view in batched(ordered, len(_POSITIONS), strict=False):
        group: list[Planet] = []
        positions = ((240, 240),) if len(view) == 1 else _POSITIONS[: len(view)]
        for record, (x, y) in zip(view, positions, strict=True):
            number += 1
            group.append(
                {
                    "number": number,
                    "name": record.name,
                    "href": record.href,
                    "description": star_summary(record.name, record.resolved_description() or ""),
                    "surface": planet_surface(record.name),
                    "x": x,
                    "y": y,
                }
            )
        groups.append(group)
    return groups


def public_capability_counts() -> tuple[int, int]:
    """Count the manifests that mount public direct MCP endpoints."""
    definitions = tuple(builtin_registry())
    return (
        sum(definition.kind == "star" for definition in definitions),
        sum(definition.kind == "constellation" for definition in definitions),
    )


def home_vitals(ctx: LoadContext) -> dict[str, int | bool]:
    if ctx.services is None:
        stars, constellations = public_capability_counts()
        return {
            "stars_live": stars,
            "constellations_live": constellations,
            "invocations_24h": 0,
            "resolves_24h": 0,
            "seals_24h": 0,
            "useful_7d": 0,
            "namespaces_live": 0,
            "live": False,
        }
    snapshot = ctx.services.snapshot()
    return {
        **snapshot["catalog"],
        **{
            key: snapshot["activity"][key]
            for key in ("invocations_24h", "resolves_24h", "seals_24h")
        },
        "useful_7d": snapshot["demand"]["useful_7d"],
        "namespaces_live": snapshot["tenancy"]["namespaces_live"],
        "live": True,
    }
