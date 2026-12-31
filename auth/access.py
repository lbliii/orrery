"""Single authorization gate (ADR 0013 / MCPortal access pattern).

Every protected route or tool asks authorize(actor, action, resource).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from .tokens import Actor

Action = Literal["read", "write", "admin"]


@dataclass(frozen=True, slots=True)
class Resource:
    namespace: str | None = None
    owner_id: str | None = None
    allowed_callers: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class Decision:
    ok: bool
    reason: str | None = None


_EMPTY_RESOURCE = Resource()


def authorize(
    actor: Actor | None,
    action: Action,
    resource: Resource = _EMPTY_RESOURCE,
) -> Decision:
    """Evaluate one access decision; deny by default for protected resources."""
    if actor is not None and actor.status != "active":
        return Decision(ok=False, reason="account_suspended")
    if action == "admin":
        if actor is None or actor.role != "admin":
            return Decision(ok=False, reason="admin_required")
        return Decision(ok=True)
    if resource.allowed_callers and (
        actor is None or actor.caller_id not in resource.allowed_callers
    ):
        return Decision(ok=False, reason="caller_not_allowed")
    if resource.owner_id is not None and (
        actor is None or (actor.caller_id != resource.owner_id and actor.role != "admin")
    ):
        return Decision(ok=False, reason="forbidden_owner")
    return Decision(ok=True)
