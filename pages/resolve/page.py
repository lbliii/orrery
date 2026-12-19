"""Resolve — the "Skill DNS" console + agent JSON contract.

HTML console lists the public zone and supports ``?q=`` lookup (mock parity).
Agents use the mock contract ``GET /resolve?name=…`` (or ``Accept: application/json``)
and receive the same record as ``/api/resolve`` / MCP ``resolve_name``.

Backs GitHub epic #5 (Resolve) / issue #20.
"""

from __future__ import annotations

from chirp import JSONResponse, Page, Request

from catalog import CATALOG
from catalog.console_links import console_href_for
from catalog.discovery_pages import gaze_href_for_lookup, star_summary
from catalog.planet import planet_surface
from catalog.star_page import build_star_page_card
from namespaces.allowlist import CALLER_HEADER, authorize_private_record, caller_from_header
from trust.oracle import oracle_for


def _wants_json(request: Request) -> bool:
    """True when the client asked for the JSON DNS contract."""
    if (request.query.get("name") or "").strip():
        return True
    accept = (request.headers.get("accept") or "").lower()
    if "application/json" not in accept:
        return False
    # Prefer HTML when the browser lists it first (typical navigation).
    first = accept.split(",", 1)[0].strip()
    return not first.startswith("text/html")


def get(request: Request) -> Page | JSONResponse:
    caller = caller_from_header(request.headers.get(CALLER_HEADER))
    if _wants_json(request):
        name = (request.query.get("name") or request.query.get("q") or "").strip()
        record = CATALOG.resolve(name) if name else None
        if record is None:
            return JSONResponse.from_value(
                {"error": "not_found", "name": name}, status=404
            )
        denied = authorize_private_record(record, caller)
        if denied is not None:
            return JSONResponse.from_value(denied, status=403)
        return JSONResponse.from_value(record.as_dict())

    q = (request.query.get("q") or "").strip()
    matched = CATALOG.resolve(q) if q else None
    if matched is not None and authorize_private_record(matched, caller) is not None:
        matched = None
    unpinned, separator, _ = q.partition("@")
    candidate = CATALOG.resolve(unpinned) if matched is None and separator else None
    pin_mismatch = candidate is not None and authorize_private_record(candidate, caller) is None
    details = (
        build_star_page_card(matched.name, matched.agent_card, tools=matched.tools)
        if matched is not None and matched.kind == "star"
        else None
    )
    records = CATALOG.public_records()
    return Page(
        "resolve/page.html",
        "content",
        page_block_name="content",
        page_title="Resolve — Orrery",
        footer_note="Resolver console",
        records=records,
        oracle_by_name={r.name: oracle_for(r) for r in records},
        console_by_name={r.name: console_href_for(r) for r in records},
        q=q,
        matched=matched,
        summary=star_summary,
        matched_name=matched.name if matched else "",
        details=details,
        surface=planet_surface(matched.name) if matched is not None else "",
        matched_oracle=oracle_for(matched) if matched is not None else None,
        pin_mismatch=pin_mismatch,
        gaze_href=gaze_href_for_lookup(q) if q and matched is None else "",
    )
