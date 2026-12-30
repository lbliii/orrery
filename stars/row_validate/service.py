"""Pure static validation of one bounded public-source row shape."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping

from .contract import DEFAULT_PROFILE, MAX_ERRORS, PROFILES


def _digest(definition: Mapping[str, object]) -> str:
    canonical = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return f"sha256:{hashlib.sha256(canonical.encode()).hexdigest()}"


# Profiles are static. Cache only contract data, never caller input or results.
_PROFILES = {
    name: (definition["version"], _digest(definition), definition["fields"])
    for name, definition in PROFILES.items()
}
_PATTERNS = {
    rule["pattern"]: re.compile(rule["pattern"])
    for definition in PROFILES.values()
    for rule in definition["fields"].values()
    if rule["type"] == "string"
}


def _is_airport(value: object) -> bool:
    return (
        type(value) is str
        and len(value) == 3
        and value.isascii()
        and value.isalpha()
        and value.isupper()
    )


def _airport_row(row: object) -> dict[str, object] | None:
    """Recognize ordinary valid rows. Leave other mappings and diagnostics to _errors."""
    if type(row) is not dict or len(row) != 3:
        return None
    origin = row.get("origin")
    destination = row.get("destination")
    count = row.get("count")
    if _is_airport(origin) and _is_airport(destination) and type(count) is int and count >= 0:
        return {"origin": origin, "destination": destination, "count": count}
    return None


def validate(profile: str = DEFAULT_PROFILE, row: object = None) -> dict[str, object]:
    """Validate without fetching, storing, or echoing caller-provided values."""
    definition = _PROFILES.get(profile)
    if definition is None:
        return {"error": "profile_not_allowed", "profile": profile, "live_at_call": True}
    version, digest, fields = definition
    normalized = _airport_row(row) if profile == "flights-airport" and version == "1" else None
    errors = [] if normalized is not None else _errors(row, fields)
    truncated = len(errors) > MAX_ERRORS
    result: dict[str, object] = {
        "profile": profile,
        "profile_version": version,
        "profile_digest": digest,
        "valid": not errors,
        "errors": errors[:MAX_ERRORS] if truncated else errors,
        "errors_truncated": truncated,
        "live_at_call": True,
    }
    if normalized is not None:
        result["normalized_row"] = normalized
    elif not errors:
        assert isinstance(row, Mapping)
        result["normalized_row"] = {field: row[field] for field in fields}
    return result


def _errors(row: object, fields: Mapping[str, object]) -> list[dict[str, str]]:
    if not isinstance(row, Mapping):
        return [{"path": "$", "code": "type", "expected": "object"}]
    errors: list[dict[str, str]] = []
    for name, rule in fields.items():
        assert isinstance(rule, Mapping)
        if name not in row:
            errors.append({"path": f"$.{name}", "code": "required", "expected": "present"})
            continue
        value = row[name]
        if rule["type"] == "string":
            if not isinstance(value, str):
                errors.append({"path": f"$.{name}", "code": "type", "expected": "string"})
            elif not _PATTERNS[rule["pattern"]].fullmatch(value):
                errors.append(
                    {"path": f"$.{name}", "code": "pattern", "expected": "uppercase IATA code"}
                )
        elif not isinstance(value, int) or isinstance(value, bool):
            errors.append({"path": f"$.{name}", "code": "type", "expected": "integer"})
        elif value < int(rule["minimum"]):
            errors.append({"path": f"$.{name}", "code": "minimum", "expected": "integer >= 0"})
    for name in sorted(set(row) - set(fields)):
        errors.append(
            {"path": f"$.{name}", "code": "additional_property", "expected": "no extra fields"}
        )
    return errors
