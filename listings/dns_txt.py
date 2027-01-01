"""DNS TXT lookup for listing proof of control, via the system dig binary."""

from __future__ import annotations

import shutil
import subprocess

from .schema import DNS_UNAVAILABLE, ListingError

DNS_TIMEOUT_S = 5


def dns_txt_lookup(host: str) -> tuple[str, ...]:
    """Return the TXT records at ``host``; empty when the name has none.

    Raises ``ListingError("dns_unavailable")`` when dig is not installed or cannot
    complete, so a broken server is not mistaken for a missing publisher record.
    """
    dig = shutil.which("dig")
    if not dig:
        raise ListingError(DNS_UNAVAILABLE, "dig is not installed")
    try:
        proc = subprocess.run(
            [dig, "+short", "TXT", host],
            capture_output=True,
            text=True,
            timeout=DNS_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ListingError(DNS_UNAVAILABLE, "dig could not complete") from exc
    if proc.returncode != 0:
        raise ListingError(DNS_UNAVAILABLE, f"dig exited with status {proc.returncode}")
    records: list[str] = []
    for line in proc.stdout.splitlines():
        cleaned = line.strip().strip('"').replace('" "', "")
        if cleaned:
            records.append(cleaned)
    return tuple(records)
