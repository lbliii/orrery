import hashlib
import json
from types import MappingProxyType

import pytest

from stars.builtins import builtin_registry
from stars.row_validate.contract import DEFAULT_PROFILE, MAX_ERRORS, PROFILES, tool_schemas
from stars.row_validate.service import validate
from stars.row_validate.skill import build_skill

ROW = {"origin": "ABE", "destination": "ATL", "count": 853}


def test_valid_row_returns_normalized_value_and_deterministic_profile_digest() -> None:
    definition = PROFILES[DEFAULT_PROFILE]
    canonical = json.dumps(definition, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    # Review the shortcut if the v1 field rules change.
    digest = hashlib.sha256(canonical.encode()).hexdigest()
    assert digest == "1e96bdda6f98ec758f7867b5d0ed8e693f0fc8b086165875d5e524cafcea87be"
    row = {"count": 0, "destination": "ATL", "origin": "ABE"}
    result = validate(row=row)
    assert result == {
        "profile": DEFAULT_PROFILE,
        "profile_version": "1",
        "profile_digest": f"sha256:{digest}",
        "valid": True,
        "errors": [],
        "errors_truncated": False,
        "live_at_call": True,
        "normalized_row": row,
    }
    assert list(result["normalized_row"]) == list(definition["fields"])
    result["normalized_row"]["origin"] = "XYZ"
    result["errors"].append({})
    assert row["origin"] == "ABE"
    second = validate(row=row)
    assert second["normalized_row"] == row
    assert second["errors"] == []


@pytest.mark.parametrize(
    ("field", "value", "code"),
    [
        ("origin", "AZZ", None),
        ("origin", "ÄBC", "pattern"),
        ("destination", "A1B", "pattern"),
        ("origin", "AAA\n", "pattern"),
        ("destination", "aBC", "pattern"),
        ("origin", None, "type"),
        ("count", 2**128, None),
        ("count", True, "type"),
        ("count", 1.0, "type"),
        ("count", -1, "minimum"),
    ],
)
def test_plain_dict_agrees_with_schema_validation(
    field: str, value: object, code: str | None
) -> None:
    row = ROW | {field: value}
    result = validate(row=row)
    assert result == validate(row=MappingProxyType(row))
    if code is None:
        assert result["valid"] and result["normalized_row"] == row
    else:
        assert result["errors"][0]["code"] == code
        assert "normalized_row" not in result


@pytest.mark.parametrize("overflow", [0, 1])
def test_missing_fields_precede_sorted_extra_keys_at_error_limit(overflow: int) -> None:
    extras = [f"extra{i}" for i in range(MAX_ERRORS - 1 + overflow)]
    row = {"origin": "ABE", "destination": "ATL"} | dict.fromkeys(reversed(extras), "secret")
    result = validate(row=row)
    paths = ["$.count", *(f"$.{name}" for name in sorted(extras))]
    assert [error["path"] for error in result["errors"]] == paths[:MAX_ERRORS]
    assert result["errors_truncated"] is bool(overflow)
    assert "normalized_row" not in result
    assert "secret" not in json.dumps(result)


def test_invalid_type_pattern_count_missing_and_extra_fields_are_structured() -> None:
    result = validate(
        "flights-airport", {"origin": "ab", "destination": 3, "count": -1, "extra": 1}
    )
    assert result["valid"] is False
    assert {(item["path"], item["code"]) for item in result["errors"]} == {
        ("$.origin", "pattern"),
        ("$.destination", "type"),
        ("$.count", "minimum"),
        ("$.extra", "additional_property"),
    }
    assert (
        validate("flights-airport", {"origin": "ABE", "count": 1})["errors"][0]["code"]
        == "required"
    )


def test_unknown_profile_and_package_contract() -> None:
    assert validate("other", ROW)["error"] == "profile_not_allowed"
    assert set(tool_schemas()) == {"validate"}
    assert {item.name for item in build_skill()._pending} == {"validate"}
    assert (
        next(
            item for item in builtin_registry() if item.name == "orrery/row-validate"
        ).direct_mcp_path
        == "/stars/row-validate/mcp"
    )
