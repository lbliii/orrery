from __future__ import annotations

import json
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from listings.schema import listing_digest, parse_listing
from listings.store import ListingRow
from projects.release_diff import EndpointChange, compare_releases
from projects.source import ReleasePreview, RepositoryIdentity, StarPreview

pytestmark = pytest.mark.issue(591)

IDENTITY = RepositoryIdentity(11, 22, "https://github.com/example/sky", "main")
FIRST = "1" * 40
SECOND = "2" * 40


def star(slug, *, prefix="chirp", indent=None, endpoint=None, tools=("check",)):
    path = f".orrery/stars/{slug}.json"
    endpoint = endpoint or f"https://publisher-{slug}.example/mcp"
    raw = json.dumps(
        {
            "spec": "orrery-listing/0.2",
            "kind": "endpoint",
            "name": f"{prefix}/{slug}",
            "summary": f"Star {slug}",
            "endpoint": endpoint,
            "use_when": ["Check a Star"],
            "tools": tools,
        },
        indent=indent,
    ).encode()
    consent_url = (
        f"https://publisher-{slug}.example/.well-known/orrery-project/{prefix}/{slug}.json"
    )
    return StarPreview(path, parse_listing(raw), consent_url)


def release(*stars, commit=FIRST, prefix="chirp", identity=IDENTITY):
    manifest = {
        "spec": "orrery-project/0.1",
        "prefix": prefix,
        "stars": [{"path": star.path} for star in stars],
    }
    return ReleasePreview(
        identity, prefix, commit, commit, listing_digest(json.dumps(manifest).encode()), stars
    )


def listing(
    key,
    *,
    live_name="new/other",
    claimed_name=None,
    promoted_to=None,
    name="other/other",
    endpoint="https://other.example/mcp",
    tools=(),
):
    listing_json = {"name": name, "endpoint": endpoint, "tools": list(tools)}
    timestamp = datetime(2025, 1, 1, tzinfo=UTC)
    return ListingRow(
        listing_url=f"https://other.example/{key}.json",
        listing_json=listing_json,
        content_digest=listing_digest(json.dumps(listing_json).encode()),
        live_name=live_name,
        claimed_name=claimed_name,
        endpoint=endpoint,
        index_tier="newcomer",
        promoted_to=promoted_to,
        quiet=False,
        last_fetch_at=timestamp,
        last_error=None,
        created_at=timestamp,
        updated_at=timestamp,
    )


def test_first_publication_exposes_pinned_proposal_and_sorted_entries():
    alpha, beta = star("alpha"), star("beta")
    proposed = release(beta, alpha)
    diff = compare_releases(proposed)

    assert diff.current is None
    assert diff.proposed == replace(proposed, stars=(alpha, beta))
    assert diff.added == ("chirp/alpha", "chirp/beta")
    assert diff.changed == diff.removed == diff.unchanged == diff.endpoint_changes == ()
    assert proposed.stars == (beta, alpha)


def test_other_revision_and_manifest_order_preserve_both_pins():
    alpha, beta = star("alpha"), star("beta")
    current = release(alpha, beta)
    proposed = release(beta, alpha, commit=SECOND)
    diff = compare_releases(proposed, current=current)

    assert diff.current == current
    assert diff.proposed == replace(proposed, stars=(alpha, beta))
    assert diff.current.commit != diff.proposed.commit
    assert diff.current.manifest_digest != diff.proposed.manifest_digest
    assert diff.unchanged == ("chirp/alpha", "chirp/beta")
    assert diff.added == diff.changed == diff.removed == ()

    same_manifest = compare_releases(release(alpha, beta, commit=SECOND), current=current)
    assert same_manifest.proposed.manifest_digest == same_manifest.current.manifest_digest
    assert same_manifest.proposed.commit == SECOND
    assert same_manifest.unchanged == diff.unchanged
    assert compare_releases(replace(proposed, stars=(alpha, beta)), current=current) == diff


def test_update_distinguishes_exact_bytes_endpoint_moves_and_removals():
    alpha, beta, gamma, zeta = (star(slug) for slug in ("alpha", "beta", "gamma", "zeta"))
    byte_change = star("alpha", indent=2)
    endpoint_change = star("beta", endpoint="https://moved.example/mcp")
    current = release(gamma, beta, alpha)
    proposed = release(zeta, endpoint_change, byte_change, commit=SECOND)

    assert replace(byte_change.listing, content_digest=alpha.content_digest) == alpha.listing
    diff = compare_releases(proposed, current=current)

    assert diff.added == ("chirp/zeta",)
    assert diff.changed == ("chirp/alpha", "chirp/beta")
    assert diff.removed == ("chirp/gamma",)
    assert diff.unchanged == ()
    assert diff.endpoint_changes == (
        EndpointChange(beta.name, beta.endpoint, endpoint_change.endpoint),
    )
    assert diff.current.stars == (alpha, beta, gamma)
    assert diff.proposed.stars == (byte_change, endpoint_change, zeta)

    delisting = compare_releases(release(commit=SECOND), current=current)
    assert delisting.proposed.stars == ()
    assert delisting.removed == ("chirp/alpha", "chirp/beta", "chirp/gamma")
    assert delisting.added == delisting.changed == delisting.unchanged == ()


@pytest.mark.parametrize(
    ("proposed", "error"),
    [
        (release(star("alpha", prefix="other"), prefix="other"), "prefixes"),
        (release(identity=replace(IDENTITY, repo_id=12)), "repository IDs"),
        (release(identity=replace(IDENTITY, owner_id=23)), "owner IDs"),
        (release(star("alpha", prefix="other")), "prefix and slug"),
    ],
)
def test_rejects_mismatched_comparison_inputs(proposed, error):
    with pytest.raises(ValueError, match=error):
        compare_releases(proposed, current=release(star("alpha")))


@pytest.mark.parametrize("in_current", [False, True])
def test_rejects_duplicate_qualified_names(in_current):
    one = release(star("alpha"))
    duplicates = release(star("alpha"), star("alpha", indent=2))
    current, proposed = (duplicates, one) if in_current else (None, duplicates)
    with pytest.raises(ValueError, match="duplicate Star name"):
        compare_releases(proposed, current=current)


def test_same_repository_and_owner_may_have_an_updated_source_url():
    proposed = release(
        star("alpha"), identity=replace(IDENTITY, repository="https://github.com/example/renamed")
    )
    diff = compare_releases(proposed, current=release(star("alpha")))
    assert diff.unchanged == ("chirp/alpha",)
    assert diff.proposed.identity.repository == proposed.identity.repository


def test_standalone_evidence_includes_name_only_and_stronger_matches():
    alpha = star("alpha", tools=("probe", "check"))
    proposed = release(alpha)
    possible_continuation = listing(
        "known",
        live_name="new/alpha",
        promoted_to="chirp/alpha",
        endpoint=alpha.endpoint,
        tools=("check", "probe", "unrelated"),
    )
    name_only = listing("unrelated-name-claim", claimed_name="chirp/alpha")
    old_endpoint_only = listing("prior-endpoint", endpoint=alpha.endpoint)
    old_tool_only = listing("prior-tool", tools=("check",))
    historical_claim = listing("prior-claim", name="chirp/alpha")
    unrelated = listing("unrelated")
    current_rows = [name_only, possible_continuation, unrelated]
    historical_rows = [old_tool_only, old_endpoint_only, historical_claim]
    originals = deepcopy((current_rows, historical_rows))

    diff = compare_releases(
        proposed, current_listings=current_rows, historical_listings=historical_rows
    )

    hits = {hit.listing_url: hit for hit in diff.standalone_overlaps}
    assert set(hits) == {row.listing_url for row in (*current_rows, *historical_rows)} - {
        unrelated.listing_url
    }
    continuation = hits[possible_continuation.listing_url]
    assert continuation.snapshot == "current"
    assert continuation.name == "chirp/alpha"
    assert continuation.listing_digest == possible_continuation.content_digest
    assert continuation.matching_names == ("chirp/alpha", "new/alpha")
    assert continuation.matching_endpoint == alpha.endpoint
    assert continuation.matching_tools == ("check", "probe")
    claim = hits[name_only.listing_url]
    assert claim.matching_names == ("chirp/alpha",)
    assert claim.matching_endpoint is None
    assert claim.matching_tools == ()
    assert hits[old_endpoint_only.listing_url].snapshot == "historical"
    assert hits[old_endpoint_only.listing_url].matching_endpoint == alpha.endpoint
    assert hits[old_tool_only.listing_url].matching_tools == ("check",)
    assert hits[historical_claim.listing_url].matching_names == ("chirp/alpha",)
    assert diff.added == ("chirp/alpha",)
    assert diff == compare_releases(
        proposed,
        current_listings=reversed(current_rows),
        historical_listings=reversed(historical_rows),
    )
    assert (current_rows, historical_rows) == originals

    possible_continuation.listing_json["tools"].clear()
    assert continuation.matching_tools == ("check", "probe")


def test_same_listing_url_preserves_evidence_from_each_snapshot():
    alpha, beta = star("alpha"), star("beta")
    current = listing("moved", endpoint=beta.endpoint, tools=("check",))
    historical = listing("moved", endpoint=alpha.endpoint)

    diff = compare_releases(
        release(beta, alpha), current_listings=(current,), historical_listings=(historical,)
    )
    assert [(hit.name, hit.snapshot, hit.listing_digest) for hit in diff.standalone_overlaps] == [
        (alpha.name, "current", current.content_digest),
        (alpha.name, "historical", historical.content_digest),
        (beta.name, "current", current.content_digest),
    ]
