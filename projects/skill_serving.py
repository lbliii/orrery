"""Serve published Skill Stars from Orrery's aggregate MCP: read_skill, resources and prompts."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

from listings.skills import SKILL_FILE_NAME, SkillBundle

RESOURCE_PREFIX = "orrery://skills/"
_NAME = re.compile(r"[a-z][a-z0-9-]{0,62}/[a-z][a-z0-9-]{1,62}")
_RELATIVE = re.compile(r"[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*")

SkillSource = Callable[[], dict[str, SkillBundle]]
_source: SkillSource | None = None


def configure_skill_source(source: SkillSource | None) -> None:
    global _source
    _source = source


def published_skills() -> dict[str, SkillBundle]:
    if _source is None:
        return {}
    try:
        return _source()
    except Exception:
        return {}


def _safe_relative(path: object) -> bool:
    return (
        isinstance(path, str)
        and _RELATIVE.fullmatch(path) is not None
        and not any(part in {".", ".."} for part in path.split("/"))
    )


def _error(code: str, message: str) -> dict[str, Any]:
    return {"status": "error", "error": code, "message": message}


def read_skill_payload(name: object, path: object = None) -> tuple[dict[str, Any], bool]:
    """Return (payload, served). ``served`` is true only when content was returned."""
    if not isinstance(name, str) or _NAME.fullmatch(name) is None:
        return _error("invalid_name", "name must be <prefix>/<slug>"), False
    bundle = published_skills().get(name)
    if bundle is None:
        return _error("not_found", f"No published Skill Star named {name!r}"), False
    if path is None or path == "" or path == SKILL_FILE_NAME:
        item = bundle.skill_md
        return {
            "status": "ok",
            "name": name,
            "kind": "skill",
            "path": SKILL_FILE_NAME,
            "text": item.text,
            "digest": item.digest,
            "files": [
                {"path": f.relative_path, "digest": f.digest, "size": f.size} for f in bundle.files
            ],
            "bundle_digest": bundle.bundle_digest,
        }, True
    if not _safe_relative(path):
        return _error("invalid_path", "path must be a relative file path inside the skill"), False
    item = bundle.file(path)
    if item is None:
        return _error("file_not_found", f"{name!r} has no file {path!r}"), False
    return {
        "status": "ok",
        "name": name,
        "kind": "skill",
        "path": item.relative_path,
        "text": item.text,
        "digest": item.digest,
        "bundle_digest": bundle.bundle_digest,
    }, True


def list_resources() -> list[dict[str, Any]]:
    resources = []
    for name, bundle in sorted(published_skills().items()):
        for item in bundle.files:
            resources.append(
                {
                    "uri": f"{RESOURCE_PREFIX}{name}/{item.relative_path}",
                    "name": f"{name}/{item.relative_path}",
                    "mimeType": _mime(item.relative_path),
                }
            )
    return resources


def _mime(path: str) -> str:
    if path.endswith(".md"):
        return "text/markdown"
    if path.endswith(".json"):
        return "application/json"
    return "text/plain"


def read_resource(uri: object) -> tuple[dict[str, Any] | None, str | None]:
    """Return (result, star name) for a skill resource URI, or (None, None) when unknown."""
    if not isinstance(uri, str) or not uri.startswith(RESOURCE_PREFIX):
        return None, None
    parts = uri[len(RESOURCE_PREFIX) :].split("/", 2)
    if len(parts) != 3:
        return None, None
    name = f"{parts[0]}/{parts[1]}"
    relative = parts[2]
    if _NAME.fullmatch(name) is None or not _safe_relative(relative):
        return None, None
    bundle = published_skills().get(name)
    if bundle is None:
        return None, None
    item = bundle.file(relative)
    if item is None:
        return None, None
    return {
        "contents": [
            {
                "uri": uri,
                "mimeType": _mime(relative),
                "text": item.text,
                "_meta": {"digest": item.digest, "bundle_digest": bundle.bundle_digest},
            }
        ]
    }, name


def list_prompts() -> list[dict[str, Any]]:
    return [
        {"name": name, "description": bundle.skill_md.text and _description(bundle)}
        for name, bundle in sorted(published_skills().items())
    ]


def _description(bundle: SkillBundle) -> str:
    lines = bundle.skill_md.text.lstrip("\ufeff").splitlines()
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), 0)
    for line in lines[1:end]:
        if line.startswith("description:"):
            return line.partition(":")[2].strip().strip("\"'")
    return ""


def get_prompt(name: object) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(name, str):
        return None, None
    bundle = published_skills().get(name)
    if bundle is None:
        return None, None
    messages = [{"role": "user", "content": {"type": "text", "text": bundle.skill_md.text}}]
    for item in bundle.files:
        if item is bundle.skill_md:
            continue
        messages.append(
            {
                "role": "user",
                "content": {
                    "type": "resource",
                    "resource": {
                        "uri": f"{RESOURCE_PREFIX}{name}/{item.relative_path}",
                        "mimeType": _mime(item.relative_path),
                        "text": item.text,
                    },
                },
            }
        )
    return {"description": _description(bundle), "messages": messages}, name


def json_text(payload: dict[str, Any]) -> str:
    return json.dumps(payload, ensure_ascii=False)
