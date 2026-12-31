"""Skill Stars: orrery-listing/0.2 skill listings, ingestion and serving."""

from __future__ import annotations

import hashlib
import json
import sys

import pytest
from chirp.testing import TestClient

import projects.skill_serving as serving
from listings.schema import ListingError, parse_listing
from listings.skills import ingest_skill_bundle
from projects.source import ProjectSource, SourceError
from tests.test_project_source import (
    MANIFEST,
    ORRERY,
    REPO,
    STARS,
    TARGET,
    blob,
    digest,
    entry,
    git_commit,
    head,
    json_bytes,
    manifest,
    metadata,
    repo,
    root,
    tree,
)

SKILL_MD = b"---\nname: review\ndescription: Review a change.\n---\n\n# Review\n\nRead the diff.\n"
HELPER = b"print('helper text, never executed')\n"
SKILLS = "9" * 40
SKILL_DIR = "a" * 40
MD_SHA = "c" * 40
PY_SHA = "d" * 40
LISTING_SHA = "e" * 40
STAR = ".orrery/stars/review.json"


def skill_listing(**changes):
    data = {
        "spec": "orrery-listing/0.2",
        "kind": "skill",
        "name": "chirp/review",
        "summary": "Review a change.",
        "use_when": ["Reviewing a change"],
        "skill": {
            "path": ".orrery/skills/review/SKILL.md",
            "files": [".orrery/skills/review/helper.py"],
        },
    }
    data.update(changes)
    return json_bytes(data)


def skill_repo(skill_md=SKILL_MD, helper=HELPER, helper_mode="100644", listing=None):
    listing = listing or skill_listing()
    raw = manifest(STAR)
    return (
        repo(),
        head(),
        git_commit(),
        root(),
        tree(
            ORRERY,
            metadata("project.json", MANIFEST, raw),
            entry("stars", STARS),
            entry("skills", SKILLS),
        ),
        blob(MANIFEST, raw),
        tree(STARS, metadata("review.json", LISTING_SHA, listing)),
        blob(LISTING_SHA, listing),
        tree(SKILLS, entry("review", SKILL_DIR)),
        tree(
            SKILL_DIR,
            metadata("SKILL.md", MD_SHA, skill_md),
            entry("helper.py", PY_SHA, helper_mode, size=len(helper), kind="blob"),
        ),
        blob(MD_SHA, skill_md),
        *(() if helper_mode == "120000" else (blob(PY_SHA, helper),)),
        repo(),
        head(),
    )


def preview(transport_steps):
    return ProjectSource(FakeSeq(*transport_steps)).preview_release(REPO, **TARGET)


class FakeSeq:
    def __init__(self, *expected):
        from collections import deque

        self.expected = deque(expected)

    def __call__(self, url, *, max_bytes, timeout):
        request = self.expected.popleft()
        assert url.endswith(request.path), (url, request.path)
        body = request.body
        return body if isinstance(body, bytes) else json_bytes(body)


def test_skill_listing_parses_without_endpoint_or_tools():
    doc = parse_listing(skill_listing())
    assert doc.kind == "skill"
    assert doc.skill is not None
    assert doc.skill.path == ".orrery/skills/review/SKILL.md"
    assert doc.endpoint == "" and doc.tools == ()


def test_listing_requires_kind_and_rejects_0_1():
    data = json.loads(skill_listing())
    del data["kind"]
    with pytest.raises(ListingError):
        parse_listing(json_bytes(data))
    with pytest.raises(ListingError):
        parse_listing(skill_listing(spec="orrery-listing/0.1"))


def test_skill_listing_rejects_endpoint_and_tools():
    with pytest.raises(ListingError):
        parse_listing(skill_listing(endpoint="https://publisher.example/mcp"))
    with pytest.raises(ListingError):
        parse_listing(skill_listing(tools=["check"]))


BAD_PATHS = [
    ".orrery/skills/review/../other/a.md",
    "/etc/passwd.md",
    ".orrery/skills/other/a.md",
    ".orrery/skills/review/a.exe",
    ".orrery/skills/review//a.md",
    ".orrery/skills/review/./a.md",
]


@pytest.mark.parametrize("path", BAD_PATHS)
def test_skill_paths_outside_the_skill_folder_are_rejected(path):
    with pytest.raises(ListingError):
        parse_listing(
            skill_listing(skill={"path": ".orrery/skills/review/SKILL.md", "files": [path]})
        )


def test_more_than_sixteen_files_is_rejected():
    files = [f".orrery/skills/review/f{i}.md" for i in range(16)]
    with pytest.raises(ListingError) as exc:
        parse_listing(
            skill_listing(skill={"path": ".orrery/skills/review/SKILL.md", "files": files})
        )
    assert exc.value.code == "skill_too_many_files"


def _reader(files):
    return lambda path: files[path]


def _declaration():
    doc = parse_listing(skill_listing())
    assert doc.skill is not None
    return doc.skill


def test_bundle_digests_each_file_and_the_bundle():
    bundle = ingest_skill_bundle(
        _declaration(),
        _reader(
            {".orrery/skills/review/SKILL.md": SKILL_MD, ".orrery/skills/review/helper.py": HELPER}
        ),
    )
    assert bundle.skill_md.digest == hashlib.sha256(SKILL_MD).hexdigest()
    assert bundle.file("helper.py").digest == hashlib.sha256(HELPER).hexdigest()
    assert len(bundle.bundle_digest) == 64


def test_oversized_skill_md_is_rejected():
    big = SKILL_MD + b"x" * (64 * 1024)
    with pytest.raises(ListingError) as exc:
        ingest_skill_bundle(
            _declaration(),
            _reader(
                {".orrery/skills/review/SKILL.md": big, ".orrery/skills/review/helper.py": HELPER}
            ),
        )
    assert exc.value.code == "skill_file_too_large"


def test_bundle_over_256_kib_is_rejected():
    files = [f".orrery/skills/review/f{i}.txt" for i in range(5)]
    doc = parse_listing(
        skill_listing(skill={"path": ".orrery/skills/review/SKILL.md", "files": files})
    )
    content = {".orrery/skills/review/SKILL.md": SKILL_MD, **{f: b"y" * (60 * 1024) for f in files}}
    with pytest.raises(ListingError) as exc:
        ingest_skill_bundle(doc.skill, _reader(content))
    assert exc.value.code == "skill_bundle_too_large"


def test_non_utf8_and_missing_frontmatter_are_rejected():
    with pytest.raises(ListingError) as exc:
        ingest_skill_bundle(
            _declaration(),
            _reader(
                {
                    ".orrery/skills/review/SKILL.md": SKILL_MD,
                    ".orrery/skills/review/helper.py": b"\xff\xfe",
                }
            ),
        )
    assert exc.value.code == "skill_not_text"
    with pytest.raises(ListingError) as exc:
        ingest_skill_bundle(
            _declaration(),
            _reader(
                {
                    ".orrery/skills/review/SKILL.md": b"# no frontmatter\n",
                    ".orrery/skills/review/helper.py": HELPER,
                }
            ),
        )
    assert exc.value.code == "skill_frontmatter"
    with pytest.raises(ListingError) as exc:
        ingest_skill_bundle(
            _declaration(),
            _reader(
                {
                    ".orrery/skills/review/SKILL.md": b"---\nname: review\n---\n",
                    ".orrery/skills/review/helper.py": HELPER,
                }
            ),
        )
    assert exc.value.code == "skill_frontmatter"


def test_preview_ingests_skill_files_at_the_pinned_commit():
    release = preview(skill_repo())
    star = release.stars[0]
    assert release.commit == TARGET["commit"]
    assert star.kind == "skill"
    assert star.consent_url == ""
    assert star.bundle is not None
    assert star.bundle.skill_md.text == SKILL_MD.decode()
    assert star.bundle.file("helper.py").text == HELPER.decode()
    assert star.content_digest != digest(skill_listing())


def test_preview_rejects_symlinked_skill_file():
    steps = list(skill_repo(helper_mode="120000"))
    with pytest.raises(SourceError):
        preview(steps)


def test_skill_star_consent_is_repository_ownership():
    from projects.consent import check_release_consent

    release = preview(skill_repo())

    def no_network(url, *, timeout):
        raise AssertionError(f"unexpected consent fetch {url}")

    consent = check_release_consent(release, transport=no_network)
    assert [c.status for c in consent.stars] == ["verified"]
    assert consent.is_verified(release, now=consent.stars[0].checked_at)


def _bundle():
    return ingest_skill_bundle(
        _declaration(),
        _reader(
            {".orrery/skills/review/SKILL.md": SKILL_MD, ".orrery/skills/review/helper.py": HELPER}
        ),
    )


META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientCapabilities": {},
}


def headers(method, name=None):
    h = {
        "content-type": "application/json",
        "mcp-protocol-version": "2026-07-28",
        "mcp-method": method,
    }
    if name is not None:
        h["mcp-name"] = name
    return h


async def rpc(client, method, params=None, name=None):
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": method,
        "params": {"_meta": META, **(params or {})},
    }
    response = await client.post("/mcp", json=body, headers=headers(method, name))
    return json.loads(response.text)


def tool_payload(result):
    r = result["result"]
    if isinstance(r.get("structuredContent"), dict):
        return r["structuredContent"]
    return json.loads(r["content"][0]["text"])


async def test_read_skill_resources_and_prompts_serve_published_skill(example_app, monkeypatch):
    bundle = _bundle()
    monkeypatch.setattr(serving, "published_skills", lambda: {"chirp/review": bundle})
    async with TestClient(example_app) as client:
        listed = await rpc(client, "tools/list")
        names = {t["name"] for t in listed["result"]["tools"]}
        assert {"read_skill", "call_star"} <= names and "call_skill" not in names

        top = tool_payload(
            await rpc(
                client,
                "tools/call",
                {"name": "read_skill", "arguments": {"name": "chirp/review"}},
                "read_skill",
            )
        )
        assert top["status"] == "ok"
        assert top["text"] == SKILL_MD.decode()
        assert top["bundle_digest"] == bundle.bundle_digest
        assert [f["path"] for f in top["files"]] == ["SKILL.md", "helper.py"]

        helper = tool_payload(
            await rpc(
                client,
                "tools/call",
                {"name": "read_skill", "arguments": {"name": "chirp/review", "path": "helper.py"}},
                "read_skill",
            )
        )
        assert helper["text"] == HELPER.decode()

        for bad in ("../SKILL.md", "/etc/passwd", "..", "a/../../b"):
            rejected = tool_payload(
                await rpc(
                    client,
                    "tools/call",
                    {"name": "read_skill", "arguments": {"name": "chirp/review", "path": bad}},
                    "read_skill",
                )
            )
            assert rejected["status"] == "error"
            assert rejected["error"] in {"invalid_path", "file_not_found"}

        resources = await rpc(client, "resources/list")
        uris = {r["uri"] for r in resources["result"]["resources"]}
        assert uris == {
            "orrery://skills/chirp/review/SKILL.md",
            "orrery://skills/chirp/review/helper.py",
        }
        read = await rpc(
            client,
            "resources/read",
            {"uri": "orrery://skills/chirp/review/helper.py"},
            "orrery://skills/chirp/review/helper.py",
        )
        assert read["result"]["contents"][0]["text"] == HELPER.decode()
        traversal = await rpc(
            client,
            "resources/read",
            {"uri": "orrery://skills/chirp/review/../review/SKILL.md"},
            "orrery://skills/chirp/review/../review/SKILL.md",
        )
        assert "error" in traversal

        prompts = await rpc(client, "prompts/list")
        assert [p["name"] for p in prompts["result"]["prompts"]] == ["chirp/review"]
        prompt = await rpc(client, "prompts/get", {"name": "chirp/review"}, "chirp/review")
        assert prompt["result"]["messages"][0]["content"]["text"] == SKILL_MD.decode()

        init = await rpc(client, "initialize")
        assert {"resources", "prompts"} <= set(init["result"]["capabilities"])


async def test_skill_reads_count_as_invocations(example_app, monkeypatch):
    bundle = _bundle()
    monkeypatch.setattr(serving, "published_skills", lambda: {"chirp/review": bundle})

    before = sys.modules["orrery_app_under_test"].sky_vitals.snapshot()["activity"][
        "invocations_24h"
    ]
    async with TestClient(example_app) as client:
        await rpc(
            client,
            "tools/call",
            {"name": "read_skill", "arguments": {"name": "chirp/review"}},
            "read_skill",
        )
        await rpc(
            client,
            "resources/read",
            {"uri": "orrery://skills/chirp/review/SKILL.md"},
            "orrery://skills/chirp/review/SKILL.md",
        )
        await rpc(client, "prompts/get", {"name": "chirp/review"}, "chirp/review")
    after = sys.modules["orrery_app_under_test"].sky_vitals.snapshot()["activity"][
        "invocations_24h"
    ]
    assert after - before == 3


def test_release_review_shows_skill_text_and_digests():
    from projects.publication_routes import _diff_view
    from projects.release_diff import compare_releases

    release = preview(skill_repo())
    view = _diff_view(compare_releases(release))
    star = view["stars"][0]
    assert star["kind"] == "skill"
    assert star["skill_text"] == SKILL_MD.decode()
    assert star["bundle_digest"] == release.stars[0].bundle.bundle_digest
    assert {f["path"] for f in star["skill_files"]} == {"SKILL.md", "helper.py"}


def test_changed_skill_file_changes_the_release_digest():
    before = preview(skill_repo()).stars[0]
    after = preview(skill_repo(helper=b"print('changed')\n")).stars[0]
    assert before.listing.content_digest == after.listing.content_digest
    assert before.content_digest != after.content_digest
