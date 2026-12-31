"""Human copy for wallet checkout page errors (#433, design #428, #477).

Maps known form/query ``error`` codes to one sentence plus a next action.
JSON ``error`` keys stay snake_case; this module never substitutes them.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_MACHINE_CODE = re.compile(r"^[a-z][a-z0-9_]*$")

KNOWN: dict[str, dict[str, str]] = {
    "owner_id_required": {
        "message": "Enter a wallet owner ID.",
        "next": "Use the ID your agent uses to open holds.",
    },
    "invalid_pack": {
        "message": "That amount is unavailable.",
        "next": "Choose one of the packs shown and continue to Stripe.",
    },
    "wallet_disabled": {
        "message": "Top-ups are unavailable on this host.",
        "next": "Try again once the wallet is available.",
    },
}

GENERIC_MESSAGE = "Checkout could not start."
GENERIC_NEXT = "Check the wallet owner ID and amount, then try again."


@dataclass(frozen=True)
class PageErrorCopy:
    message: str
    next: str
    code: str

    @property
    def human_line(self) -> str:
        return f"{self.message} {self.next}".strip()


def describe(error: object) -> PageErrorCopy:
    """Return page copy for an API ``error`` value. Never echoes ``str(exc)``."""
    code = error if isinstance(error, str) else ""
    known = KNOWN.get(code)
    if known is not None:
        return PageErrorCopy(known["message"], known["next"], code)
    show = code if _MACHINE_CODE.fullmatch(code) else ""
    return PageErrorCopy(GENERIC_MESSAGE, GENERIC_NEXT, show)
