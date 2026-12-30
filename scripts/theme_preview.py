"""Render public Orrery pages on the disposable, non-publishing test host."""

import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    sys.path.insert(0, str(ROOT))
    from tests.browser.test_public_artifact_delivery import _local_host

    with _local_host() as url:
        command = [os.environ.get("PLUME", "plume"), "theme", *sys.argv[1:], "--url", url]
        try:
            return subprocess.run(command, cwd=ROOT, check=False).returncode
        except FileNotFoundError:
            sys.exit("Set PLUME to the Plume executable with its visual extra.")


if __name__ == "__main__":
    sys.exit(main())
