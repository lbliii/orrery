"""Domain proof of control uses registrable domains from the Public Suffix List."""

from __future__ import annotations

import json

import pytest

from listings.schema import ListingError, assert_proof_of_control, parse_listing


def _endpoint_listing(endpoint: str) -> bytes:
    return json.dumps(
        {
            "spec": "orrery-listing/0.2",
            "kind": "endpoint",
            "name": "publisher/invoice-check",
            "summary": "Check invoices",
            "use_when": ["Checking an invoice PDF"],
            "endpoint": endpoint,
            "transport": "streamable-http",
            "tools": ["check"],
        }
    ).encode()


@pytest.mark.parametrize(
    ("listing_url", "endpoint"),
    [
        (
            "https://example.com/.well-known/orrery.json",
            "https://mcp.example.com/invoice/mcp",
        ),
        ("https://acme.github.io/.well-known/orrery.json", "https://acme.github.io/mcp"),
        ("https://docs.acme.co.uk/.well-known/orrery.json", "https://api.acme.co.uk/mcp"),
        ("https://shop.example.com.au/orrery.json", "https://mcp.example.com.au/mcp"),
    ],
)
def test_same_registrable_domain_passes(listing_url: str, endpoint: str) -> None:
    assert_proof_of_control(listing_url, endpoint)


@pytest.mark.parametrize(
    ("listing_url", "endpoint"),
    [
        (
            "https://attacker.github.io/.well-known/orrery.json",
            "https://victim.github.io/mcp",
        ),
        ("https://evil.co.uk/.well-known/orrery.json", "https://bank.co.uk/mcp"),
        ("https://evil.pages.dev/.well-known/orrery.json", "https://bank.pages.dev/mcp"),
        (
            "https://evil.blogspot.com/.well-known/orrery.json",
            "https://bank.blogspot.com/mcp",
        ),
        ("https://evil.com.au/.well-known/orrery.json", "https://bank.com.au/mcp"),
        ("https://github.io/.well-known/orrery.json", "https://victim.github.io/mcp"),
    ],
)
def test_tenants_on_a_shared_suffix_do_not_share_control(listing_url: str, endpoint: str) -> None:
    with pytest.raises(ListingError) as exc:
        assert_proof_of_control(listing_url, endpoint)
    assert exc.value.code == "proof_of_control"


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://user:pass@mcp.example.com/mcp",
        "https://user@mcp.example.com/mcp",
        "https://mcp.example.com./mcp",
        "https://localhost/mcp",
        "https://api.localhost/mcp",
        "https://printer.local/mcp",
        "https://svc.internal/mcp",
        "https://intranet/mcp",
        "https://127.0.0.1/mcp",
        "https://10.0.0.5/mcp",
        "https://192.168.1.10/mcp",
        "https://169.254.169.254/mcp",
        "https://[::1]/mcp",
        "https://[fd00::1]/mcp",
    ],
)
def test_endpoint_rejects_credentials_trailing_dots_and_local_hosts(endpoint: str) -> None:
    with pytest.raises(ListingError) as exc:
        parse_listing(_endpoint_listing(endpoint))
    assert exc.value.code == "invalid_listing"


def test_public_endpoint_still_parses() -> None:
    doc = parse_listing(_endpoint_listing("https://mcp.example.com/invoice/mcp"))
    assert doc.endpoint == "https://mcp.example.com/invoice/mcp"


@pytest.mark.parametrize(
    "listing_url",
    [
        "https://user:pass@example.com/.well-known/orrery.json",
        "https://example.com./.well-known/orrery.json",
        "https://127.0.0.1/.well-known/orrery.json",
        "http://example.com/.well-known/orrery.json",
    ],
)
def test_listing_url_must_be_a_public_https_url(listing_url: str) -> None:
    with pytest.raises(ListingError) as exc:
        assert_proof_of_control(listing_url, "https://mcp.example.com/invoice/mcp")
    assert exc.value.code == "invalid_listing"
