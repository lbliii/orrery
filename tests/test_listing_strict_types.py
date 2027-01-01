"""Listing JSON fields must be strings, tool names unique and bounded, and DNS failures distinct."""

from __future__ import annotations

import json
import shutil

import pytest

import listings.dns_txt as dns_txt
from listings.dns_txt import dns_txt_lookup
from listings.schema import DNS_UNAVAILABLE, ListingError, parse_listing, verify_proof_of_control

LISTING_URL = "https://example.com/.well-known/orrery.json"
ENDPOINT = "https://mcp.example.com/invoice/mcp"


def _listing(**overrides: object) -> bytes:
    data: dict[str, object] = {
        "spec": "orrery-listing/0.2",
        "kind": "endpoint",
        "name": "publisher/invoice-check",
        "summary": "Check invoices",
        "use_when": ["Checking an invoice PDF"],
        "endpoint": ENDPOINT,
        "transport": "streamable-http",
        "tools": ["check"],
    }
    data.update(overrides)
    return json.dumps(data).encode()


def test_valid_listing_parses() -> None:
    doc = parse_listing(_listing(price_per_call="0.01", key_id="k1"))
    assert doc.tools == ("check",)
    assert doc.price_per_call == "0.01"


def test_non_string_fields_are_rejected() -> None:
    for field, value in (
        ("name", 7),
        ("summary", ["Check invoices"]),
        ("endpoint", 12),
        ("transport", True),
        ("alg", 1),
        ("price_per_call", 0.01),
        ("key_id", {"id": "k"}),
        ("contact", 5),
        ("inputs_summary", ["x"]),
    ):
        with pytest.raises(ListingError) as exc:
            parse_listing(_listing(**{field: value}))
        assert exc.value.code == "invalid_listing", field


def test_tools_reject_non_strings_duplicates_and_oversized_names() -> None:
    for tools in ([123, {"a": 1}, True], ["check", None], ["check", "check"], ["x" * 129]):
        with pytest.raises(ListingError) as exc:
            parse_listing(_listing(tools=tools))
        assert exc.value.code == "invalid_listing", tools
    assert parse_listing(_listing(tools=["x" * 128, "check"])).tools == ("x" * 128, "check")


def test_optional_empty_strings_stay_unset() -> None:
    doc = parse_listing(_listing(price_per_call="", contact=None))
    assert doc.price_per_call is None
    assert doc.contact is None


def test_skill_listing_rejects_non_string_fields() -> None:
    raw = json.dumps(
        {
            "spec": "orrery-listing/0.2",
            "kind": "skill",
            "name": "publisher/invoice-check",
            "summary": 5,
            "use_when": ["Checking"],
            "skill": {"path": ".orrery/skills/invoice-check/SKILL.md"},
        }
    ).encode()
    with pytest.raises(ListingError) as exc:
        parse_listing(raw)
    assert exc.value.code == "invalid_listing"


def test_use_when_rejects_non_strings() -> None:
    with pytest.raises(ListingError) as exc:
        parse_listing(_listing(use_when=["ok", 3]))
    assert exc.value.code == "invalid_listing"


def test_dns_lookup_raises_when_dig_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(ListingError) as exc:
        dns_txt_lookup("_orrery-verify.mcp.example.com")
    assert exc.value.code == DNS_UNAVAILABLE


def test_missing_dig_still_allows_well_known_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    from listings.schema import proof_token_for

    monkeypatch.setattr(dns_txt.shutil, "which", lambda _name: None)
    token = proof_token_for("publisher/invoice-check", ENDPOINT)
    method = verify_proof_of_control(
        LISTING_URL,
        ENDPOINT,
        desired_name="publisher/invoice-check",
        fetch=lambda _url: token.encode(),
    )
    assert method == "well_known"


def test_missing_dig_is_reported_when_well_known_proof_is_absent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dns_txt.shutil, "which", lambda _name: None)
    with pytest.raises(ListingError) as exc:
        verify_proof_of_control(
            LISTING_URL,
            ENDPOINT,
            desired_name="publisher/invoice-check",
            fetch=lambda _url: b"",
        )
    assert exc.value.code == DNS_UNAVAILABLE


def test_missing_txt_record_is_still_proof_of_control() -> None:
    with pytest.raises(ListingError) as exc:
        verify_proof_of_control(
            LISTING_URL,
            ENDPOINT,
            desired_name="publisher/invoice-check",
            dns_txt_lookup=lambda _host: (),
            fetch=lambda _url: b"",
        )
    assert exc.value.code == "proof_of_control"
