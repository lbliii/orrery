"""Shared prefix occupancy for project, private, and canonical writers."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from namespaces.validation import is_reserved_slug, is_valid_slug, normalize_slug

# First-party route prefixes outside the shared namespace reserved set.
_PROJECT_ROUTE_PREFIXES = frozenset(
    {
        "artifacts",
        "connect",
        "console",
        "contact",
        "coverage",
        "docs",
        "feed",
        "for-harnesses",
        "how-it-works",
        "namespaces",
        "pricing",
        "privacy",
        "product",
        "projects",
        "receipts",
        "security",
        "skills",
        "star",
        "static",
        "terms",
        "trust",
    }
)


if TYPE_CHECKING:
    from .store import ClaimStore, ClaimTransaction


class ClaimError(Exception):
    """Stable error code for the trusted adapter to translate."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def project_prefix(raw: str) -> str:
    prefix = normalize_slug(raw)
    if not is_valid_slug(prefix):
        raise ClaimError("invalid_prefix")
    if is_reserved_slug(prefix) or prefix in _PROJECT_ROUTE_PREFIXES:
        raise ClaimError("prefix_unavailable")
    return prefix


def _utc_now() -> datetime:
    return datetime.now(UTC)


class PrefixClaims:
    """Serialize writers and consult the existing catalog and private registry.

    Supply lookups for already provisioned private prefixes and canonical
    records. For a catalog lookup, use exact qualified registered record
    names, excluding newcomer desired names. All new writers must use this
    same store. Keep callbacks local and bounded while the transaction is open.
    """

    def __init__(
        self,
        store: ClaimStore,
        *,
        has_canonical_prefix: Callable[[str], bool],
        has_private_prefix: Callable[[str], bool],
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.store = store
        self.has_canonical_prefix = has_canonical_prefix
        self.has_private_prefix = has_private_prefix
        self.clock = clock

    def ensure_project_available(
        self, tx: ClaimTransaction, *, prefix: str, repo_id: int, now: datetime
    ) -> None:
        if (
            tx.has_project_prefix(prefix, now)
            or tx.has_project_repo(repo_id, now)
            or tx.external_kind(prefix) is not None
            or self.has_canonical_prefix(prefix)
            or self.has_private_prefix(prefix)
        ):
            raise ClaimError("prefix_unavailable")

    def private_provision(self, prefix: str) -> AbstractContextManager[ClaimTransaction]:
        """Hold the prefix transaction across a private provisioning write."""
        return self._external(prefix, "private")

    def standalone_promotion(self, prefix: str) -> AbstractContextManager[ClaimTransaction]:
        """Hold the prefix transaction across a standalone canonical write."""
        return self._external(prefix, "canonical")

    def first_party_registration(self, prefix: str) -> AbstractContextManager[ClaimTransaction]:
        """Hold the prefix transaction across a first-party canonical write."""
        return self._external(prefix, "canonical")

    @contextmanager
    def _external(
        self, raw_prefix: str, kind: Literal["private", "canonical"]
    ) -> Iterator[ClaimTransaction]:
        # Existing first-party writers may legitimately use a service prefix.
        prefix = normalize_slug(raw_prefix)
        if not is_valid_slug(prefix):
            raise ClaimError("invalid_prefix")
        with self.store.transaction() as tx:
            now = self.clock()
            occupied = tx.external_kind(prefix)
            if (
                tx.has_project_prefix(prefix, now)
                or occupied == "private"
                or self.has_private_prefix(prefix)
                or (
                    kind == "private"
                    and (occupied == "canonical" or self.has_canonical_prefix(prefix))
                )
            ):
                raise ClaimError("prefix_unavailable")
            tx.occupy_external(prefix, kind)
            yield tx
