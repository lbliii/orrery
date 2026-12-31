"""Promote ``new/{slug}`` to a claimed name on sealed useful evidence."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from typing import TYPE_CHECKING

from catalog.models import ResolveRecord
from catalog.store import CATALOG, replace_catalog
from projects.claims import ClaimError, project_prefix
from projects.reservations import prefix_reservation_writer
from trust.satisfaction import SatisfactionRecord, get_satisfaction_store

from .schema import ListingError, slug_for_desired_name

if TYPE_CHECKING:
    from .store import ListingStore

DEFAULT_MIN_USEFUL = 100
DEFAULT_MIN_CALLERS = 10
DEFAULT_MAX_BROKEN_RATIO = 0.25


def promotion_ready(
    ratings: Iterable[SatisfactionRecord],
    *,
    star_name: str,
    content_digest: str,
    min_useful: int = DEFAULT_MIN_USEFUL,
    min_callers: int = DEFAULT_MIN_CALLERS,
    max_broken_ratio: float = DEFAULT_MAX_BROKEN_RATIO,
) -> bool:
    """True when distinct sealed useful ratings meet the ADR 0012 bar."""
    useful_callers: set[str] = set()
    useful = 0
    sealed = 0
    brokenish = 0
    digest = content_digest.lower()
    for row in ratings:
        if row.star_name != star_name:
            continue
        if row.content_digest.lower() != digest:
            continue
        if not row.envelope_id:
            continue
        sealed += 1
        if row.verdict == "useful":
            useful += 1
            if row.caller_namespace:
                useful_callers.add(row.caller_namespace)
        elif row.verdict in {"broken", "wrong-price"}:
            brokenish += 1
    if useful < min_useful or len(useful_callers) < min_callers:
        return False
    return not (sealed and (brokenish / sealed) > max_broken_ratio)


def should_quiet(
    ratings: Iterable[SatisfactionRecord],
    *,
    star_name: str,
    content_digest: str,
    max_broken_ratio: float = DEFAULT_MAX_BROKEN_RATIO,
) -> bool:
    """True when sealed broken+wrong-price share on the live digest exceeds the ceiling."""
    sealed = 0
    brokenish = 0
    digest = content_digest.lower()
    for row in ratings:
        if row.star_name != star_name:
            continue
        if row.content_digest.lower() != digest:
            continue
        if not row.envelope_id:
            continue
        sealed += 1
        if row.verdict in {"broken", "wrong-price"}:
            brokenish += 1
    return bool(sealed) and (brokenish / sealed) > max_broken_ratio


def apply_quiet(
    listing_url: str,
    *,
    max_broken_ratio: float = DEFAULT_MAX_BROKEN_RATIO,
    store: ListingStore | None = None,
) -> bool:
    """Set ``quiet=true`` when the live digest trips the demotion rule."""
    from .store import listing_store_from_env, set_quiet

    target = store if store is not None else listing_store_from_env()
    row = target.get(listing_url)
    if row is None:
        return False
    sat = get_satisfaction_store()
    names = [row.live_name]
    if row.claimed_name and row.claimed_name not in names:
        names.append(row.claimed_name)
    for name in names:
        if should_quiet(
            sat.records_for(name),
            star_name=name,
            content_digest=row.content_digest,
            max_broken_ratio=max_broken_ratio,
        ):
            set_quiet(listing_url, True, store=target)
            return True
    return False


def apply_promotion(
    live_name: str,
    *,
    min_useful: int = DEFAULT_MIN_USEFUL,
    min_callers: int = DEFAULT_MIN_CALLERS,
    max_broken_ratio: float = DEFAULT_MAX_BROKEN_RATIO,
) -> ResolveRecord | None:
    """If ready, add the claimed-name row (``index_tier=registered``)."""
    current = CATALOG.get(live_name)
    if current is None or current.index_tier != "newcomer" or not current.claimed_name:
        return None
    store = get_satisfaction_store()
    ratings = store.records_for(live_name)
    if not promotion_ready(
        ratings,
        star_name=live_name,
        content_digest=current.content_digest,
        min_useful=min_useful,
        min_callers=min_callers,
        max_broken_ratio=max_broken_ratio,
    ):
        return None
    promoted = replace(
        current,
        name=current.claimed_name,
        oracle_ok=False,
        index_tier="registered",
        promoted_to=None,
    )
    alias = replace(current, oracle_ok=False, promoted_to=current.claimed_name)
    with prefix_reservation_writer() as claims:
        if claims is not None:
            if CATALOG.get(live_name) is not current or current.promoted_to:
                return None
            try:
                slug = slug_for_desired_name(current.claimed_name)
                prefix = project_prefix(current.claimed_name.split("/", 1)[0])
                if current.claimed_name != f"{prefix}/{slug}":
                    return None
                with claims.standalone_promotion(prefix):
                    if CATALOG.resolve(promoted.name) is not None:
                        raise ClaimError("prefix_unavailable")
            except ClaimError, ListingError:
                return None

        kept = tuple(r for r in CATALOG.all() if r.name not in {alias.name, promoted.name})
        replace_catalog((*kept, alias, promoted))
        from .store import upsert_listing

        upsert_listing(alias, merge_catalog=False)
        upsert_listing(promoted, merge_catalog=False)
        return promoted
