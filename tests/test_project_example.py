"""Exercise the copyable project files through the offline review readers."""

from __future__ import annotations

import base64
import json
import re
import tomllib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from listings.fetch import PublicHTTPSResponse
from projects.consent import check_release_consent
from projects.source import ProjectSource

pytestmark = pytest.mark.issue(590)
ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/project-application"
REPOSITORY = EXAMPLE / "repository"
COMMIT = "a" * 40
API = "https://api.github.com/repos/example/sky"
NOW = datetime(2026, 1, 1, tzinfo=UTC)


def preview_example():
    documents = {
        path.relative_to(REPOSITORY).as_posix(): path.read_bytes()
        for path in REPOSITORY.rglob("*.json")
    }
    trees = {"": "1" * 40, ".orrery": "2" * 40, ".orrery/stars": "3" * 40}
    blobs = {path: f"{index:040x}" for index, path in enumerate(documents, 4)}
    responses = {
        "": {
            "id": 123,
            "owner": {"id": 456, "login": "example"},
            "full_name": "example/sky",
            "private": False,
            "visibility": "public",
            "default_branch": "main",
        },
        "/git/ref/heads/main": {
            "ref": "refs/heads/main",
            "object": {"type": "commit", "sha": COMMIT},
        },
        f"/git/commits/{COMMIT}": {"sha": COMMIT, "tree": {"sha": trees[""]}},
    }
    for directory, sha in trees.items():
        entries = []
        for path, child_sha in (trees | blobs).items():
            if not path:
                continue
            parent = Path(path).parent.as_posix()
            if parent == (directory or "."):
                entry = {"path": Path(path).name, "sha": child_sha}
                if path in blobs:
                    entry.update(type="blob", mode="100644", size=len(documents[path]))
                else:
                    entry.update(type="tree", mode="040000")
                entries.append(entry)
        responses[f"/git/trees/{sha}"] = {"sha": sha, "tree": entries, "truncated": False}
    for path, sha in blobs.items():
        raw = documents[path]
        responses[f"/git/blobs/{sha}"] = {
            "sha": sha,
            "encoding": "base64",
            "content": base64.b64encode(raw).decode(),
            "size": len(raw),
        }

    def transport(url, *, max_bytes, timeout):
        assert url.startswith(API)
        assert timeout > 0
        raw = json.dumps(responses[url.removeprefix(API)]).encode()
        assert len(raw) <= max_bytes
        return raw

    return ProjectSource(transport).preview_release(
        "https://github.com/example/sky",
        repo_id=123,
        owner_id=456,
        prefix="sky",
        commit=COMMIT,
    )


@pytest.mark.parametrize("mismatch", [None, "repo_id", "name", "endpoint"])
def test_checked_in_source_and_publisher_consent(mismatch):
    preview = preview_example()
    assert len(preview.stars) == 1
    star = preview.stars[0]
    assert star.path == ".orrery/stars/quickstart.json"
    assert star.name == "sky/quickstart"
    assert star.endpoint == "https://publisher.example/mcp"
    consent_path = ".well-known/orrery-project/sky/quickstart.json"
    assert star.consent_url == f"https://publisher.example/{consent_path}"
    payload = json.loads((EXAMPLE / "publisher" / consent_path).read_bytes())
    if mismatch:
        payload[mismatch] = 999 if mismatch == "repo_id" else "different"
    calls = []

    def transport(url, *, timeout):
        assert url == star.consent_url
        assert timeout > 0
        calls.append(url)
        return PublicHTTPSResponse(200, json.dumps(payload).encode())

    result = check_release_consent(preview, transport=transport, clock=lambda: NOW)
    assert calls == [star.consent_url]
    assert result.is_verified(preview, now=NOW) is (mismatch is None)
    if mismatch:
        assert result.stars[0].reason == "consent_mismatch"


def test_document_links_and_example_file_references():
    guide = ROOT / "docs/project-applications.md"
    for document in (guide, ROOT / "README.md"):
        links = re.findall(r"\]\(([^)]+)\)", document.read_text())
        for link in links:
            if "://" not in link and not link.startswith("#"):
                assert (document.parent / link.split("#")[0]).exists(), link
    text = guide.read_text()
    for path in EXAMPLE.rglob("*.json"):
        assert path.relative_to(ROOT).as_posix() in text
    assert not (REPOSITORY / ".orrery/namespace-proof.txt").exists()


def test_readme_prompt_and_catalog_examples():
    text = (ROOT / "README.md").read_text()
    prompt = re.search(r"```text\n(.*?)\n```", text, re.DOTALL).group(1)
    world_time = tomllib.loads((ROOT / "stars/world_time/star.toml").read_text())["star"]
    assert world_time["name"] in prompt
    assert "https://orrery.lol/mcp" in prompt
    assert "verified the receipt" in prompt
    assert text.index(prompt) < text.index("## Browse and call")
    for package in ("world_time", "source_watch", "row_validate", "html_to_pdf"):
        star = tomllib.loads((ROOT / f"stars/{package}/star.toml").read_text())["star"]
        assert f"./stars/{package}/" in text
        if package in ("world_time", "source_watch"):
            assert f'https://orrery.lol{star["direct_mcp_path"]}' in text
    assert "./docs/assets/orrery-hero.png" in text
