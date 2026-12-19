"""Opt-in shared configuration for the namespace prefix writers."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from threading import Lock
from typing import TYPE_CHECKING

from catalog.store import CATALOG, Catalog
from namespaces.store import get_namespace

from .claims import PrefixClaims
from .store import PostgresClaimStore

if TYPE_CHECKING:
    from .store import ClaimStore

_claims: PrefixClaims | None = None
_writer_lock = Lock()


def configure_prefix_reservations(
    store: ClaimStore | None,
    *,
    catalog: Catalog = CATALOG,
    clock: Callable[[], datetime] | None = None,
) -> PrefixClaims | None:
    """Install claim coordination and return the claims for the application service."""

    def has_canonical_prefix(prefix: str) -> bool:
        return any(
            (record.namespace or "").lower() == prefix
            and record.index_tier != "newcomer"
            and record.visibility == "public"
            for record in catalog.all()
        )

    def has_private_prefix(prefix: str) -> bool:
        return get_namespace(prefix) is not None or any(
            (record.namespace or "").lower() == prefix and record.visibility == "private"
            for record in catalog.all()
        )

    global _claims
    with _writer_lock:
        if store is None:
            _claims = None
        else:
            options = {} if clock is None else {"clock": clock}
            _claims = PrefixClaims(
                store,
                has_canonical_prefix=has_canonical_prefix,
                has_private_prefix=has_private_prefix,
                **options,
            )
        return _claims


@contextmanager
def prefix_reservation_writer() -> Iterator[PrefixClaims | None]:
    """Serialize local writers through their post-commit catalog update."""
    with _writer_lock:
        yield _claims


def configure_project_writers(
    env: Mapping[str, str], *, reset_unconfigured: bool = False
) -> PrefixClaims | None:
    """Connect a web or job process to the shared prefix claim coordinator."""
    database = env.get("ORRERY_PROJECT_SIGNIN_POSTGRES", "").strip()
    if not database:
        if env.get("ORRERY_PROJECT_APPLICATIONS") == "1":
            raise ValueError("Project application writers require ORRERY_PROJECT_SIGNIN_POSTGRES")
        return configure_prefix_reservations(None) if reset_unconfigured else None
    return configure_prefix_reservations(PostgresClaimStore(database))
