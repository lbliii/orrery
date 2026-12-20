"""Connect uses live records and keeps its setup links reachable."""

from __future__ import annotations

import re
from html import unescape
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from chirp.testing import TestClient

from discovery import MCP_PROTOCOL_VERSION
from scripts.canary_world_time import parse_envelope, verify

pytestmark = pytest.mark.issue(559)


async def test_first_prompt_resolves_and_returns_a_verifiable_receipt(
    example_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORRERY_PUBLIC_ORIGIN", "https://orrery.lol/")
    async with TestClient(example_app) as client:
        page = await client.get("/connect")
        assert page.status == 200
        assert 'value="https://orrery.lol/mcp"' in page.text
        field = re.search(r'<textarea[^>]*aria-label="World Time prompt"[^>]*>([^<]+)', page.text)
        assert field
        prompt = unescape(field[1])
        readme = (Path(__file__).resolve().parents[1] / "README.md").read_text()
        assert prompt in " ".join(readme.split())
        name = re.search(r"Resolve (orrery/[a-z-]+)", prompt)
        assert name

        resolved = await client.get(f"/api/resolve?name={name[1]}")
        assert resolved.status == 200
        endpoint = urlsplit(resolved.json["endpoint"]).path
        assert resolved.json["name"] == name[1]
        result = await client.post(
            endpoint,
            headers={"MCP-Protocol-Version": MCP_PROTOCOL_VERSION},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "answer", "arguments": {}},
            },
        )
        assert result.status == 200
        envelope = parse_envelope(result.json["result"]["content"][0]["text"])
        assert envelope["payload"]["timezone"] == "UTC"
        assert envelope["payload"]["source"]
        assert envelope["key_id"] == resolved.json["key_id"]
        keys = await client.get("/.well-known/orrery/keys.json")
        assert keys.status == 200
        verify(envelope, keys.json)


async def test_connect_links_with_project_intake_disabled(example_app) -> None:
    async with TestClient(example_app) as client:
        page = await client.get("/connect")
        assert page.status == 200
        main = page.text.split('<main id="main"', 1)[1].split("</main>", 1)[0]
        links = {unescape(url) for url in re.findall(r'<a href="(/[^"]+)"', main)}
        assert {"/projects", "/resolve", "/receipts", "/how-it-works"} <= links
        for link in sorted(links):
            destination = await client.get(link.partition("#")[0])
            assert destination.status == 200, link

        assert "When applications are open, sign in under" in main
        projects = await client.get("/projects")
        assert 'href="/projects/account"' not in projects.text
        assert 'href="/projects/apply"' not in projects.text
        assert (await client.get("/projects/apply")).status == 404
