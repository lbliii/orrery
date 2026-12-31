"""Authenticated caller allowlist enforcement for private namespace paths (ADR 0013)."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from auth.access import Resource, authorize
from auth.tokens import Actor, authenticate_request

from .models import DEFAULT_RETENTION_DAYS
from .store import get_namespace

if TYPE_CHECKING:
    from catalog.models import ResolveRecord

#: Nodes that scope the public sky — no caller gate.
_PUBLIC_NODES = frozenset({"", "public", "docs"})


def caller_from_request(request: Any) -> Actor | None:
    """Extract a verified Actor from Authorization: Bearer <token>.

    Spoofable X-Orrery-Caller headers are intentionally ignored (ADR 0013).
    """
    return authenticate_request(request)


def is_private_namespace_node(node: str | None) -> bool:
    """True when gaze/resolve scopes to a tenant namespace."""
    normalized = (node or "public").strip().lower()
    return normalized not in _PUBLIC_NODES


def retention_days_for(namespace_id: str) -> int:
    """Envelope retention hook — reads from the active namespace store."""
    record = get_namespace(namespace_id.strip().lower())
    if record is None:
        return DEFAULT_RETENTION_DAYS
    return record.retention_days


def authorize_private_namespace(
    namespace_id: str,
    caller: Actor | str | None,
) -> dict[str, object] | None:
    """Return a forbidden payload when the authenticated caller is not allowed.

    Deny-by-default whenever caller_allowlist is non-empty; empty allowlist
    keeps backward-compatible open access for provisioned namespaces.
    """
    key = namespace_id.strip().lower()
    record = get_namespace(key)
    if record is None or not record.caller_allowlist:
        return None
    actor: Actor | None
    if isinstance(caller, Actor):
        actor = caller
    elif isinstance(caller, str) and caller.strip():
        actor = Actor(caller_id=caller.strip(), subject=caller.strip())
    else:
        actor = None
    decision = authorize(
        actor,
        "read",
        Resource(namespace=key, allowed_callers=record.caller_allowlist),
    )
    if decision.ok:
        return None
    return {
        "error": decision.reason or "caller_not_allowed",
        "namespace": key,
        "status": "forbidden",
    }


def authorize_private_record(
    record: ResolveRecord,
    caller: Actor | str | None,
) -> dict[str, object] | None:
    """Gate resolve on private catalog rows when a namespace allowlist is set."""
    if record.visibility != "private":
        return None
    namespace_id = record.namespace
    if namespace_id is None:
        return None
    return authorize_private_namespace(namespace_id, caller)
