"""Catalog.match and Catalog.search return the same results without discarded work."""

from __future__ import annotations

import pytest

import catalog.store as store_mod
from catalog.models import ResolveRecord
from catalog.retrieval import EmbeddingGazeRetriever, configure_retriever
from catalog.store import Catalog


class _StubEmbeddingClient:
    def embed(self, texts: list[str]) -> list[list[float]]:
        return [[float("invoice" in t.lower()), float("weather" in t.lower()), 0.5] for t in texts]


class _FixedRetriever:
    """A non-embedding retriever that appends extra candidates to lexical scores."""

    def __init__(self, names: tuple[str, ...]) -> None:
        self.names = names

    def retrieve(self, intent: str, pool: tuple[ResolveRecord, ...]) -> tuple[str, ...]:
        return self.names


def _records(count: int = 40) -> tuple[ResolveRecord, ...]:
    words = ("invoice", "weather", "calendar", "email")
    return tuple(
        ResolveRecord(
            name=f"pub{i % 4}/tool-{i:02d}",
            endpoint=f"https://example.com/{i}",
            content_digest=f"d{i}",
            description=f"A {words[i % 4]} helper number {i}",
        )
        for i in range(count)
    )


class _Counter:
    def __init__(self, real):
        self.real = real
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        return self.real(*args, **kwargs)


def _reference_search(catalog: Catalog, query: str, limit: int | None) -> tuple[str, ...]:
    """The previous behavior: build every matching hit, then slice to the cap."""
    from catalog.gaze import clamp_gaze_limit

    cap = clamp_gaze_limit(limit)
    q = query.strip().lower()
    pool = catalog.records_for_node(None)
    if not q:
        return tuple(r.name for r in pool[:cap])

    def matches(record: ResolveRecord) -> bool:
        if q in record.name.lower():
            return True
        if q in (record.resolved_description() or "").lower():
            return True
        card = record.agent_card
        return card is not None and q in card.searchable_text()

    return tuple(r.name for r in pool if matches(r))[:cap]


def test_embedding_match_does_not_score_lexically(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ORRERY_GAZE_RETRIEVAL", "1")
    retriever = EmbeddingGazeRetriever(client=_StubEmbeddingClient(), min_score=-1.0)
    configure_retriever(retriever)
    try:
        catalog = Catalog(_records())
        expected = catalog.match("invoice helper", limit=5)
        scorer = _Counter(store_mod.score_record)
        monkeypatch.setattr(store_mod, "score_record", scorer)
        hits = catalog.match("invoice helper", limit=5)
        assert hits == expected
        assert hits
        assert scorer.calls == 0
    finally:
        configure_retriever(None)


def test_lexical_match_still_scores_every_record(monkeypatch: pytest.MonkeyPatch) -> None:
    configure_retriever(None)
    monkeypatch.delenv("ORRERY_GAZE_RETRIEVAL", raising=False)
    catalog = Catalog(_records())
    scorer = _Counter(store_mod.score_record)
    monkeypatch.setattr(store_mod, "score_record", scorer)
    hits = catalog.match("invoice helper", limit=5)
    assert hits
    assert scorer.calls == len(catalog.records_for_node("public"))


def test_other_retriever_still_blends_with_lexical_scores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ORRERY_GAZE_RETRIEVAL", "1")
    records = _records()
    configure_retriever(_FixedRetriever((records[-1].name,)))
    try:
        catalog = Catalog(records)
        scorer = _Counter(store_mod.score_record)
        monkeypatch.setattr(store_mod, "score_record", scorer)
        names = [hit.name for hit in catalog.match("invoice helper", limit=40)]
        assert records[-1].name in names
        assert scorer.calls >= len(catalog.records_for_node("public"))
    finally:
        configure_retriever(None)


def test_search_stops_building_hits_at_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = Catalog(_records())
    builder = _Counter(store_mod.hit_from_record)
    monkeypatch.setattr(store_mod, "hit_from_record", builder)
    hits = catalog.search("helper", limit=3)
    assert len(hits) == 3
    assert builder.calls == 3


def test_search_matches_build_then_slice_order() -> None:
    catalog = Catalog(_records())
    for query in ("helper", "invoice", "tool-1", "nomatch", ""):
        for limit in (1, 3, 8, None):
            got = tuple(hit.name for hit in catalog.search(query, limit=limit))
            assert got == _reference_search(catalog, query, limit), (query, limit)
