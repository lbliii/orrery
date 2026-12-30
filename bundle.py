"""Reconstruct the exact reviewed bundle from immutable public GitHub files."""

import hashlib
import json
import re
import sys
import time
from functools import lru_cache
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).parent
LOCK = ROOT / "guides.lock.json"
BUNDLE = ROOT / "guides.json"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def freeze():
    raw = BUNDLE.read_bytes()
    items = json.loads(raw)
    for item in items.values():
        payload = item["payload"]
        if digest(payload.pop("markdown").encode()) != payload["sha256"]:
            raise ValueError("Guide hash mismatch")
        license_text = payload.pop("license_text")
        item["license_sha256"] = digest(license_text.encode()) if license_text else None
    LOCK.write_text(
        json.dumps({"sha256": digest(raw), "guides": items}, ensure_ascii=False, indent=2) + "\n"
    )


@lru_cache(maxsize=100)
def fetch(source, expected):
    if (
        not re.fullmatch(
            r"https://github\.com/lbliii/[a-z0-9-]+/blob/[a-f0-9]{40}/[a-zA-Z0-9._/-]+", source
        )
        or ".." in source
    ):
        raise ValueError("Invalid public source")
    url = source.replace("github.com/", "raw.githubusercontent.com/").replace("/blob/", "/")
    for attempt in range(3):
        try:
            with urlopen(url, timeout=12) as response:
                raw = response.read(65537)
            break
        except OSError:
            if attempt == 2:
                raise
            time.sleep(1 + attempt)
    if len(raw) > 65536 or digest(raw) != expected:
        raise ValueError(f"Unexpected file contents at {source}")
    return raw.decode()


def build():
    lock = json.loads(LOCK.read_text())
    for item in lock["guides"].values():
        payload = item["payload"]
        payload["markdown"] = fetch(payload["source"], payload["sha256"])
        license_digest = item.pop("license_sha256")
        payload["license_text"] = (
            fetch(payload["license_source"], license_digest) if license_digest else None
        )
    raw = (json.dumps(lock["guides"], ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode()
    if digest(raw) != lock["sha256"]:
        raise ValueError("Bundle differs from reviewed snapshot")
    BUNDLE.write_bytes(raw)


if __name__ == "__main__":
    if sys.argv[1:] == ["--freeze"]:
        freeze()
    else:
        build()
