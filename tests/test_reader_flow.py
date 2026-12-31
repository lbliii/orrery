"""Confirm the first Connect request points to a free public Star."""

from html.parser import HTMLParser

import pytest
from chirp.testing import TestClient

from tests.test_public_journey import Links


class FirstRequest(HTMLParser):
    def __init__(self, html: str) -> None:
        super().__init__()
        self.url = ""
        self.prompt = ""
        self._in_prompt = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        fields = dict(attrs)
        if tag == "input" and fields.get("aria-label") == "Public MCP URL":
            self.url = fields["value"]
        self._in_prompt = tag == "textarea" and fields.get("aria-label") == "World Time prompt"

    def handle_endtag(self, tag: str) -> None:
        if tag == "textarea":
            self._in_prompt = False

    def handle_data(self, data: str) -> None:
        if self._in_prompt:
            self.prompt += data


@pytest.mark.issue(593)
async def test_connect_first_request_matches_a_free_public_star(
    example_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ORRERY_PUBLIC_ORIGIN", "https://orrery.lol")
    async with TestClient(example_app) as client:
        connect = await client.get("/connect")
        assert connect.status == 200
        request = FirstRequest(connect.text)
        assert request.url == "https://orrery.lol/mcp"
        assert "orrery/world-time" in request.prompt
        assert "current UTC time" in request.prompt
        assert "signed receipt" in request.prompt
        assert "/projects" in Links(connect.text).destinations
        assert "/star/orrery/world-time" in Links(connect.text).destinations

        catalog = await client.get("/stars")
        assert "/projects" in Links(connect.text).destinations
        assert "/star/orrery/world-time" in Links(catalog.text).destinations
        resolved = await client.get("/api/resolve?name=orrery/world-time")
        assert resolved.status == 200
        record = resolved.json
        assert record["name"] == "orrery/world-time"
        assert record["visibility"] == "public"
        assert record["price_per_call"] is None
