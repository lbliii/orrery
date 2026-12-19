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
from urllib.parse import urlencode

from chirp import Page, Request
from chirp.server.alpine import alpine_json_config

from catalog import CATALOG, GazeHit
from catalog.discovery_pages import star_summary
from catalog.gaze import GazeNode, normalize_gaze_node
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
    href: str = ""


def get(request: Request) -> Page:
    node = normalize_gaze_node(request.query.get("node"))
    intent = (request.query.get("intent") or request.query.get("q") or "").strip()
    caller = caller_from_header(request.headers.get(CALLER_HEADER))
    first_constellation = next((r for r in CATALOG.all() if r.kind == "constellation"), None)

    def visible(candidate: GazeNode) -> bool:
        return (
            candidate.public_project
            or candidate.id in {"public", "new"}
            or (
                candidate.id == "docs"
                and first_constellation is not None
                and first_constellation.visibility == "public"
            )
            or (
                candidate.id == node
                and candidate.id != "docs"
                and authorize_private_namespace(candidate.id, caller) is None
            )
        )

    available = CATALOG.gaze_nodes()
    nodes = tuple(n for n in available if visible(n))
    selected = next((n for n in nodes if n.id == node), None)
    unknown_scope = selected is None and all(n.id != node for n in available)
    if unknown_scope:
        node = "-"
    elif selected is None:
        # Retain the public fallback for denied private nodes and private docs.
        node = "public"
    scoped_project = selected is not None and selected.public_project
    link_scopes = scoped_project or unknown_scope

    def scope_link(node_id: str) -> str:
        params = {"node": node_id}
        if intent:
            params["intent"] = intent
        return "/gaze?" + urlencode(params)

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
                for hit in (
                    CATALOG.hits_for_node(n.id, intent=intent if n.id == node else "")
                    if n.id == node or (not link_scopes and not n.public_project)
                    else ()
                )
                if n.id != "new" or hit.name in public_names
            ),
            active=n.id == node,
            href=scope_link(n.id) if link_scopes or n.public_project else "",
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
        unknown_scope=unknown_scope,
        reset_scope=scope_link("public"),
        intent=intent,
        # Chirp helper: JSON lives in a <script type="application/json"> tag.
        # Alpine CSP cannot parse IIFEs in x-data; gazePage reads this tag.
        gaze_cfg=alpine_json_config(
            "gaze-cfg",
            {"node": node, "q": intent},
        ),
    )
