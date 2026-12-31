"""Read-only GitHub repository verification and pinned Star previews (ADR 0014)."""

from __future__ import annotations

import base64
import hmac
import json
import re
from dataclasses import dataclass
from time import monotonic
from typing import Any
from urllib.parse import quote, urlsplit

from listings.schema import ListingDocument, ListingError, listing_digest, parse_listing
from listings.skills import SkillBundle, ingest_skill_bundle
from namespaces.validation import is_reserved_slug, is_valid_slug

from .github import API_ORIGIN, GitHubTransport, SourceError, fetch_github

MAX_DOCUMENT_BYTES = 64 * 1024
MAX_STARS = 32
_MAX_API_BYTES = 1024 * 1024
_MAX_BLOB_RESPONSE_BYTES = 96 * 1024  # Base64, line breaks, JSON and GitHub metadata.
_REQUEST_TIMEOUT = 8.0
_OPERATION_TIMEOUT = 30.0
_GITHUB_REPOSITORY = re.compile(
    r"https://github\.com/([a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?)/"
    r"([a-zA-Z0-9_.-]{1,100})"
)
_SHA = re.compile(r"[a-f0-9]{40}")
_STAR_PATH = re.compile(r"\.orrery/stars/([a-z][a-z0-9-]{1,62})\.json")


@dataclass(frozen=True, slots=True)
class RepositoryIdentity:
    repo_id: int
    owner_id: int
    repository: str
    default_branch: str


@dataclass(frozen=True, slots=True)
class ProofEvidence:
    repo_id: int
    owner_id: int
    prefix: str
    commit: str
    challenge_fingerprint: str
    repository: str


@dataclass(frozen=True, slots=True)
class StarPreview:
    path: str
    listing: ListingDocument
    consent_url: str
    bundle: SkillBundle | None = None

    @property
    def kind(self) -> str:
        return self.listing.kind

    @property
    def is_skill(self) -> bool:
        return self.listing.kind == "skill"

    @property
    def name(self) -> str:
        return self.listing.desired_name

    @property
    def description(self) -> str:
        return self.listing.summary

    @property
    def endpoint(self) -> str:
        return self.listing.endpoint

    @property
    def content_digest(self) -> str:
        """Listing digest, bound to the skill bundle digest for Skill Stars."""
        if self.bundle is None:
            return self.listing.content_digest
        material = f"{self.listing.content_digest}:{self.bundle.bundle_digest}"
        return listing_digest(material.encode("ascii"))


@dataclass(frozen=True, slots=True)
class ReleasePreview:
    identity: RepositoryIdentity
    prefix: str
    commit: str
    default_head: str
    manifest_digest: str
    stars: tuple[StarPreview, ...]


class ProjectSource:
    """Read public repository evidence for trusted application and release code."""

    def __init__(self, transport: GitHubTransport = fetch_github) -> None:
        self._transport = transport

    def repository_identity(self, repository: str) -> RepositoryIdentity:
        """Resolve a canonical public GitHub URL to immutable provider IDs."""
        return _Repository(repository, self._transport).identity()

    def current_repository(self, repository: str, repo_id: int) -> RepositoryIdentity:
        """Follow a rename only by resolving the already-bound immutable provider ID."""
        if not _is_id(repo_id):
            raise SourceError("invalid_repository_identity")
        source = _Repository(repository, self._transport)
        try:
            identity = source.identity()
        except SourceError as exc:
            if exc.code not in {"repository_unavailable", "github_request_failed"}:
                raise
        else:
            if identity.repo_id == repo_id:
                return identity

        source._url = f"{API_ORIGIN}/repositories/{repo_id}"
        data = source.api()
        full_name = data.get("full_name")
        if not isinstance(full_name, str):
            raise SourceError("invalid_github_response")
        canonical = _Repository(f"https://github.com/{full_name}", self._transport)
        identity = canonical.parse_identity(data)
        if identity.repo_id != repo_id:
            raise SourceError("repository_identity_changed")
        return identity

    def verify_proof(
        self,
        repository: str,
        *,
        repo_id: int,
        owner_id: int,
        prefix: str,
        commit: str,
        challenge: str,
    ) -> ProofEvidence:
        """Verify exact challenge bytes at the current default-branch head."""
        _validate_target(prefix, commit, repo_id, owner_id)
        try:
            expected = challenge.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise SourceError("invalid_challenge") from exc
        if not expected or len(expected) > MAX_DOCUMENT_BYTES:
            raise SourceError("invalid_challenge")

        source = _Repository(repository, self._transport)
        identity = source.match_identity(repo_id, owner_id)
        if source.head(identity) != commit:
            raise SourceError("proof_not_at_head")
        files = source.pinned_files(commit)
        raw = files.read(".orrery/namespace-proof.txt")
        if not hmac.compare_digest(raw, expected):
            raise SourceError("challenge_mismatch")
        source.check_unchanged(identity, commit)
        return ProofEvidence(
            repo_id,
            owner_id,
            prefix,
            commit,
            listing_digest(expected),
            identity.repository,
        )

    def preview_release(
        self,
        repository: str,
        *,
        repo_id: int,
        owner_id: int,
        prefix: str,
        commit: str,
    ) -> ReleasePreview:
        """Read opt-in files at a reachable commit and prepare publisher consent URLs."""
        _validate_target(prefix, commit, repo_id, owner_id)
        source = _Repository(repository, self._transport)
        identity = source.match_identity(repo_id, owner_id)
        head = source.head(identity)
        source.check_reachable(commit, head)
        files = source.pinned_files(commit)
        raw = files.read(".orrery/project.json")
        paths = _manifest_paths(raw, prefix)
        stars = tuple(_preview_star(path, prefix, files.read(path), files) for path in paths)
        source.check_unchanged(identity, head)
        return ReleasePreview(identity, prefix, commit, head, listing_digest(raw), stars)


class _Repository:
    def __init__(self, repository: str, transport: GitHubTransport) -> None:
        owner, name = _repository_parts(repository)
        self.slug = f"{owner}/{name}"
        self._url = f"{API_ORIGIN}/repos/{self.slug}"
        self._transport = transport
        self._deadline = monotonic() + _OPERATION_TIMEOUT

    def api(self, path: str = "", *, max_bytes: int = _MAX_API_BYTES) -> dict[str, Any]:
        timeout = min(self._deadline - monotonic(), _REQUEST_TIMEOUT)
        if timeout <= 0:
            raise SourceError("github_timeout")
        try:
            raw = self._transport(f"{self._url}{path}", max_bytes=max_bytes, timeout=timeout)
        except SourceError as exc:
            if exc.code == "github_not_found" and not path:
                raise SourceError("repository_unavailable") from exc
            raise
        except TimeoutError as exc:
            raise SourceError("github_timeout") from exc
        except OSError as exc:
            raise SourceError("github_request_failed") from exc
        if monotonic() >= self._deadline:
            raise SourceError("github_timeout")
        if len(raw) > max_bytes:
            raise SourceError("github_response_too_large")
        return _json_object(raw, "invalid_github_response")

    def identity(self) -> RepositoryIdentity:
        return self.parse_identity(self.api())

    def parse_identity(self, data: dict[str, Any]) -> RepositoryIdentity:
        if data.get("private") is not False or data.get("visibility", "public") != "public":
            raise SourceError("repository_unavailable")
        owner = data.get("owner")
        repo_id = data.get("id")
        branch = data.get("default_branch")
        full_name = data.get("full_name")
        if (
            not _is_id(repo_id)
            or not isinstance(owner, dict)
            or not _is_id(owner.get("id"))
            or not isinstance(full_name, str)
            or full_name.lower() != self.slug.lower()
            or owner.get("login") != full_name.partition("/")[0]
            or not _is_branch(branch)
        ):
            raise SourceError("invalid_github_response")
        return RepositoryIdentity(repo_id, owner["id"], f"https://github.com/{full_name}", branch)

    def match_identity(self, repo_id: int, owner_id: int) -> RepositoryIdentity:
        identity = self.identity()
        if (identity.repo_id, identity.owner_id) != (repo_id, owner_id):
            raise SourceError("repository_identity_changed")
        return identity

    def head(self, identity: RepositoryIdentity) -> str:
        branch = identity.default_branch
        ref = self.api(f"/git/ref/heads/{quote(branch, safe='/')}")
        obj = ref.get("object")
        if (
            ref.get("ref") != f"refs/heads/{branch}"
            or not isinstance(obj, dict)
            or obj.get("type") != "commit"
            or not _is_sha(obj.get("sha"))
        ):
            raise SourceError("invalid_github_response")
        return obj["sha"]

    def check_unchanged(self, identity: RepositoryIdentity, head: str) -> None:
        current = self.match_identity(identity.repo_id, identity.owner_id)
        if current.default_branch != identity.default_branch or self.head(current) != head:
            raise SourceError("repository_head_changed")

    def check_reachable(self, commit: str, head: str) -> None:
        if commit == head:
            return
        # GitHub includes changed-file data only on the first comparison page.
        comparison = self.api(f"/compare/{commit}...{head}?per_page=1&page=2")
        merge_base = comparison.get("merge_base_commit")
        if (
            comparison.get("status") != "ahead"
            or not isinstance(merge_base, dict)
            or merge_base.get("sha") != commit
        ):
            raise SourceError("commit_not_reachable")

    def pinned_files(self, commit: str) -> _PinnedFiles:
        data = self.api(f"/git/commits/{commit}")
        tree = data.get("tree")
        if data.get("sha") != commit or not isinstance(tree, dict) or not _is_sha(tree.get("sha")):
            raise SourceError("invalid_github_response")
        return _PinnedFiles(self, tree["sha"])


class _PinnedFiles:
    def __init__(self, source: _Repository, root: str) -> None:
        self._source = source
        self._root = root
        self._trees: dict[str, dict[str, dict[str, Any]]] = {}

    def _entry(self, tree: str, name: str) -> dict[str, Any]:
        if tree not in self._trees:
            data = self._source.api(f"/git/trees/{tree}")
            entries = data.get("tree")
            if data.get("sha") != tree or data.get("truncated") is not False:
                raise SourceError("invalid_git_tree")
            if not isinstance(entries, list):
                raise SourceError("invalid_git_tree")
            by_name: dict[str, dict[str, Any]] = {}
            for entry in entries:
                path = entry.get("path") if isinstance(entry, dict) else None
                if not isinstance(path, str) or path in by_name:
                    raise SourceError("invalid_git_tree")
                by_name[path] = entry
            self._trees[tree] = by_name
        entry = self._trees[tree].get(name)
        if entry is None:
            raise SourceError("source_file_missing")
        if not _is_sha(entry.get("sha")):
            raise SourceError("invalid_git_tree")
        return entry

    def read(self, path: str) -> bytes:
        *dirs, name = path.split("/")
        tree = self._root
        for part in dirs:
            entry = self._entry(tree, part)
            if (entry.get("type"), entry.get("mode")) != ("tree", "040000"):
                raise SourceError("unsafe_source_path")
            tree = entry["sha"]
        entry = self._entry(tree, name)
        if entry.get("type") != "blob" or entry.get("mode") not in ("100644", "100755"):
            raise SourceError("unsafe_source_path")
        size = entry.get("size")
        if type(size) is not int or size < 0:
            raise SourceError("invalid_git_tree")
        if size > MAX_DOCUMENT_BYTES:
            raise SourceError("source_file_too_large")
        return self._blob(entry["sha"], size)

    def _blob(self, sha: str, size: int) -> bytes:
        data = self._source.api(f"/git/blobs/{sha}", max_bytes=_MAX_BLOB_RESPONSE_BYTES)
        content = data.get("content")
        if (
            data.get("sha") != sha
            or type(data.get("size")) is not int
            or data["size"] != size
            or data.get("encoding") != "base64"
            or not isinstance(content, str)
        ):
            raise SourceError("invalid_git_blob")
        try:
            raw = base64.b64decode(content.replace("\n", ""), validate=True)
        except ValueError as exc:
            raise SourceError("invalid_git_blob") from exc
        if len(raw) > MAX_DOCUMENT_BYTES:
            raise SourceError("source_file_too_large")
        if len(raw) != size:
            raise SourceError("invalid_git_blob")
        return raw


def _repository_parts(repository: str) -> tuple[str, str]:
    match = _GITHUB_REPOSITORY.fullmatch(repository)
    if not match or match[2] in {".", ".."} or match[2].lower().endswith(".git"):
        raise SourceError("invalid_repository_url")
    return match[1], match[2]


def _is_id(value: object) -> bool:
    return type(value) is int and value > 0


def _is_sha(value: object) -> bool:
    return isinstance(value, str) and _SHA.fullmatch(value) is not None


def _is_branch(branch: object) -> bool:
    # Preserve the provider's branch spelling while excluding ambiguous URL path components.
    return (
        isinstance(branch, str)
        and 0 < len(branch) <= 255
        and not any(char in branch for char in "%\\?#")
        and not any(not char.isprintable() or char.isspace() for char in branch)
        and not any(part in {"", ".", ".."} for part in branch.split("/"))
    )


def _validate_target(prefix: str, commit: str, repo_id: int, owner_id: int) -> None:
    if not is_valid_slug(prefix) or is_reserved_slug(prefix) or prefix == "docs":
        raise SourceError("invalid_prefix")
    if not _is_sha(commit):
        raise SourceError("invalid_commit")
    if not _is_id(repo_id) or not _is_id(owner_id):
        raise SourceError("invalid_repository_identity")


def _json_object(raw: bytes, reason: str) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    def invalid_constant(_value: str) -> Any:
        raise ValueError("non-JSON constant")

    try:
        data = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=unique,
            parse_constant=invalid_constant,
        )
    except (ValueError, RecursionError) as exc:
        raise SourceError(reason) from exc
    if not isinstance(data, dict):
        raise SourceError(reason)
    return data


def _manifest_paths(raw: bytes, prefix: str) -> list[str]:
    data = _json_object(raw, "invalid_manifest")
    if set(data) != {"spec", "prefix", "stars"} or data["spec"] != "orrery-project/0.1":
        raise SourceError("invalid_manifest")
    if data["prefix"] != prefix:
        raise SourceError("manifest_prefix_mismatch")
    entries = data["stars"]
    if not isinstance(entries, list) or len(entries) > MAX_STARS:
        raise SourceError("invalid_manifest")
    paths: dict[str, None] = {}
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"path"}:
            raise SourceError("invalid_manifest")
        path = entry["path"]
        if not isinstance(path, str) or _STAR_PATH.fullmatch(path) is None or path in paths:
            raise SourceError("invalid_star_path")
        paths[path] = None
    return list(paths)


def _preview_star(
    path: str, prefix: str, raw: bytes, files: _PinnedFiles | None = None
) -> StarPreview:
    data = _json_object(raw, "invalid_listing")
    slug = path.removeprefix(".orrery/stars/").removesuffix(".json")
    name = f"{prefix}/{slug}"
    if data.get("name") != name:
        raise SourceError("listing_name_mismatch")
    if data.get("kind") == "skill":
        return _preview_skill_star(path, prefix, raw, data, files)
    for field in ("spec", "summary", "endpoint"):
        if not isinstance(data.get(field), str):
            raise SourceError("invalid_listing")
    for field in ("use_when", "tools"):
        items = data.get(field)
        if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
            raise SourceError("invalid_listing")
    for field in ("transport", "key_id", "alg", "contact", "inputs_summary"):
        if data.get(field) is not None and not isinstance(data[field], str):
            raise SourceError("invalid_listing")
    price = data.get("price_per_call")
    if price is not None and type(price) not in (str, int, float):
        raise SourceError("invalid_listing")
    try:
        listing = parse_listing(raw)
        origin = _publisher_origin(listing.endpoint)
    except ValueError as exc:
        raise SourceError("invalid_listing") from exc
    return StarPreview(path, listing, f"{origin}/.well-known/orrery-project/{name}.json")


def _preview_skill_star(
    path: str,
    prefix: str,
    raw: bytes,
    data: dict[str, Any],
    files: _PinnedFiles | None,
) -> StarPreview:
    """Validate a skill listing and ingest its bundle from the same pinned commit."""
    for field in ("spec", "summary"):
        if not isinstance(data.get(field), str):
            raise SourceError("invalid_listing")
    use_when = data.get("use_when")
    if not isinstance(use_when, list) or not all(isinstance(item, str) for item in use_when):
        raise SourceError("invalid_listing")
    try:
        listing = parse_listing(raw)
    except ValueError as exc:
        raise SourceError("invalid_listing") from exc
    if files is None or listing.skill is None:
        raise SourceError("invalid_listing")

    def read(skill_path: str) -> bytes:
        try:
            return files.read(skill_path)
        except SourceError as exc:
            if exc.code == "source_file_too_large":
                raise ListingError("skill_file_too_large") from exc
            if exc.code == "unsafe_source_path":
                raise ListingError(
                    "invalid_skill_path", "skill files must be regular files"
                ) from exc
            raise

    try:
        bundle = ingest_skill_bundle(listing.skill, read)
    except ListingError as exc:
        raise SourceError(exc.code) from exc
    return StarPreview(path, listing, "", bundle)


def _publisher_origin(endpoint: str) -> str:
    if "\\" in endpoint or any(ord(char) <= 32 or ord(char) == 127 for char in endpoint):
        raise ValueError("invalid endpoint")
    url = urlsplit(endpoint)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or url.port not in (None, 443)
        or "%" in url.netloc
    ):
        raise ValueError("invalid publisher origin")
    return f"https://{url.netloc}"
