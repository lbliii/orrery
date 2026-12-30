"""Warm MCP resolves reuse bundled definitions while results stay request-local."""

import json
from dataclasses import replace

import pytest
from chirp.testing import TestClient

from catalog.example_arguments import example_arguments_for_tools
from catalog.star_page import load_tool_contracts
from stars._core import registry
from stars.builtins import builtin_registry
from tests.test_sky_vitals import _modern_mcp_headers, _modern_mcp_params

_NAME = "orrery/row-validate"


async def test_resolve_uses_boot_definitions_without_reloading_manifests(
    example_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_load(package):
        pytest.fail(f"reloaded bundled manifest for {package}")

    async with TestClient(example_app) as client:
        monkeypatch.setattr(registry, "load_builtin_star_definition", unexpected_load)
        receipts = []
        for call_id in (1, 2):
            response = await client.post(
                "/mcp",
                headers=_modern_mcp_headers("tools/call", "resolve_name"),
                json={
                    "jsonrpc": "2.0",
                    "id": call_id,
                    "method": "tools/call",
                    "params": _modern_mcp_params(name="resolve_name", arguments={"name": _NAME}),
                },
            )
            assert response.status == 200
            body = json.loads(json.loads(response.text)["result"]["content"][0]["text"])
            assert body["payload"]["name"] == _NAME
            assert body["payload"]["example_arguments"]["validate"] == {
                "profile": "flights-airport",
                "row": {"origin": "ABE", "destination": "ATL", "count": 853},
            }
            receipts.append(body["envelope_wire"])
        assert receipts[0]["nonce"] != receipts[1]["nonce"]


def test_registry_additions_do_not_leak_into_builtins() -> None:
    local = builtin_registry()
    extra = replace(local.get(_NAME), name="test/local-only")
    local.register(extra)
    assert extra.name not in builtin_registry()
    assert load_tool_contracts(extra.name) == {}
    assert example_arguments_for_tools(extra.name, extra.tools) == {"validate": {}}
