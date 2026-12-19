"""Connect — point an MCP client at Orrery."""

from __future__ import annotations

from chirp import Page, Request

from catalog.sample import highlight_json
from discovery import (
    KIDA_DEMO,
    MCP_PROTOCOL_VERSION,
    MCP_TOOLS,
    STARTER_PATHS,
    TEACHING_TRIO,
    configured_public_origin,
    kida_demo_payload,
    mcp_endpoint,
    resolve_public_origin,
    starter_paths_payload,
)


def get(request: Request) -> Page:
    origin = resolve_public_origin(configured_public_origin(), request.url)
    url = mcp_endpoint(origin)
    return Page(
        "connect/page.html",
        "content",
        page_block_name="content",
        page_title="Connect — Orrery",
        mcp_url=url,
        first_prompt=(
            f"Resolve orrery/world-time at {url}. Call its endpoint for the current UTC time "
            "and its signed receipt. Return the time, source and complete Envelope. "
            "Say whether you verified the receipt."
        ),
        protocol_version=MCP_PROTOCOL_VERSION,
        teaching_trio=list(TEACHING_TRIO),
        starter_paths=list(STARTER_PATHS),
        starter_paths_html=_sample_code(highlight_json(starter_paths_payload())),
        kida_demo=list(KIDA_DEMO),
        kida_demo_html=_sample_code(highlight_json(kida_demo_payload())),
        tools=[{"name": t["name"], "description": t["description"]} for t in MCP_TOOLS],
    )


def _sample_code(html: str) -> str:
    """Inner ``<code>`` of a highlight_* sample, for a template ``<pre class="sample">``."""
    start = html.find("<code")
    end = html.rfind("</code>")
    if start == -1 or end == -1:
        return html
    return html[start : end + len("</code>")]
