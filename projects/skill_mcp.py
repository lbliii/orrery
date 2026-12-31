"""Aggregate ``/mcp`` additions for Skill Stars: resources, prompts and read counting."""

from __future__ import annotations

import json
import time
from typing import Any

from chirp.http.request import Request
from chirp.http.response import Response
from chirp.tools.events import ToolCallEvent
from chirp.tools.handler import _validate_routing_headers

from .skill_serving import get_prompt, list_prompts, list_resources, read_resource

SKILL_METHODS = frozenset({"resources/list", "resources/read", "prompts/list", "prompts/get"})
READ_TOOL = "read_skill"


def _json(status: int, body: dict[str, Any]) -> Response:
    return Response(
        body=json.dumps(body, ensure_ascii=False),
        status=status,
        content_type="application/json; charset=utf-8",
    )


def _result(rpc_id: Any, result: dict[str, Any]) -> Response:
    return _json(200, {"jsonrpc": "2.0", "result": result, "id": rpc_id})


def _rpc_error(rpc_id: Any, code: int, message: str) -> Response:
    return _json(200, {"jsonrpc": "2.0", "error": {"code": code, "message": message}, "id": rpc_id})


async def record_read(app: Any, name: str, via: str, path: str | None = None) -> None:
    """Count one Skill Star read as an invocation, like a Hosted Star tool call."""
    arguments: dict[str, Any] = {"name": name, "via": via}
    if path:
        arguments["path"] = path
    await app.tool_events.emit(
        ToolCallEvent(
            tool_name=READ_TOOL,
            arguments=arguments,
            result={"status": "ok", "name": name},
            timestamp=time.time(),
        )
    )


class SkillMCPMiddleware:
    """Answer MCP resource and prompt methods on ``/mcp`` and advertise those capabilities."""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, request: Request, next_handler):
        if request.path != "/mcp" or request.method != "POST":
            return await next_handler(request)
        try:
            body = json.loads(await request.body() or b"null")
        except ValueError, UnicodeDecodeError:
            body = None
        method = body.get("method") if isinstance(body, dict) else None
        if method in SKILL_METHODS and "id" in body:
            header_error = _validate_routing_headers(request, body, rpc_id=body.get("id"))
            if header_error is not None:
                return header_error
            return await self._handle(method, body)
        response = await next_handler(request)
        if method in {"initialize", "server/discover"}:
            response = _advertise(response)
        return response

    async def _handle(self, method: str, body: dict[str, Any]) -> Response:
        rpc_id = body.get("id")
        params = body.get("params") if isinstance(body.get("params"), dict) else {}
        if method == "resources/list":
            return _result(rpc_id, {"resources": list_resources()})
        if method == "prompts/list":
            return _result(rpc_id, {"prompts": list_prompts()})
        if method == "resources/read":
            result, name = read_resource(params.get("uri"))
            if result is None or name is None:
                return _rpc_error(rpc_id, -32002, "Resource not found")
            await record_read(self.app, name, "resource")
            return _result(rpc_id, result)
        result, name = get_prompt(params.get("name"))
        if result is None or name is None:
            return _rpc_error(rpc_id, -32602, "Prompt not found")
        await record_read(self.app, name, "prompt")
        return _result(rpc_id, result)


def _advertise(response: Response) -> Response:
    try:
        payload = json.loads(response.body)
    except ValueError, TypeError:
        return response
    result = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(result, dict) or not isinstance(result.get("capabilities"), dict):
        return response
    result["capabilities"] = {
        **result["capabilities"],
        "resources": {},
        "prompts": {},
    }
    from dataclasses import replace

    return replace(response, body=json.dumps(payload, ensure_ascii=False))
