"""Offline project publisher consent checks (ADR 0014 / #581)."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from listings.fetch import MAX_BYTES, PublicHTTPSResponse
from listings.schema import ListingError, parse_listing
from projects.consent import CONSENT_VALIDITY, check_release_consent
from projects.github import SourceError
from projects.source import ReleasePreview, RepositoryIdentity, StarPreview

pytestmark = pytest.mark.issue(581)
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _star(slug="quickstart", endpoint="https://publisher.example:443/mcp?channel=stable"):
    raw = json.dumps(
        {
            "spec": "orrery-listing/0.2",
            "kind": "endpoint",
            "name": f"chirp/{slug}",
            "summary": "A short guide to the project.",
            "endpoint": endpoint,
            "use_when": ["Starting with the project."],
            "tools": ["quickstart"],
        }
    ).encode()
    origin = endpoint.split("/", 3)[:3]
    url = "/".join(origin) + f"/.well-known/orrery-project/chirp/{slug}.json"
    return StarPreview(f".orrery/stars/{slug}.json", parse_listing(raw), url)


def _preview(*stars):
    return ReleasePreview(
        RepositoryIdentity(123, 456, "https://github.com/example/chirp", "main"),
        "chirp",
        "a" * 40,
        "b" * 40,
        "sha256:" + "c" * 64,
        stars,
    )


def _document(star, **changes):
    return json.dumps(
        {"repo_id": 123, "name": star.name, "endpoint": star.endpoint} | changes
    ).encode()


def _check(star, response):
    return check_release_consent(
        _preview(star), transport=lambda *args, **kwargs: response, clock=lambda: NOW
    ).stars[0]


def test_fetches_exact_consent_urls_and_verifies_exact_preview_until_expiry():
    first = _star()
    second = _star("upgrade", "https://other.publisher.example/v2/mcp#tool")
    release = _preview(first, second)
    urls = []

    def transport(url, *, timeout):
        assert 0 < timeout <= 8
        urls.append(url)
        return PublicHTTPSResponse(
            200, _document({first.consent_url: first, second.consent_url: second}[url])
        )

    evidence = check_release_consent(release, transport=transport, clock=lambda: NOW)
    assert urls == [
        "https://publisher.example:443/.well-known/orrery-project/chirp/quickstart.json",
        "https://other.publisher.example/.well-known/orrery-project/chirp/upgrade.json",
    ]
    assert all(check.status == "verified" and check.checked_at == NOW for check in evidence.stars)
    assert evidence.is_verified(release, now=NOW)
    assert evidence.is_verified(release, now=NOW + CONSENT_VALIDITY - timedelta(microseconds=1))
    assert not evidence.is_verified(release, now=NOW + CONSENT_VALIDITY)
    assert not evidence.is_verified(release, now=NOW - timedelta(seconds=1))
    assert not evidence.is_verified(replace(release, commit="d" * 40), now=NOW)
    assert not evidence.is_verified(replace(release, manifest_digest="sha256:" + "d" * 64), now=NOW)
    assert not evidence.is_verified(replace(release, stars=(first,)), now=NOW)
    changed = replace(first, listing=replace(first.listing, content_digest="sha256:" + "e" * 64))
    assert not evidence.is_verified(replace(release, stars=(changed, second)), now=NOW)


@pytest.mark.issue(601)
def test_transport_timeout_stays_within_cap_at_clock_rounding_boundary(monkeypatch):
    started = math.nextafter(511.0, 0.0)
    monkeypatch.setattr("projects.consent.monotonic", lambda: started)
    star = _star()

    def transport(url, *, timeout):
        assert timeout == 8
        return PublicHTTPSResponse(200, _document(star))

    result = check_release_consent(_preview(star), transport=transport, clock=lambda: NOW)
    assert result.stars[0].status == "verified"


@pytest.mark.issue(601)
def test_rejects_response_at_request_deadline(monkeypatch):
    times = iter((100.0, 100.0, 108.0))
    monkeypatch.setattr("projects.consent.monotonic", lambda: next(times))
    star = _star()

    def transport(url, *, timeout):
        assert timeout == 8
        return PublicHTTPSResponse(200, _document(star))

    result = check_release_consent(_preview(star), transport=transport, clock=lambda: NOW)
    assert (result.stars[0].status, result.stars[0].reason) == ("temporary_error", "fetch_timeout")


@pytest.mark.issue(601)
def test_limits_request_to_remaining_release_budget(monkeypatch):
    times = iter((100.0, 127.0, 130.0, 130.0))
    monkeypatch.setattr("projects.consent.monotonic", lambda: next(times))
    first, second = _star(), _star("upgrade")
    calls = []

    def transport(url, *, timeout):
        calls.append((url, timeout))
        return PublicHTTPSResponse(200, _document(first))

    result = check_release_consent(_preview(first, second), transport=transport, clock=lambda: NOW)
    assert calls == [(first.consent_url, 3.0)]
    assert [(star.status, star.reason) for star in result.stars] == [
        ("temporary_error", "fetch_timeout"),
        ("temporary_error", "fetch_timeout"),
    ]


@pytest.mark.parametrize("status", [404, 410])
def test_confirmed_missing(status):
    result = _check(_star(), PublicHTTPSResponse(status))
    assert (result.status, result.reason, result.checked_at) == ("missing", "consent_missing", None)


@pytest.mark.parametrize("status", [204, 206, 302, 401, 403, 429, 500, 503])
def test_other_http_status_is_not_confirmed_missing(status):
    star = _star()
    result = _check(star, PublicHTTPSResponse(status, _document(star)))
    assert result.status == "temporary_error"
    assert result.expires_at is None


@pytest.mark.parametrize("error", [TimeoutError(), OSError(), ListingError("private_address")])
def test_transport_failure_is_not_confirmed_missing(error):
    def failed(*args, **kwargs):
        raise error

    release = _preview(_star())
    result = check_release_consent(release, transport=failed)
    assert result.stars[0].status == "temporary_error"
    assert not result.is_verified(release, now=NOW)


@pytest.mark.parametrize(
    "change",
    [
        {"repo_id": 124},
        {"name": "chirp/mismatch"},
        {"endpoint": "https://publisher.example:443/mcp"},
        {"endpoint": "https://publisher.example/mcp?channel=stable"},
    ],
)
def test_consent_must_match_release_fields_exactly(change):
    star = _star()
    result = _check(star, PublicHTTPSResponse(200, _document(star, **change)))
    assert (result.status, result.reason, result.checked_at) == (
        "invalid",
        "consent_mismatch",
        None,
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\xff",
        b"\xef\xbb\xbf{}",
        b"[]",
        b'{"repo_id": NaN}',
        b'{"repo_id": 123, "repo_id": 123, "name": "chirp/quickstart", "endpoint": "https://x"}',
        b'{"repo_id": 123, "rep\\u006f_id": 123, "name": "chirp/quickstart", "endpoint": "https://x"}',
        b'{"repo_id": 123}',
        b'{"repo_id": true, "name": "chirp/quickstart", "endpoint": "https://x"}',
        b'{"repo_id": 123.0, "name": "chirp/quickstart", "endpoint": "https://x"}',
        b'{"repo_id": 123, "name": "chirp/quickstart", "endpoint": "https://x", "extra": 1}',
        b" " * (MAX_BYTES + 1),
    ],
)
def test_malformed_consent(payload):
    check = _check(_star(), PublicHTTPSResponse(200, payload))
    assert check.status == "invalid"
    assert check.checked_at is None


def test_empty_preview_needs_no_publisher_requests():
    release = _preview()
    result = check_release_consent(release, transport=_unexpected_request)
    assert result.stars == ()
    assert result.is_verified(release, now=NOW)


def _unexpected_request(*args, **kwargs):
    pytest.fail("unexpected publisher request")


@pytest.mark.parametrize(
    "changes",
    [
        {"consent_url": "https://other.example/.well-known/orrery-project/chirp/quickstart.json"},
        {"consent_url": "https://publisher.example:443/some-other-path"},
        {"path": ".orrery/stars/other.json"},
    ],
)
def test_rejects_malformed_preview_before_any_publisher_request(changes):
    first = _star("upgrade")
    second = replace(_star(), **changes)
    with pytest.raises(SourceError, match="invalid_release_preview"):
        check_release_consent(_preview(first, second), transport=_unexpected_request)
