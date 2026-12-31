"""Optional namespaced gaze retrieval (ADR 0005 / #466 / #468).

Flag ``ORRERY_GAZE_RETRIEVAL=1`` enables retrieval on ``gaze_match``.
Default off. Candidates only — never a winner API.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Protocol

from .gaze import _tokens, is_reactive_record, price_band_for
from .models import ResolveRecord

RETRIEVAL_ENV = "ORRERY_GAZE_RETRIEVAL"
RETRIEVAL_BACKEND_ENV = "ORRERY_GAZE_RETRIEVAL_BACKEND"
EMBEDDING_BASE_URL_ENV = "ORRERY_EMBEDDING_BASE_URL"
EMBEDDING_MODEL_ENV = "ORRERY_EMBEDDING_MODEL"
EMBEDDING_API_KEY_ENV = "ORRERY_EMBEDDING_API_KEY"
EMBEDDING_MIN_SCORE_ENV = "ORRERY_GAZE_EMBEDDING_MIN_SCORE"

DEFAULT_EMBEDDING_BASE_URL = "http://127.0.0.1:11434/v1"
DEFAULT_EMBEDDING_MODEL = "nomic-embed-text"
DEFAULT_EMBEDDING_MIN_SCORE = 0.60


class GazeRetriever(Protocol):
    def retrieve(
        self, intent: str, records: tuple[ResolveRecord, ...]
    ) -> tuple[str, ...]:
        """Candidate names only. Empty is fine. Never a winner API."""


class EmbeddingClient(Protocol):
    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        """Return one dense float vector per input text, in order."""


_injected: GazeRetriever | None = None
_env_embedding_retriever: EmbeddingGazeRetriever | None = None


def retrieval_enabled() -> bool:
    """True only when ORRERY_GAZE_RETRIEVAL=1."""
    return os.environ.get(RETRIEVAL_ENV, "").strip() == "1"


def configure_retriever(retriever: GazeRetriever | None) -> None:
    """Tests inject a retriever; None restores the configured adapter."""
    global _injected, _env_embedding_retriever
    _injected = retriever
    if retriever is None:
        _env_embedding_retriever = None


def _configured_min_score() -> float:
    raw = os.environ.get(EMBEDDING_MIN_SCORE_ENV, "").strip()
    if not raw:
        return DEFAULT_EMBEDDING_MIN_SCORE
    try:
        return float(raw)
    except ValueError:
        return DEFAULT_EMBEDDING_MIN_SCORE


def active_retriever() -> GazeRetriever:
    """Injected retriever, env-configured embedding adapter, or lexical v1."""
    global _env_embedding_retriever
    if _injected is not None:
        return _injected
    backend = os.environ.get(RETRIEVAL_BACKEND_ENV, "").strip().lower()
    if backend == "embedding":
        if _env_embedding_retriever is None:
            _env_embedding_retriever = EmbeddingGazeRetriever(
                client=OpenAICompatibleEmbeddingClient.from_env(),
                min_score=_configured_min_score(),
            )
        return _env_embedding_retriever
    return LexicalGazeRetriever()


class LexicalGazeRetriever:
    """Re-admit in-node names when a blurb line or facet shares a token."""

    def retrieve(
        self, intent: str, records: tuple[ResolveRecord, ...]
    ) -> tuple[str, ...]:
        intent_tokens = set(_tokens(intent))
        if not intent_tokens:
            return ()
        names: list[str] = []
        for record in records:
            if intent_tokens & _index_tokens(record):
                names.append(record.name)
        return tuple(names)


def corpus_text_for_record(record: ResolveRecord) -> str:
    """Disclosure-safe text indexed for a record (ADR 0005 / #72 / #468).

    Indexes only the public gaze disclosure surface: name, kind, description,
    agent card summary / use_when / example_intents, and coarse facets. Never
    indexes tool schemas, live payloads, listing bytes, or wallet rows.
    """
    parts: list[str] = [f"{record.name} ({record.kind})"]
    desc = (record.resolved_description() or "").strip()
    if desc:
        parts.append(desc)
    card = record.agent_card
    if card is not None:
        if card.summary and card.summary.strip() != desc:
            parts.append(card.summary.strip())
        if card.use_when:
            parts.append("Use when: " + "; ".join(card.use_when))
        if card.example_intents:
            parts.append("Examples: " + "; ".join(card.example_intents))
    facets: list[str] = [price_band_for(record.price_per_call)]
    if record.oracle_ok:
        facets.append("oracle")
    if is_reactive_record(record):
        facets.append("reactive")
    parts.append("Facets: " + ", ".join(facets))
    return "\n".join(parts)


def _index_tokens(record: ResolveRecord) -> set[str]:
    """Tokens from summary / use_when / example_intents / coarse facets."""
    lines: list[str] = [record.kind, price_band_for(record.price_per_call)]
    if record.oracle_ok:
        lines.append("oracle")
    if is_reactive_record(record):
        lines.append("reactive")
    card = record.agent_card
    if card is not None:
        if card.summary:
            lines.append(card.summary)
        lines.extend(card.use_when)
        lines.extend(card.example_intents)
    tokens: set[str] = set()
    for line in lines:
        tokens.update(_tokens(line))
    return tokens


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity in [-1.0, 1.0]; returns 0.0 on empty or zero vectors."""
    if not a or len(a) != len(b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b, strict=True):
        dot += x * y
        norm_a += x * x
        norm_b += y * y
    denom = math.sqrt(norm_a) * math.sqrt(norm_b)
    if denom == 0.0:
        return 0.0
    return dot / denom


class OpenAICompatibleEmbeddingClient:
    """Vendor-agnostic HTTP client for OpenAI-compatible /v1/embeddings.

    Works with OpenAI, local Ollama (http://127.0.0.1:11434/v1), vLLM, or
    any OpenAI-compatible embeddings endpoint using only the Python stdlib.
    """

    def __init__(
        self,
        *,
        base_url: str = DEFAULT_EMBEDDING_BASE_URL,
        model: str = DEFAULT_EMBEDDING_MODEL,
        api_key: str | None = None,
        timeout_s: float = 30.0,
        batch_size: int = 64,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.timeout_s = timeout_s
        self.batch_size = max(1, batch_size)

    @classmethod
    def from_env(cls) -> OpenAICompatibleEmbeddingClient:
        return cls(
            base_url=os.environ.get(EMBEDDING_BASE_URL_ENV, DEFAULT_EMBEDDING_BASE_URL).strip()
            or DEFAULT_EMBEDDING_BASE_URL,
            model=os.environ.get(EMBEDDING_MODEL_ENV, DEFAULT_EMBEDDING_MODEL).strip()
            or DEFAULT_EMBEDDING_MODEL,
            api_key=os.environ.get(EMBEDDING_API_KEY_ENV, "").strip() or None,
        )

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        items = list(texts)
        if not items:
            return []
        vectors: list[list[float]] = []
        url = f"{self.base_url}/embeddings"
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        for start in range(0, len(items), self.batch_size):
            batch = items[start : start + self.batch_size]
            body = json.dumps({"model": self.model, "input": batch}).encode("utf-8")
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
            except urllib.error.URLError as exc:
                raise RuntimeError(f"Embedding request failed for {url}: {exc}") from exc
            data = payload.get("data")
            if not isinstance(data, list) or len(data) != len(batch):
                raise RuntimeError(
                    f"Unexpected embedding response from {url}: expected {len(batch)} vectors"
                )
            ordered = sorted(data, key=lambda row: int(row.get("index", 0)))
            for row in ordered:
                vec = row.get("embedding")
                if not isinstance(vec, list):
                    raise RuntimeError(f"Malformed embedding row from {url}")
                vectors.append([float(v) for v in vec])
        return vectors


class EmbeddingGazeRetriever:
    """Namespaced embedding GazeRetriever adapter (#468).

    - Scores only the records passed in (never cross-namespace).
    - Caches record vectors in memory keyed by (name, content_digest, text_hash).
    - Applies a cosine-similarity min_score confidence threshold so unrelated
      or negative intents return ().
    - Candidates only — never a winner API.
    """

    def __init__(
        self,
        client: EmbeddingClient,
        *,
        min_score: float = DEFAULT_EMBEDDING_MIN_SCORE,
        top_k: int | None = None,
    ) -> None:
        self._client = client
        self.min_score = min_score
        self.top_k = top_k
        self._cache: dict[tuple[str, str, str], tuple[float, ...]] = {}

    def _record_vectors(
        self, records: tuple[ResolveRecord, ...]
    ) -> list[tuple[ResolveRecord, tuple[float, ...]]]:
        missing_keys: list[tuple[str, str, str]] = []
        missing_texts: list[str] = []
        keys: list[tuple[str, str, str]] = []
        for record in records:
            text = corpus_text_for_record(record)
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
            key = (record.name, record.content_digest or "", digest)
            keys.append(key)
            if key not in self._cache:
                missing_keys.append(key)
                missing_texts.append(text)
        if missing_texts:
            embedded = self._client.embed(missing_texts)
            for key, vec in zip(missing_keys, embedded, strict=True):
                self._cache[key] = tuple(vec)
        return [(record, self._cache[key]) for record, key in zip(records, keys, strict=True)]

    def score(
        self,
        intent: str,
        records: tuple[ResolveRecord, ...],
        *,
        min_score: float | None = None,
    ) -> tuple[tuple[float, str], ...]:
        """Return (cosine_similarity, name) pairs clearing min_score."""
        query = (intent or "").strip()
        if not query or not records:
            return ()
        threshold = self.min_score if min_score is None else min_score
        query_vecs = self._client.embed([query])
        if not query_vecs:
            return ()
        query_vec = query_vecs[0]
        scored: list[tuple[float, str]] = []
        for record, rec_vec in self._record_vectors(records):
            sim = cosine_similarity(query_vec, rec_vec)
            if sim >= threshold:
                scored.append((sim, record.name))
        scored.sort(key=lambda item: (-item[0], item[1]))
        if self.top_k is not None:
            scored = scored[: self.top_k]
        return tuple(scored)

    def retrieve(
        self, intent: str, records: tuple[ResolveRecord, ...]
    ) -> tuple[str, ...]:
        """Candidate names clearing min_score, ranked by cosine similarity."""
        return tuple(name for _, name in self.score(intent, records))


class FixedRetriever:
    """Test double: always return these names (caller scopes the catalog)."""

    def __init__(self, names: tuple[str, ...]) -> None:
        self._names = names

    def retrieve(
        self, intent: str, records: tuple[ResolveRecord, ...]
    ) -> tuple[str, ...]:
        del intent, records
        return self._names
