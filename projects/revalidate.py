"""Recheck active repository ownership and publisher consent from a scheduled job."""

from __future__ import annotations

import os
import sys

from .publication import ProjectPublication
from .reservations import configure_project_writers


def main() -> int:
    """Run one pass against the same project database as the web process."""
    if not os.environ.get("ORRERY_PROJECT_SIGNIN_POSTGRES", "").strip():
        print("Set ORRERY_PROJECT_SIGNIN_POSTGRES to the project database.", file=sys.stderr)
        return 2
    claims = configure_project_writers(os.environ)
    assert claims is not None
    count = ProjectPublication(claims).revalidate_due()
    print(f"Projects checked: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
