"""Verify the public projection of events streamed through /feed (#612)."""

from __future__ import annotations

import asyncio
import re
from copy import deepcopy

import pytest
from chirp.testing import TestClient
from chirp.tools.events import ToolCallEvent

pytestmark = pytest.mark.issue(612)


async def _wait_for_feed(example_app) -> None:
    async with asyncio.timeout(2):
        while not example_app.tool_events._subscribers:
            await asyncio.sleep(0.01)


@pytest.mark.parametrize(
    ("path", "tool", "arguments", "phase", "label", "public_star", "hidden"),
    [
        (
            "/mcp",
            "gaze_match",
            {"intent": "fixture only: secret intent"},
            "discover",
            "Matching an intent",
            None,
            "fixture only: secret intent",
        ),
        (
            "/mcp",
            "gaze_search",
            {"query": "release-gate", "node": "acme"},
            "discover",
            "Searching the catalog",
            None,
            "release-gate",
        ),
        (
            "/mcp",
            "resolve_name",
            {"name": "HTML-TO-PDF"},
            "resolve",
            "Looking up a name",
            "html-to-pdf",
            "HTML-TO-PDF",
        ),
        (
            "/mcp",
            "resolve_name",
            {"name": "example/unknown-lookup"},
            "resolve",
            "Looking up a name",
            None,
            "example/unknown-lookup",
        ),
        (
            "/mcp",
            "resolve_name",
            {"name": "acme/release-gate"},
            "resolve",
            "Looking up a name",
            None,
            "acme/release-gate",
        ),
        (
            "/mcp",
            "explain_policy",
            {"name": "acme/launch-gate"},
            "seal",
            "Requesting a policy explanation",
            None,
            "acme/launch-gate",
        ),
        (
            "/mcp",
            "call_skill",
            {"name": "orrery/html-to-pdf", "tool": "fixture-only-invalid-tool"},
            "call",
            "Requesting a tool call",
            "html-to-pdf",
            "fixture-only-invalid-tool",
        ),
        (
            "/mcp/dogfood",
            "get",
            {},
            "call",
            "Calling world-time",
            "world-time",
            "2026-08-08",
        ),
    ],
    ids=[
        "intent",
        "private-search",
        "canonical-link",
        "miss",
        "private-resolve",
        "policy",
        "failed-forward",
        "identified-get",
    ],
)
async def test_home_activity_stream_projects_public_labels(
    example_app, path, tool, arguments, phase, label, public_star, hidden
) -> None:
    async with TestClient(example_app) as client:

        async def invoke():
            await _wait_for_feed(example_app)
            return await client.post(
                path,
                json={
                    "jsonrpc": "2.0",
                    "method": "tools/call",
                    "id": 612,
                    "params": {"name": tool, "arguments": arguments},
                },
                headers={"mcp-protocol-version": "2025-06-18"},
            )

        invocation = asyncio.create_task(invoke())
        stream = await client.sse("/feed", max_events=1, timeout=3)
        called = await invocation
        assert called.status == 200
        if hidden != "HTML-TO-PDF":
            assert hidden in called.text

    assert stream.status == 200
    (row,) = stream.events
    assert f"feed-phase--{phase}" in row.data
    assert f'<span class="feed-line">{label}</span>' in row.data
    assert 'class="activity-item is-arriving"' in row.data
    assert re.search(r'class="call-time mono">\d{2}:\d{2}:\d{2}<', row.data)
    assert "call-args" not in row.data
    assert hidden not in row.data
    if public_star:
        assert f'href="/star/orrery/{public_star}">orrery/{public_star}</a>' in row.data
    else:
        assert "href=" not in row.data


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("fixture-only-tool", {"name": "orrery/html-to-pdf", "note": "fixture only"}),
        ("get", {"name": "orrery/html-to-pdf"}),
        ("resolve_name", None),
        ("gaze_describe", ["fixture malformed argument"]),
    ],
    ids=["unmapped-tool", "ambiguous-get", "null-arguments", "non-object-arguments"],
)
async def test_home_activity_stream_uses_generic_label(example_app, tool, arguments) -> None:
    original_arguments = deepcopy(arguments)
    event = ToolCallEvent(
        tool_name=tool,
        arguments=arguments,
        result={"skill": "fixture-other-skill", "status": "ok"},
        timestamp=1_700_000_000.0,
    )
    async with TestClient(example_app) as client:

        async def emit():
            await _wait_for_feed(example_app)
            await example_app.tool_events.emit(event)

        invocation = asyncio.create_task(emit())
        stream = await client.sse("/feed", max_events=1, timeout=3)
        await invocation

    assert stream.status == 200
    (row,) = stream.events
    assert '<span class="feed-line">Calling a tool</span>' in row.data
    assert 'class="call-time mono">22:13:20<' in row.data
    assert "href=" not in row.data
    assert tool not in row.data
    assert "fixture" not in row.data
    assert event.arguments == original_arguments
    assert event.result == {"skill": "fixture-other-skill", "status": "ok"}
