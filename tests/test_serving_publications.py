"""PostgreSQL acceptance for controller-owned public built-in generations."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

import psycopg
import pytest

from catalog.models import ResolveRecord
from catalog.provider import ProviderCard
from scripts.activity_evidence import ControllerSnapshot, publish_serving_evidence
from serving.publications import PublicationError, ServingPublications
from sky.activity import read_serving_evidence
from tests.test_project_identity import database_url as database_url

pytestmark = pytest.mark.issue(628)

ALPHA = ResolveRecord(
    name="orrery/alpha",
    endpoint="mcp://catalog.example.test/alpha",
    content_digest="sha256:" + "a" * 64,
    provider_card=ProviderCard(
        publisher="orrery",
        endpoint="mcp://catalog.example.test/alpha",
        transport="streamable-http",
        connection_route="direct-mcp",
        compute_locality="orrery-hosted",
        authentication="none",
        approval="not-required",
        write_authority="read-only",
        terms_url=None,
        retention="none",
        attribution="Orrery",
        pricing="free",
    ),
)
BETA = replace(ALPHA, name="orrery/beta", endpoint="mcp://catalog.example.test/beta")

ALPHA_ONLY = frozenset({ALPHA.name})
BOTH = frozenset({ALPHA.name, BETA.name})
EMPTY = frozenset()


def _observe(store, revision, records, expected, *, complete=True, baseline=False):
    return store.observe(
        revision,
        records=records,
        expected_builtins=expected,
        complete=complete,
        baseline=baseline,
    )


def _now(conn):
    return conn.execute("SELECT extract(epoch FROM clock_timestamp())::float8").fetchone()[0]


def test_restart_and_overlapping_revision_preserve_only_current_history(database_url, tmp_path):
    first = ServingPublications(database_url)
    with psycopg.connect(database_url) as conn:
        before = _now(conn)
        initial = _observe(first, 12, (ALPHA, BETA), BOTH)
        after = _now(conn)
    assert all(before <= item.since <= after for item in initial.values())
    assert len({item.generation for item in initial.values()}) == 2

    # A retry can arrive in a different record order, with rotating signing metadata.
    restarted = ServingPublications(database_url)
    assert _observe(restarted, 12, (BETA, replace(ALPHA, key_id="new-key")), BOTH) == initial
    updated_alpha = replace(ALPHA, content_digest="sha256:" + "b" * 64)
    updated = _observe(restarted, 13, (updated_alpha,), ALPHA_ONLY)
    assert updated == {ALPHA.name: initial[ALPHA.name]}
    with pytest.raises(PublicationError, match="stale"):
        _observe(first, 12, (ALPHA, BETA), BOTH)
    assert _observe(first, 13, (updated_alpha,), ALPHA_ONLY) == updated

    snapshot = ControllerSnapshot(
        as_of=after,
        reporting_since=before,
        workers=(),
        closed_days={},
        builtins=updated,
        eligible_builtins=ALPHA_ONLY,
    )
    path = tmp_path / "evidence.json"
    publish_serving_evidence(path, snapshot)
    assert read_serving_evidence(path).builtins == updated

    reused = _observe(first, 14, (updated_alpha, BETA), BOTH)
    assert reused[ALPHA.name] == initial[ALPHA.name]
    assert reused[BETA.name].generation != initial[BETA.name].generation
    assert reused[BETA.name].since >= after


def test_source_changes_rename_and_private_transition_end_generations(database_url):
    store = ServingPublications(database_url)
    original = _observe(store, 1, (ALPHA,), ALPHA_ONLY)[ALPHA.name]
    moved = replace(ALPHA, endpoint="mcp://catalog.example.test/moved")
    relocation = _observe(store, 2, (moved,), ALPHA_ONLY)[ALPHA.name]
    new_publisher = replace(moved, provider_card=replace(ALPHA.provider_card, publisher="example"))
    transfer = _observe(store, 3, (new_publisher,), ALPHA_ONLY)[ALPHA.name]
    rename = _observe(store, 4, (BETA,), frozenset({BETA.name}))[BETA.name]
    assert _observe(store, 5, (replace(BETA, visibility="private"),), EMPTY) == {}
    assert _observe(store, 5, (), EMPTY) == {}
    republication = _observe(store, 6, (BETA,), frozenset({BETA.name}))[BETA.name]
    generations = (original, relocation, transfer, rename, republication)
    assert len({item.generation for item in generations}) == len(generations)
    assert [item.since for item in generations] == sorted(item.since for item in generations)


@pytest.mark.parametrize(
    ("revision", "records", "expected", "complete", "error"),
    [
        (1, (replace(ALPHA, content_digest="sha256:" + "b" * 64),), ALPHA_ONLY, True, "conflict"),
        (3, (ALPHA,), ALPHA_ONLY, True, "skipped"),
        (2, None, EMPTY, False, "incomplete"),
        (2, (), EMPTY, False, "incomplete"),
        (2, None, EMPTY, True, "incomplete"),
        (2, "", EMPTY, True, "incomplete"),
        (2, (), ALPHA_ONLY, True, "expected"),
        (2, (ALPHA,), EMPTY, True, "expected"),
        (2, (ALPHA, ALPHA), ALPHA_ONLY, True, "ambiguous"),
        (2, (ALPHA, replace(ALPHA, visibility="private")), ALPHA_ONLY, True, "expected"),
        (2, (ALPHA,), frozenset({"orrery/ALPHA"}), True, "incomplete"),
        (2, (replace(ALPHA, provider_card=None),), ALPHA_ONLY, True, "source"),
        (
            2,
            (replace(ALPHA, endpoint="mcp://operator:secret@example.test/alpha"),),
            ALPHA_ONLY,
            True,
            "endpoint",
        ),
    ],
)
def test_uncertainty_survives_restart_and_requires_fresh_baseline(
    database_url, revision, records, expected, complete, error
):
    store = ServingPublications(database_url)
    original = _observe(store, 1, (ALPHA,), ALPHA_ONLY)[ALPHA.name]
    with pytest.raises(PublicationError, match=error):
        _observe(store, revision, records, expected, complete=complete)
    with psycopg.connect(database_url) as conn:
        assert conn.execute(
            "SELECT revision, active FROM serving_publication_state"
        ).fetchone() == (revision, None)

    restarted = ServingPublications(database_url)
    with pytest.raises(PublicationError, match="fresh baseline"):
        _observe(restarted, revision, (ALPHA,), ALPHA_ONLY, baseline=True)
    with pytest.raises(PublicationError, match="fresh baseline"):
        _observe(restarted, revision + 1, (ALPHA,), ALPHA_ONLY)
    with pytest.raises(PublicationError, match="stale"):
        _observe(store, revision, (ALPHA,), ALPHA_ONLY)
    recovered = _observe(restarted, revision + 2, (ALPHA,), ALPHA_ONLY, baseline=True)
    assert recovered[ALPHA.name].generation != original.generation
    assert recovered[ALPHA.name].since >= original.since
    assert _observe(store, revision + 2, (ALPHA,), ALPHA_ONLY, baseline=True) == recovered


def test_excludes_project_private_and_nonstar_records_and_discards_metadata(database_url):
    store = ServingPublications(database_url)
    decorated = replace(
        ALPHA,
        description="input-marker",
        tools=("tool-marker",),
        key_id="signing-marker",
    )
    private = replace(ALPHA, name="orrery/private-marker", visibility="private")
    project = replace(ALPHA, name="example/project-marker", index_tier="project")
    composite = replace(ALPHA, name="orrery/nonstar-marker", kind="constellation")
    records = (decorated, private, project, composite, replace(project, name=ALPHA.name))
    assert set(_observe(store, 1, records, ALPHA_ONLY)) == ALPHA_ONLY
    with psycopg.connect(database_url) as conn:
        payload = conn.execute("SELECT active::text FROM serving_publication_state").fetchone()[0]
    assert "marker" not in payload
    assert ALPHA.endpoint not in payload
    assert ALPHA.content_digest not in payload


def test_concurrent_identical_revisions_share_one_generation(database_url):
    first = ServingPublications(database_url)
    second = ServingPublications(database_url)
    ready = Barrier(2, timeout=5)

    def observe(store):
        ready.wait()
        return _observe(store, 1, (ALPHA,), ALPHA_ONLY)

    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(observe, controller) for controller in (first, second)]
        initial, retry = (item.result() for item in pending)
    assert set(initial) == ALPHA_ONLY
    assert initial == retry
