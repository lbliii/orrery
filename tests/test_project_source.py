from __future__ import annotations

import base64
import hashlib
import json
from collections import deque
from dataclasses import dataclass
from unittest.mock import MagicMock, Mock

import pytest

from projects import github
from projects.source import MAX_DOCUMENT_BYTES, ProjectSource, SourceError

pytestmark = pytest.mark.issue(571)

REPO = "https://github.com/example/sky"
API = "https://api.github.com/repos/example/sky"
COMMIT = "1" * 40
HEAD = "b" * 40
ROOT = "2" * 40
ORRERY = "3" * 40
STARS = "4" * 40
MANIFEST = "5" * 40
FIRST = "6" * 40
SECOND = "7" * 40
PROOF = "8" * 40
BRANCH = "release/default"
HEAD_PATH = "/git/ref/heads/release/default"
TARGET = {"repo_id": 11, "owner_id": 22, "prefix": "chirp", "commit": COMMIT}
CHALLENGE = "test-challenge-abc"
CHALLENGE_BYTES = CHALLENGE.encode()
ALPHA = ".orrery/stars/alpha.json"
BETA = ".orrery/stars/beta.json"


def json_bytes(data):
    return json.dumps(data, indent=2).encode()


@dataclass
class Expected:
    path: str
    body: dict | bytes | Exception


class FakeTransport:
    def __init__(self, *expected: Expected):
        self.expected = deque(expected)

    def __call__(self, url: str, *, max_bytes: int, timeout: float):
        assert self.expected, f"unexpected request for {url}"
        request = self.expected.popleft()
        body = request.body
        assert url == API + request.path
        assert 0 < timeout <= 8
        if request.path.startswith("/git/blobs/"):
            assert max_bytes == 96 * 1024
        else:
            assert max_bytes == 1024 * 1024
        if isinstance(body, Exception):
            raise body
        return body if isinstance(body, bytes) else json_bytes(body)


@pytest.fixture
def source():
    transports = []

    def build(*expected):
        transport = FakeTransport(*expected)
        transports.append(transport)
        return ProjectSource(transport)

    yield build
    assert all(not transport.expected for transport in transports)


def repo(**changes):
    return Expected(
        "",
        {
            "id": 11,
            "owner": {"id": 22, "login": "example"},
            "full_name": "example/sky",
            "private": False,
            "visibility": "public",
            "default_branch": BRANCH,
            **changes,
        },
    )


def head(sha=COMMIT):
    return Expected(
        HEAD_PATH,
        {
            "ref": f"refs/heads/{BRANCH}",
            "object": {"type": "commit", "sha": sha},
        },
    )


def git_commit(sha=COMMIT):
    return Expected(f"/git/commits/{sha}", {"sha": sha, "tree": {"sha": ROOT}})


def entry(path, sha, mode="040000", *, size=None, kind="tree"):
    result = {"path": path, "sha": sha, "type": kind, "mode": mode}
    if size is not None:
        result["size"] = size
    return result


def metadata(path, sha, raw):
    return entry(path, sha, "100644", size=len(raw), kind="blob")


def tree(sha, *entries, truncated=False):
    return Expected(f"/git/trees/{sha}", {"sha": sha, "tree": entries, "truncated": truncated})


def root():
    return tree(ROOT, entry(".orrery", ORRERY), entry("unrelated", STARS))


def blob(sha, raw):
    return Expected(
        f"/git/blobs/{sha}",
        {
            "sha": sha,
            "encoding": "base64",
            "content": base64.encodebytes(raw).decode(),
            "size": len(raw),
        },
    )


def proof_read(raw=CHALLENGE_BYTES):
    return (
        git_commit(),
        root(),
        tree(
            ORRERY,
            metadata("namespace-proof.txt", PROOF, raw),
            entry("stars", STARS),
            entry("project.json", MANIFEST),
        ),
        blob(PROOF, raw),
    )


def manifest(*paths, prefix="chirp"):
    return json_bytes(
        {
            "spec": "orrery-project/0.1",
            "prefix": prefix,
            "stars": [{"path": p} for p in paths],
        }
    )


def manifest_read(raw):
    return (
        git_commit(),
        root(),
        tree(
            ORRERY,
            metadata("project.json", MANIFEST, raw),
            entry("stars", STARS),
            entry("namespace-proof.txt", PROOF),
        ),
        blob(MANIFEST, raw),
    )


def listing(slug, **changes):
    return json_bytes(
        {
            "spec": "orrery-listing/0.2",
            "kind": "endpoint",
            "name": f"chirp/{slug}",
            "summary": f"Star {slug}",
            "endpoint": f"https://publisher-{slug}.example/api/mcp",
            "use_when": ["Check a Star"],
            "tools": ["check"],
            **changes,
        }
    )


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def test_proof_returns_bound_evidence_and_only_reads_the_proof(source):
    evidence = source(repo(), head(), *proof_read(), repo(), head()).verify_proof(
        REPO,
        **TARGET,
        challenge=CHALLENGE,
    )
    assert (evidence.repository, evidence.repo_id, evidence.owner_id) == (REPO, 11, 22)
    assert (evidence.prefix, evidence.commit) == ("chirp", COMMIT)
    assert evidence.challenge_fingerprint == digest(CHALLENGE.encode())
    assert CHALLENGE not in repr(evidence)


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/example/sky",
        "https://github.com.attacker.example/example/sky",
        "https://user@github.com/example/sky",
        "https://github.com:443/example/sky",
        "https://github.com/example/sky/",
        "https://github.com/example/sky.git",
        "https://github.com/example/sky?ref=main",
        "https://github.com/example/sky#main",
        "https://github.com/example/%2fsky",
        "https://github.com/example/..",
    ],
)
def test_noncanonical_repositories_are_rejected_before_requests(source, url):
    with pytest.raises(SourceError, match="invalid_repository_url"):
        source().repository_identity(url)


@pytest.mark.parametrize(
    ("changes", "error"),
    [
        ({"commit": "123abcd"}, "invalid_commit"),
        ({"prefix": "docs"}, "invalid_prefix"),
        ({"prefix": "Chirp"}, "invalid_prefix"),
        ({"repo_id": True}, "invalid_repository_identity"),
    ],
)
def test_invalid_target_does_not_get_requested(source, changes, error):
    with pytest.raises(SourceError, match=error):
        source().preview_release(REPO, **(TARGET | changes))


@pytest.mark.parametrize(
    ("identity", "error"),
    [
        (repo(private=True), "repository_unavailable"),
        (repo(visibility="internal"), "repository_unavailable"),
        (repo(id=99), "repository_identity_changed"),
        (repo(owner={"id": 99, "login": "example"}), "repository_identity_changed"),
        (repo(id=True), "invalid_github_response"),
        (repo(full_name="example/different"), "invalid_github_response"),
        (repo(default_branch="../different"), "invalid_github_response"),
    ],
)
def test_invalid_repo_identity_stops_before_any_git_requests(source, identity, error):
    with pytest.raises(SourceError, match=error):
        source(identity).verify_proof(REPO, **TARGET, challenge=CHALLENGE)


def test_default_head_must_match_before_proof_fetch(source):
    with pytest.raises(SourceError, match="proof_not_at_head"):
        source(repo(), head(HEAD)).verify_proof(REPO, **TARGET, challenge=CHALLENGE)


def test_proof_matching_is_byte_exact(source):
    requests = (repo(), head(), *proof_read((CHALLENGE + "\n").encode()))
    with pytest.raises(SourceError, match="challenge_mismatch"):
        source(*requests).verify_proof(REPO, **TARGET, challenge=CHALLENGE)


@pytest.mark.parametrize(
    ("final", "error"),
    [
        ((repo(), head(HEAD)), "repository_head_changed"),
        ((repo(default_branch="new-default"),), "repository_head_changed"),
        ((repo(id=99),), "repository_identity_changed"),
        ((repo(owner={"id": 99, "login": "example"}),), "repository_identity_changed"),
        ((repo(private=True),), "repository_unavailable"),
    ],
)
def test_proof_checks_identity_and_head_after_pinned_reads(source, final, error):
    with pytest.raises(SourceError, match=error):
        source(repo(), head(), *proof_read(), *final).verify_proof(
            REPO,
            **TARGET,
            challenge=CHALLENGE,
        )


def comparison(status="ahead", merge_base=COMMIT):
    return Expected(
        f"/compare/{COMMIT}...{HEAD}?per_page=1&page=2",
        {
            "status": status,
            "merge_base_commit": {"sha": merge_base},
        },
    )


def test_preview_of_pinned_ancestor_reads_only_declared_files(source):
    raw, alpha, beta = manifest(ALPHA, BETA), listing("alpha"), listing("beta")
    release = source(
        repo(),
        head(HEAD),
        comparison(),
        *manifest_read(raw),
        tree(
            STARS,
            metadata("alpha.json", FIRST, alpha),
            metadata("beta.json", SECOND, beta),
            entry("unlisted.json", PROOF, "120000", kind="blob"),
        ),
        blob(FIRST, alpha),
        blob(SECOND, beta),
        repo(),
        head(HEAD),
    ).preview_release(REPO, **TARGET)
    assert release.commit == COMMIT
    assert release.default_head == HEAD
    assert release.identity.repository == REPO
    assert release.manifest_digest == digest(raw)
    for star, path, name, document in zip(
        release.stars,
        (ALPHA, BETA),
        ("alpha", "beta"),
        (alpha, beta),
        strict=True,
    ):
        assert star.path == path
        assert star.name == f"chirp/{name}"
        assert star.description == f"Star {name}"
        assert star.content_digest == digest(document)
        publisher = f"https://publisher-{name}.example"
        assert star.endpoint == f"{publisher}/api/mcp"
        assert star.consent_url == f"{publisher}/.well-known/orrery-project/chirp/{name}.json"


def test_preview_of_empty_release_does_not_read_star_tree_or_proof(source):
    raw = manifest()
    release = source(repo(), head(), *manifest_read(raw), repo(), head()).preview_release(
        REPO,
        **TARGET,
    )
    assert release.manifest_digest == digest(raw)
    assert release.stars == ()


@pytest.mark.parametrize("result", [comparison("diverged"), comparison(merge_base=HEAD)])
def test_unreachable_preview_stops_before_reading_files(source, result):
    with pytest.raises(SourceError, match="commit_not_reachable"):
        source(repo(), head(HEAD), result).preview_release(REPO, **TARGET)


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (b"\xff", "invalid_manifest"),
        (
            b'{"spec":"x","spec":"orrery-project/0.1","prefix":"chirp","stars":[]}',
            "invalid_manifest",
        ),
        (manifest(prefix="other"), "manifest_prefix_mismatch"),
        (
            json_bytes({"spec": "orrery-project/0.1", "prefix": "chirp", "stars": [], "extra": 1}),
            "invalid_manifest",
        ),
        (
            manifest(*(f".orrery/stars/star-{index}.json" for index in range(33))),
            "invalid_manifest",
        ),
        (manifest(ALPHA, ALPHA), "invalid_star_path"),
        (manifest(".orrery/stars/../secret.json"), "invalid_star_path"),
        (manifest(".orrery/stars/%61lpha.json"), "invalid_star_path"),
        (manifest(".orrery/stars/alpha.json\n"), "invalid_star_path"),
        (manifest("/.orrery/stars/alpha.json"), "invalid_star_path"),
        (manifest(".orrery\\stars\\alpha.json"), "invalid_star_path"),
    ],
)
def test_bad_manifest_stops_before_accessing_declared_paths(source, raw, error):
    with pytest.raises(SourceError, match=error):
        source(repo(), head(), *manifest_read(raw)).preview_release(REPO, **TARGET)


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        (listing("beta"), "listing_name_mismatch"),
        (listing("alpha", name="Chirp/Alpha"), "listing_name_mismatch"),
        (listing("alpha", endpoint="http://publisher-alpha.example"), "invalid_listing"),
        (listing("alpha", endpoint="https://user@publisher-alpha.example"), "invalid_listing"),
        (listing("alpha", endpoint="https://publisher-alpha.example:444/mcp"), "invalid_listing"),
        (listing("alpha", summary={}), "invalid_listing"),
        (listing("alpha", use_when=[None]), "invalid_listing"),
        (listing("alpha", spec="other"), "invalid_listing"),
        (listing("alpha")[:-1] + b', "tools":[]}', "invalid_listing"),
    ],
)
def test_invalid_listing_rejected_without_publisher_contact(source, raw, error):
    with pytest.raises(SourceError, match=error):
        source(
            repo(),
            head(),
            *manifest_read(manifest(ALPHA)),
            tree(STARS, metadata("alpha.json", FIRST, raw)),
            blob(FIRST, raw),
        ).preview_release(REPO, **TARGET)


@pytest.mark.parametrize(("mode", "kind"), [("120000", "blob"), ("160000", "commit")])
def test_unsafe_types_for_declared_file_are_never_fetched(source, mode, kind):
    with pytest.raises(SourceError, match="unsafe_source_path"):
        source(
            repo(),
            head(),
            *manifest_read(manifest(ALPHA)),
            tree(STARS, entry("alpha.json", FIRST, mode, kind=kind)),
        ).preview_release(REPO, **TARGET)


@pytest.mark.parametrize("mode", ["120000", "160000"])
def test_unsafe_ancestor_is_never_traversed(source, mode):
    with pytest.raises(SourceError, match="unsafe_source_path"):
        source(
            repo(),
            head(),
            git_commit(),
            tree(ROOT, entry(".orrery", ORRERY, mode)),
        ).verify_proof(REPO, **TARGET, challenge=CHALLENGE)


def test_rejects_tree_object_payload_with_truncated_metadata(source):
    with pytest.raises(SourceError, match="invalid_git_tree"):
        source(repo(), head(), git_commit(), tree(ROOT, truncated=True)).preview_release(
            REPO,
            **TARGET,
        )


def test_missing_git_object_is_distinct_from_a_missing_repo(source):
    with pytest.raises(SourceError, match="github_not_found"):
        source(
            repo(),
            head(),
            Expected(f"/git/commits/{COMMIT}", SourceError("github_not_found")),
        ).preview_release(REPO, **TARGET)


def test_oversize_file_is_rejected_before_blob_request(source):
    with pytest.raises(SourceError, match="source_file_too_large"):
        source(
            repo(),
            head(),
            git_commit(),
            root(),
            tree(
                ORRERY,
                entry("project.json", MANIFEST, "100644", size=MAX_DOCUMENT_BYTES + 1, kind="blob"),
            ),
        ).preview_release(REPO, **TARGET)


def test_oversize_blob_despite_small_reported_size_is_rejected(source):
    document = blob(MANIFEST, b"a" * (MAX_DOCUMENT_BYTES + 1))
    document.body["size"] = 1
    with pytest.raises(SourceError, match="source_file_too_large"):
        source(
            repo(),
            head(),
            git_commit(),
            root(),
            tree(ORRERY, metadata("project.json", MANIFEST, b"a")),
            document,
        ).preview_release(REPO, **TARGET)


@pytest.mark.parametrize(
    ("value", "error"),
    [
        (b"x" * (1024 * 1024 + 1), "github_response_too_large"),
        (b"{bad}", "invalid_github_response"),
        (OSError(), "github_request_failed"),
        (TimeoutError(), "github_timeout"),
        (SourceError("github_not_found"), "repository_unavailable"),
    ],
)
def test_transport_errors_are_explicit(source, value, error):
    with pytest.raises(SourceError, match=error):
        source(Expected("", value)).repository_identity(REPO)


@pytest.mark.parametrize(
    "status,error",
    [
        (302, "github_request_failed"),
        (404, "github_not_found"),
        (429, "github_request_failed"),
    ],
)
def test_default_transport_has_no_redirect_or_auth_flow(monkeypatch, status, error):
    response = MagicMock(status=status)
    response.__enter__.return_value = response
    connection = Mock()
    connection.getresponse.return_value = response
    connect = Mock(return_value=connection)
    monkeypatch.setattr(github, "HTTPSConnection", connect)

    with pytest.raises(SourceError, match=error):
        github.fetch_github(API, max_bytes=100, timeout=2)

    connect.assert_called_once_with("api.github.com", timeout=2)
    connection.request.assert_called_once_with(
        "GET",
        "/repos/example/sky",
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "Orrery",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    response.read1.assert_not_called()
    connection.close.assert_called_once()
