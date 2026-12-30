"""Read-only skill publisher. All routes and contents are pinned at build time."""

import base64
import hashlib
import json
import os
import re
import secrets
from pathlib import Path

from chirp import App, AppConfig, JSONResponse, Request
from chirp.http.response import Response
from chirp.skill import Skill
from chirp.tools._validation import ToolArgumentsError
from chirp.tools.handler import handle_mcp_request
from chirp.tools.registry import ToolDef, ToolRegistry
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

TOOL = "read_skill"
GUIDES = json.loads(Path(__file__).with_name("guides.json").read_text())


def make_app(origin, private):
    if not re.fullmatch(r"https://[a-z0-9.-]+", origin):
        raise ValueError("A canonical HTTPS publisher origin is required")
    public = private.public_key().public_bytes_raw()
    kid = "guides-" + hashlib.sha256(public).hexdigest()[:20]
    app = App(
        config=AppConfig.from_env(
            secret_key=secrets.token_hex(32),
            debug=False,
            worker_mode="async",
            workers=1,
            max_request_body_size=65536,
            max_upload_size=65536,
            env="production",
        )
    )
    keys = []
    index = []

    @app.route("/", referenced=True)
    async def directory(request: Request):
        return JSONResponse.from_value(
            {
                "publisher": "Open-source skill guides",
                "usage": "Connect to a guide’s MCP endpoint and call read_skill with no arguments. The signed result contains Markdown and its source revision.",
                "public_keys": origin + "/.well-known/orrery/keys.json",
                "guides": index,
            }
        )

    @app.route("/health", referenced=True)
    async def health(request: Request):
        return JSONResponse.from_value({"ok": True, "guides": len(GUIDES)})

    @app.route("/.well-known/orrery/keys.json", referenced=True)
    async def key_set(request: Request):
        return JSONResponse.from_value(
            {"keys": keys, "key_set_url": origin + "/.well-known/orrery/keys.json"}
        )

    def mount(name, record):
        if not re.fullmatch(r"[a-z][a-z0-9-]+/[a-z][a-z0-9-]+", name):
            raise ValueError("Invalid guide name")
        payload = record["payload"]
        if not re.fullmatch("[0-9a-f]{40}", payload["revision"]):
            raise ValueError("Invalid guide revision")
        path = f"/{name}/{payload['revision']}/mcp"
        if (
            payload["name"] != name
            or hashlib.sha256(payload["markdown"].encode()).hexdigest() != payload["sha256"]
        ):
            raise ValueError("Guide integrity mismatch")
        index.append(
            {
                "name": name,
                "endpoint": origin + path,
                "source": payload["source"],
                "sha256": payload["sha256"],
            }
        )
        keys.append(
            {
                "kty": "OKP",
                "crv": "Ed25519",
                "alg": "EdDSA",
                "use": "sig",
                "kid": kid,
                "x": base64.urlsafe_b64encode(public).rstrip(b"=").decode(),
                "star": name,
                "envelope_alg": "Ed25519",
            }
        )
        skill = Skill(
            name, version=payload["revision"], private_key=private, public_key=public, key_id=kid
        )

        @skill.tool(TOOL, description=record["summary"])
        def read_skill():
            return payload

        def read(**arguments):
            if arguments:
                raise ToolArgumentsError("read_skill accepts no arguments")
            return {
                "status": "ok",
                "skill": name,
                "tool": TOOL,
                "payload": payload,
                "envelope_wire": read_skill().to_wire(),
            }

        registry = ToolRegistry(
            [
                ToolDef(
                    name=TOOL,
                    description=record["summary"],
                    handler=read,
                    schema={"type": "object", "properties": {}, "additionalProperties": False},
                )
            ],
            app.tool_events,
        )

        async def mcp(request: Request):
            if request.headers.get("origin") not in (None, origin):
                return Response("Forbidden", status=403)
            return await handle_mcp_request(request, registry)

        async def consent(request: Request):
            return JSONResponse.from_value(
                {"repo_id": record["repo_id"], "name": name, "endpoint": origin + path}
            )

        ident = name.replace("/", "_").replace("-", "_")
        app.route(path, methods=["POST"], name="guide_" + ident, referenced=True)(mcp)
        app.route(
            f"/.well-known/orrery-project/{name}.json", name="consent_" + ident, referenced=True
        )(consent)

    for name, record in GUIDES.items():
        mount(name, record)
    return app


if __name__ == "__main__":
    origin = os.environ.get("GUIDE_ORIGIN") or "https://" + os.environ["RAILWAY_PUBLIC_DOMAIN"]
    key = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(os.environ["GUIDE_SIGNING_KEY"]))
    make_app(origin, key).run()
