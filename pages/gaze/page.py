"""Gaze — MCP browse/route across public sky and namespace nodes.

Server-renders nodes + hits from the shared catalog; Alpine keeps the node
switcher and client-side facet filters. ``?intent=`` / ``?node=`` refresh
results via ``match``. The Gaze button requests ``GET /gaze`` as an htmx
fragment (``hits`` block). ``GET /api/gaze/match`` stays for agents.
Backs GitHub epic #3 / issues #22-#24, shelf epic #58 (#64-#66), and
leaf #475.
"""

from __future__ import annotations

from dataclasses import dataclass, replace

from chirp import Page, Request
from chirp.server.alpine import alpine_json_config

from catalog import CATALOG, GazeHit
from catalog.discovery_pages import star_summary
from catalog.planet import planet_surface
from namespaces.allowlist import CALLER_HEADER, authorize_private_namespace, caller_from_header


@dataclass(frozen=True, slots=True)
class GazeNodePanel:
    id: str
    label: str
    url: str
    scope: str
    tools_display: str
    hits: tuple[GazeHit, ...]
    active: bool


def get(request: Request) -> Page:
    node = (request.query.get("node") or "public").strip() or "public"
    intent = (request.query.get("intent") or request.query.get("q") or "").strip()
    caller = caller_from_header(request.headers.get(CALLER_HEADER))
    first_constellation = next((r for r in CATALOG.all() if r.kind == "constellation"), None)
    nodes = tuple(
        n
        for n in CATALOG.gaze_nodes()
        if n.id in {"public", "new"}
        or (n.id == "docs" and first_constellation and first_constellation.visibility == "public")
        or (
            n.id == node
            and n.id != "docs"
            and authorize_private_namespace(n.id, caller) is None
        )
    )
    node_ids = {n.id for n in nodes}
    if node not in node_ids:
        node = "public"

    public_names = {r.name for r in CATALOG.public_records()}
    node_panels = tuple(
        GazeNodePanel(
            id=n.id,
            label=n.label,
            url=n.url,
            scope=n.scope,
            tools_display=" · ".join(n.tools),
            hits=tuple(
                replace(
                    hit,
                    blurb=star_summary(
                        hit.name, hit.blurb.removesuffix(f" · {hit.pricing_label}")
                    ),
                )
                for hit in CATALOG.hits_for_node(
                    n.id,
                    intent=intent if n.id == node and n.id != "docs" else "",
                )
                if n.id != "new" or hit.name in public_names
            ),
            active=n.id == node,
        )
        for n in nodes
    )

    return Page(
        "gaze/page.html",
        "hits",
        page_block_name="content",
        page_title="Gaze — Orrery",
        footer_note="Gaze nodes",
        node_panels=node_panels,
        surfaces={
            hit.name: planet_surface(hit.name)
            for panel in node_panels
            for hit in panel.hits
            if hit.kind == "star"
        },
        active_node=node,
        intent=intent,
        # Chirp helper: JSON lives in a <script type="application/json"> tag.
        # Alpine CSP cannot parse IIFEs in x-data; gazePage reads this tag.
        gaze_cfg=alpine_json_config(
            "gaze-cfg",
            {"node": node, "q": intent},
        ),
    )
