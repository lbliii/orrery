"""Constellation catalog and detail — frozen planner subgraphs over stars.

``/constellations`` lists public constellations (catalog UX akin to ``/stars``).
``/constellations?name=`` renders the policy graph and composite receipt (#334).
"""

from __future__ import annotations

from chirp import NotFound, Page, Request

from catalog import CATALOG, ResolveRecord
from catalog.agent_card import card_for
from catalog.constellation import policy_for
from namespaces.allowlist import CALLER_HEADER, authorize_private_record, caller_from_header

_SUMMARIES = {
    "orrery/api-spec-upgrade": "Check an OpenAPI upgrade and flag breaking changes for approval.",
    "orrery/authorized-content-patch": (
        "Check editing permissions and record a proposed patch without applying it."
    ),
    "orrery/board-memo": "Choose an audience and turn a board memo into a PDF.",
    "orrery/content-readiness": "Check the manifest, structure and links in a content bundle.",
    "orrery/docs-migrate-to-mdx": "Review a proposed migration from MyST to MDX.",
    "orrery/invite-ready": "Check the time, flight, location and venue hours for an invitation.",
    "orrery/kida-ready": "Check a Kida template and render it if it passes.",
    "orrery/publish-gate": "Check who can publish an artifact and record the decision.",
    "orrery/ship-check": "Check a software release or review a content bundle before shipping.",
    "orrery/stale-proof": "Check an official source for changes and record the time in UTC.",
    "orrery/table-fresh": "Compare a sample of live table data with a baseline.",
}


def _summary(record: ResolveRecord) -> str:
    return _SUMMARIES.get(record.name) or record.resolved_description() or ""


def get(request: Request) -> Page:
    """Render the constellation catalog or a named detail view."""
    legacy_name = (request.query.get("name") or "").strip()
    if legacy_name:
        caller = caller_from_header(request.headers.get(CALLER_HEADER))
        return page_for_constellation(legacy_name, caller=caller)

    constellations = tuple(
        record for record in CATALOG.public_records() if record.kind == "constellation"
    )
    return Page(
        "constellations/index.html",
        "content",
        page_block_name="content",
        constellations=constellations,
        summary=_summary,
        page_title="Explore Constellations — Orrery",
    )


def page_for_constellation(name: str, *, caller: str | None = None) -> Page:
    """Render one constellation's policy graph and run-contract IO."""
    rec = CATALOG.resolve(name)
    if rec is None or rec.kind != "constellation":
        raise NotFound(f"No constellation record for {name!r}")
    if authorize_private_record(rec, caller) is not None:
        raise NotFound(f"No constellation record for {name!r}")
    policy = policy_for(rec.name)
    if policy is None:
        raise NotFound(f"No policy graph for {rec.name!r}")
    card = rec.agent_card or card_for(rec.name)
    return Page(
        "constellations/detail.html",
        "content",
        page_block_name="content",
        rec=rec,
        description=_summary(rec),
        policy=policy,
        pass_inputs=() if card is None else card.inputs,
        get_outputs=() if card is None else card.outputs,
        graph_summary=None if card is None else card.graph_summary,
        dispositions=() if card is None or card.dispositions is None else card.dispositions,
        page_title=f"{rec.name} — Orrery",
    )
