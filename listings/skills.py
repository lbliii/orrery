"""Skill Star bundles: SKILL.md plus helper files pinned to one repository commit."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

import yaml

MAX_SKILL_MD_BYTES = 64 * 1024
MAX_SKILL_FILE_BYTES = 64 * 1024
MAX_SKILL_FILES = 16
MAX_SKILL_BUNDLE_BYTES = 256 * 1024
SKILL_EXTENSIONS = frozenset(
    {".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".py", ".sh", ".js", ".ts"}
)
SKILL_FILE_NAME = "SKILL.md"

_SEGMENT = re.compile(r"[A-Za-z0-9._-]+")


def _error(code: str, message: str) -> Exception:
    from .schema import ListingError

    return ListingError(code, message)


@dataclass(frozen=True, slots=True)
class SkillDeclaration:
    """The ``skill`` object of a skill listing: repository paths only."""

    path: str
    files: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {"path": self.path, "files": list(self.files)}


@dataclass(frozen=True, slots=True)
class SkillFile:
    path: str
    text: str
    digest: str
    size: int

    @property
    def relative_path(self) -> str:
        return relative_skill_path(self.path)


@dataclass(frozen=True, slots=True)
class SkillBundle:
    """Ingested skill content with a sha256 digest per file and for the bundle."""

    path: str
    files: tuple[SkillFile, ...]
    bundle_digest: str

    @property
    def skill_md(self) -> SkillFile:
        return next(item for item in self.files if item.path == self.path)

    def file(self, relative: str) -> SkillFile | None:
        return next((item for item in self.files if item.relative_path == relative), None)

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "files": [
                {"path": item.path, "text": item.text, "digest": item.digest, "size": item.size}
                for item in self.files
            ],
            "bundle_digest": self.bundle_digest,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SkillBundle:
        return cls(
            path=data["path"],
            files=tuple(SkillFile(**item) for item in data["files"]),
            bundle_digest=data["bundle_digest"],
        )


def relative_skill_path(path: str) -> str:
    """``.orrery/skills/<slug>/references/a.md`` -> ``references/a.md``."""
    return "/".join(path.split("/")[3:])


def skill_root(slug: str) -> str:
    return f".orrery/skills/{slug}/"


def validate_skill_path(path: object, slug: str) -> str:
    """Require a plain relative path under ``.orrery/skills/<slug>/`` with an allowed extension."""
    if not isinstance(path, str) or not path:
        raise _error("invalid_skill_path", "skill paths must be non-empty strings")
    if path.startswith("/") or "\\" in path or "\x00" in path:
        raise _error("invalid_skill_path", f"skill path {path!r} must be relative")
    parts = path.split("/")
    if any(part in {"", ".", ".."} for part in parts) or not all(
        _SEGMENT.fullmatch(part) for part in parts
    ):
        raise _error("invalid_skill_path", f"skill path {path!r} is not a plain relative path")
    if not path.startswith(skill_root(slug)) or path == skill_root(slug):
        raise _error("invalid_skill_path", f"skill path {path!r} must be under {skill_root(slug)}")
    if PurePosixPath(path).suffix not in SKILL_EXTENSIONS:
        raise _error(
            "skill_file_type", f"skill file {path!r} must be UTF-8 text with an allowed extension"
        )
    return path


def parse_skill_declaration(value: object, slug: str) -> SkillDeclaration:
    if not isinstance(value, dict) or set(value) != {"path", "files"}:
        raise _error("invalid_skill", "skill must be an object with path and files")
    path = validate_skill_path(value["path"], slug)
    if path != f"{skill_root(slug)}{SKILL_FILE_NAME}":
        raise _error("invalid_skill", f"skill.path must be {skill_root(slug)}{SKILL_FILE_NAME}")
    files = value["files"]
    if not isinstance(files, list):
        raise _error("invalid_skill", "skill.files must be an array of paths")
    checked = tuple(validate_skill_path(item, slug) for item in files)
    if path in checked:
        raise _error("invalid_skill", "skill.files lists helper files only, not SKILL.md")
    if len(set(checked)) != len(checked):
        raise _error("invalid_skill", "skill.files must not repeat a path")
    if 1 + len(checked) > MAX_SKILL_FILES:
        raise _error(
            "skill_too_many_files", f"a skill bundle holds at most {MAX_SKILL_FILES} files"
        )
    return SkillDeclaration(path, tuple(sorted(checked)))


def _decode(path: str, raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _error("skill_not_text", f"skill file {path!r} is not UTF-8 text") from exc
    if "\x00" in text:
        raise _error("skill_not_text", f"skill file {path!r} is not UTF-8 text")
    return text


def check_skill_frontmatter(text: str) -> None:
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        raise _error("skill_frontmatter", "SKILL.md must start with YAML frontmatter")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        raise _error("skill_frontmatter", "SKILL.md frontmatter is not closed")
    try:
        data = yaml.safe_load("\n".join(lines[1:end]))
    except yaml.YAMLError as exc:
        raise _error("skill_frontmatter", "SKILL.md frontmatter is not valid YAML") from exc
    if not isinstance(data, dict):
        raise _error("skill_frontmatter", "SKILL.md frontmatter must be a mapping")
    for key in ("name", "description"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            raise _error("skill_frontmatter", f"SKILL.md frontmatter needs a {key}")


def bundle_digest(files: tuple[SkillFile, ...]) -> str:
    """sha256 over the sorted (path, file digest) pairs of the whole bundle."""
    material = json.dumps(
        sorted([item.path, item.digest] for item in files), separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(material).hexdigest()


def ingest_skill_bundle(declaration: SkillDeclaration, read: Callable[[str], bytes]) -> SkillBundle:
    """Read every declared file through ``read`` (pinned to the verified commit) and digest it."""
    files: list[SkillFile] = []
    total = 0
    for path in (declaration.path, *declaration.files):
        raw = read(path)
        limit = MAX_SKILL_MD_BYTES if path == declaration.path else MAX_SKILL_FILE_BYTES
        if len(raw) > limit:
            raise _error("skill_file_too_large", f"skill file {path!r} exceeds 64 KiB")
        total += len(raw)
        if total > MAX_SKILL_BUNDLE_BYTES:
            raise _error("skill_bundle_too_large", "skill bundle exceeds 256 KiB")
        text = _decode(path, raw)
        if path == declaration.path:
            check_skill_frontmatter(text)
        files.append(SkillFile(path, text, hashlib.sha256(raw).hexdigest(), len(raw)))
    bundle = tuple(files)
    return SkillBundle(declaration.path, bundle, bundle_digest(bundle))
