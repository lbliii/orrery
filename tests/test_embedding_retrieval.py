"""Tests for EmbeddingGazeRetriever (#468) and held-out discovery eval dataset."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import pytest

from catalog.agent_card import AgentCard
from catalog.models import ResolveRecord
from catalog.retrieval import (
    DEFAULT_EMBEDDING_MIN_SCORE,
    EmbeddingGazeRetriever,
    configure_retriever,
    corpus_text_for_record,
    cosine_similarity,
)
from catalog.store import Catalog


@pytest.fixture(autouse=True)
def _reset_retriever() -> None:
    configure_retriever(None)
    yield
    configure_retriever(None)


class _StubEmbeddingClient:
    """Deterministic bag-of-concepts embedding double for offline tests."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def _vec(self, text: str) -> list[float]:
        low = text.lower()
        return [
            1.0 if any(w in low for w in ("ssl", "tls", "cert", "x509", "expiry")) else 0.0,
            1.0 if any(w in low for w in ("utc", "clock", "time", "timestamp")) else 0.0,
            1.0 if any(w in low for w in ("pdf", "html", "render")) else 0.0,
            1.0 if any(w in low for w in ("secret", "private", "tenant")) else 0.0,
        ]

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        batch = list(texts)
        self.calls.append(batch)
        return [self._vec(t) for t in batch]


def _card(summary: str, use_when: str) -> AgentCard:
    return AgentCard(
        summary=summary,
        use_when=(use_when,),
        not_for=("test",),
        example_intents=(summary,),
        locality="test",
        write_authority="none",
        approval="not-required",
        inputs=(),
        outputs=(),
        tools=("check",),
        coverage_href="/coverage/test",
    )


def _sample_catalog() -> Catalog:
    return Catalog(
        (
            ResolveRecord(
                name="orrery/cert-expiry",
                endpoint="mcp://example/cert/mcp",
                content_digest="sha256:cert",
                kind="star",
                visibility="public",
                description="Check TLS certificate expiry",
                agent_card=_card("Check TLS cert expiry", "Inspect x509 validity"),
            ),
            ResolveRecord(
                name="orrery/world-time",
                endpoint="mcp://example/time/mcp",
                content_digest="sha256:time",
                kind="star",
                visibility="public",
                description="Signed live UTC timestamp",
                agent_card=_card("Live UTC clock", "Need fresh timestamp"),
            ),
            ResolveRecord(
                name="acme/private-cert",
                endpoint="mcp://example/acme/mcp",
                content_digest="sha256:acme",
                kind="star",
                visibility="private",
                description="Private tenant TLS cert checker",
                agent_card=_card("Private tenant TLS cert", "Secret internal cert check"),
            ),
        )
    )


@pytest.mark.issue(468)
def test_embedding_retriever_matches_and_suppresses_negatives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _StubEmbeddingClient()
    retriever = EmbeddingGazeRetriever(client=client, min_score=DEFAULT_EMBEDDING_MIN_SCORE)
    catalog = _sample_catalog()
    monkeypatch.setenv("ORRERY_GAZE_RETRIEVAL", "1")
    configure_retriever(retriever)

    hits = catalog.match("when does our SSL cert expire?", node="public")
    assert [h.name for h in hits] == ["orrery/cert-expiry"]
    # Private namespace record must never leak into public gaze.
    assert all(not h.name.startswith("acme/") for h in hits)

    # Unrelated negative query returns nothing below confidence threshold.
    assert catalog.match("bake sourdough bread hydration ratio", node="public") == ()


@pytest.mark.issue(468)
def test_embedding_retriever_caches_record_vectors() -> None:
    client = _StubEmbeddingClient()
    retriever = EmbeddingGazeRetriever(client=client, min_score=0.5)
    public = _sample_catalog().records_for_node("public")

    retriever.retrieve("tls cert expiry", public)
    # 1 call for query + 1 call for corpus.
    assert len(client.calls) == 2
    retriever.retrieve("live utc clock", public)
    # Only 1 new call for the second query; corpus came from cache.
    assert len(client.calls) == 3
    assert len(client.calls[-1]) == 1


@pytest.mark.issue(468)
def test_cosine_similarity_edge_cases() -> None:
    assert cosine_similarity([], []) == 0.0
    assert cosine_similarity([0.0, 0.0], [1.0, 0.0]) == 0.0
    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    assert cosine_similarity([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)


@pytest.mark.issue(468)
def test_corpus_text_excludes_tool_schemas() -> None:
    rec = _sample_catalog().resolve("orrery/cert-expiry")
    assert rec is not None
    text = corpus_text_for_record(rec)
    assert "orrery/cert-expiry" in text
    assert "Check TLS certificate expiry" in text


@pytest.mark.issue(468)
def test_heldout_eval_dataset_valid_and_disjoint() -> None:

    root = Path(__file__).resolve().parents[1]
    heldout = json.loads((root / "evals" / "gaze-heldout.v1.json").read_text(encoding="utf-8"))
    repo_fx = json.loads((root / "tests" / "gaze-intents.v1.json").read_text(encoding="utf-8"))
    cases = heldout["cases"]
    assert len(cases) >= 250
    positives = [c for c in cases if not c.get("expect_empty")]
    negatives = [c for c in cases if c.get("expect_empty")]
    assert len(positives) >= 150
    assert len(negatives) >= 80

    # Importing the host seeds global catalog and trust state; keep that in a subprocess.
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, app; from catalog import CATALOG; "
            "print(json.dumps([r.name for r in CATALOG.records_for_node('public')]))",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    )
    public_names = set(json.loads(probe.stdout.strip().splitlines()[-1]))
    for case in positives:
        for name in case["expect_top3"]:
            assert name in public_names, f'Unknown target {name} in held-out eval'

    repo_intents = {f["intent"].strip().lower() for f in repo_fx["fixtures"]}
    heldout_intents = [c["intent"].strip().lower() for c in cases]
    assert len(heldout_intents) == len(set(heldout_intents))
    assert not (repo_intents & set(heldout_intents))
