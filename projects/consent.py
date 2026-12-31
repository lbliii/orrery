"""Read-only publisher consent checks for pinned project releases (ADR 0014)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from time import monotonic
from typing import Literal, Protocol

from listings.fetch import (
    FETCH_TIMEOUT_S,
    MAX_BYTES,
    PublicHTTPSResponse,
    fetch_public_https,
    public_https_origin,
)
from listings.schema import ListingError
from namespaces.validation import is_reserved_slug, is_valid_slug

from .github import SourceError
from .source import MAX_STARS, ReleasePreview, StarPreview, _json_object

CONSENT_VALIDITY = timedelta(days=7)
_RELEASE_TIMEOUT_S = 30.0
ConsentStatus = Literal["verified", "missing", "invalid", "temporary_error"]


class ConsentTransport(Protocol):
    def __call__(self, url: str, *, timeout: float) -> PublicHTTPSResponse: ...


@dataclass(frozen=True, slots=True)
class StarConsent:
    name: str
    url: str
    status: ConsentStatus
    reason: str | None = None
    checked_at: datetime | None = None

    @property
    def expires_at(self) -> datetime | None:
        return self.checked_at + CONSENT_VALIDITY if self.checked_at is not None else None

    def is_current(self, *, now: datetime) -> bool:
        expires = self.expires_at
        return (
            self.status == "verified"
            and self.checked_at is not None
            and expires is not None
            and self.checked_at <= now < expires
        )


@dataclass(frozen=True, slots=True)
class ReleaseConsent:
    preview: ReleasePreview
    stars: tuple[StarConsent, ...]

    def is_verified(self, preview: ReleasePreview, *, now: datetime) -> bool:
        """Require fresh consent for every Star in the exact preview under review."""
        return (
            self.preview == preview
            and len(self.stars) == len(preview.stars)
            and all(
                check.name == star.name
                and check.url == star.consent_url
                and check.is_current(now=now)
                for star, check in zip(preview.stars, self.stars, strict=True)
            )
        )


def check_release_consent(
    preview: ReleasePreview,
    *,
    transport: ConsentTransport = fetch_public_https,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> ReleaseConsent:
    """Fetch only the derived consent documents for a server-verified release preview."""
    repo_id = preview.identity.repo_id
    if (
        type(repo_id) is not int
        or repo_id <= 0
        or not is_valid_slug(preview.prefix)
        or is_reserved_slug(preview.prefix)
        or preview.prefix == "docs"
        or len(preview.stars) > MAX_STARS
    ):
        raise SourceError("invalid_release_preview")

    # Validate the whole request set before making any outbound request.
    # Skill Stars need no consent file: the repository challenge already proves ownership.
    targets = tuple(
        None if star.is_skill else _consent_url(preview.prefix, star) for star in preview.stars
    )
    if len(set(star.name for star in preview.stars)) != len(targets):
        raise SourceError("invalid_release_preview")

    deadline = monotonic() + _RELEASE_TIMEOUT_S
    checked_at = clock()
    return ReleaseConsent(
        preview,
        tuple(
            StarConsent(star.name, "", "verified", "repository_ownership", checked_at)
            if url is None
            else _check_star(repo_id, star, url, transport, clock, deadline)
            for star, url in zip(preview.stars, targets, strict=True)
        ),
    )


def _consent_url(prefix: str, star: StarPreview) -> str:
    slug = star.listing.slug
    if (
        not is_valid_slug(slug)
        or star.name != f"{prefix}/{slug}"
        or star.path != f".orrery/stars/{slug}.json"
    ):
        raise SourceError("invalid_release_preview")
    try:
        origin = public_https_origin(star.endpoint)
    except ValueError as exc:
        raise SourceError("invalid_release_preview") from exc
    url = f"{origin}/.well-known/orrery-project/{star.name}.json"
    if url != star.consent_url:
        raise SourceError("invalid_release_preview")
    return url


def _check_star(
    repo_id: int,
    star: StarPreview,
    url: str,
    transport: ConsentTransport,
    clock: Callable[[], datetime],
    deadline: float,
) -> StarConsent:
    started = monotonic()
    request_deadline = min(deadline, started + FETCH_TIMEOUT_S)
    if request_deadline <= started:
        return StarConsent(star.name, url, "temporary_error", "fetch_timeout")
    # Derive the duration directly so rounding the absolute deadline cannot raise the cap.
    timeout = min(FETCH_TIMEOUT_S, deadline - started)
    try:
        response = transport(url, timeout=timeout)
    except ListingError as exc:
        status = "invalid" if exc.code == "too_large" else "temporary_error"
        return StarConsent(star.name, url, status, exc.code)
    except TimeoutError:
        return StarConsent(star.name, url, "temporary_error", "fetch_timeout")
    except OSError:
        return StarConsent(star.name, url, "temporary_error", "fetch_failed")
    if monotonic() >= request_deadline:
        return StarConsent(star.name, url, "temporary_error", "fetch_timeout")

    if response.status in (404, 410):
        return StarConsent(star.name, url, "missing", "consent_missing")
    if response.status != 200:
        return StarConsent(star.name, url, "temporary_error", "unexpected_status")
    if len(response.body) > MAX_BYTES:
        return StarConsent(star.name, url, "invalid", "too_large")

    try:
        document = _json_object(response.body, "invalid_consent")
    except SourceError as exc:
        return StarConsent(star.name, url, "invalid", exc.code)
    if (
        set(document) != {"repo_id", "name", "endpoint"}
        or type(document["repo_id"]) is not int
        or not isinstance(document["name"], str)
        or not isinstance(document["endpoint"], str)
    ):
        return StarConsent(star.name, url, "invalid", "invalid_consent")
    if (document["repo_id"], document["name"], document["endpoint"]) != (
        repo_id,
        star.name,
        star.endpoint,
    ):
        return StarConsent(star.name, url, "invalid", "consent_mismatch")
    return StarConsent(star.name, url, "verified", checked_at=clock())
