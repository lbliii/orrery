"""Repeatable discovery eval harness: keyword vs embedding GazeRetriever (#468).

Usage:
    uv run python -m scripts.eval_gaze
    uv run python -m scripts.eval_gaze --mode keyword
    uv run python -m scripts.eval_gaze --mode both --sweep
    uv run python -m scripts.eval_gaze --json
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

import app as _app  # noqa: F401 - triggers default catalog seeding
from catalog import CATALOG
from catalog.retrieval import (
    DEFAULT_EMBEDDING_BASE_URL,
    DEFAULT_EMBEDDING_MIN_SCORE,
    DEFAULT_EMBEDDING_MODEL,
    EmbeddingGazeRetriever,
    OpenAICompatibleEmbeddingClient,
    cosine_similarity,
)

DEFAULT_DATASET = Path(__file__).resolve().parents[1] / "evals" / "gaze-heldout.v1.json"


def _evaluate_rankings(
    cases: list[dict[str, Any]],
    ranked_names_by_idx: list[list[str]],
) -> dict[str, Any]:
    positives = 0
    negatives = 0
    hit_at_1 = 0
    hit_at_3 = 0
    hit_at_5 = 0
    mrr_sum = 0.0
    false_hits = 0
    false_hit_total_results = 0
    missed_examples: list[dict[str, Any]] = []
    false_hit_examples: list[dict[str, Any]] = []

    for case, names in zip(cases, ranked_names_by_idx, strict=True):
        if case.get("expect_empty"):
            negatives += 1
            if names:
                false_hits += 1
                false_hit_total_results += len(names)
                if len(false_hit_examples) < 10:
                    false_hit_examples.append(
                        {"intent": case["intent"], "top3": names[:3], "count": len(names)}
                    )
        else:
            positives += 1
            expected = set(case["expect_top3"])
            if any(n in expected for n in names[:1]):
                hit_at_1 += 1
            if any(n in expected for n in names[:3]):
                hit_at_3 += 1
            else:
                if len(missed_examples) < 10:
                    missed_examples.append(
                        {
                            "intent": case["intent"],
                            "expected": sorted(expected),
                            "got_top3": names[:3],
                        }
                    )
            if any(n in expected for n in names[:5]):
                hit_at_5 += 1
            for rank, name in enumerate(names, start=1):
                if name in expected:
                    mrr_sum += 1.0 / rank
                    break

    return {
        "positives": positives,
        "negatives": negatives,
        "recall_at_1": hit_at_1 / positives if positives else 0.0,
        "recall_at_3": hit_at_3 / positives if positives else 0.0,
        "recall_at_5": hit_at_5 / positives if positives else 0.0,
        "hit_at_3_count": hit_at_3,
        "mrr": mrr_sum / positives if positives else 0.0,
        "false_hit_count": false_hits,
        "false_hit_rate": false_hits / negatives if negatives else 0.0,
        "avg_hits_per_false_hit": (false_hit_total_results / false_hits) if false_hits else 0.0,
        "missed_examples": missed_examples,
        "false_hit_examples": false_hit_examples,
    }


def eval_keyword(cases: list[dict[str, Any]], *, node: str = "public") -> dict[str, Any]:
    prev = os.environ.get("ORRERY_GAZE_RETRIEVAL")
    os.environ["ORRERY_GAZE_RETRIEVAL"] = "0"
    try:
        rankings = [[h.name for h in CATALOG.match(case["intent"], node=node)] for case in cases]
    finally:
        if prev is None:
            os.environ.pop("ORRERY_GAZE_RETRIEVAL", None)
        else:
            os.environ["ORRERY_GAZE_RETRIEVAL"] = prev
    return _evaluate_rankings(cases, rankings)


def eval_embedding(
    cases: list[dict[str, Any]],
    *,
    base_url: str,
    model: str,
    api_key: str | None,
    min_score: float,
    sweep_thresholds: list[float] | None = None,
    node: str = "public",
) -> dict[str, Any]:
    pool = CATALOG.records_for_node(node)
    client = OpenAICompatibleEmbeddingClient(
        base_url=base_url,
        model=model,
        api_key=api_key,
    )
    retriever = EmbeddingGazeRetriever(client=client, min_score=0.0)
    record_vecs = retriever._record_vectors(pool)
    intents = [case["intent"] for case in cases]
    query_vecs = client.embed(intents)

    all_scores: list[list[tuple[float, str]]] = []
    for qv in query_vecs:
        scored = [(cosine_similarity(qv, rv), rec.name) for rec, rv in record_vecs]
        scored.sort(key=lambda item: (-item[0], item[1]))
        all_scores.append(scored)

    def _at(threshold: float) -> dict[str, Any]:
        rankings = [[name for sim, name in scored if sim >= threshold] for scored in all_scores]
        res = _evaluate_rankings(cases, rankings)
        res["min_score"] = threshold
        return res

    result = _at(min_score)
    result["model"] = model
    result["base_url"] = base_url
    if sweep_thresholds:
        result["sweep"] = [
            {
                "min_score": t,
                "recall_at_1": round(r["recall_at_1"], 4),
                "recall_at_3": round(r["recall_at_3"], 4),
                "false_hit_rate": round(r["false_hit_rate"], 4),
                "false_hit_count": r["false_hit_count"],
                "mrr": round(r["mrr"], 4),
            }
            for t in sweep_thresholds
            for r in (_at(t),)
        ]
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate Orrery gaze discovery")
    parser.add_argument("--dataset", type=Path, default=DEFAULT_DATASET)
    parser.add_argument("--mode", choices=["keyword", "embedding", "both"], default="both")
    parser.add_argument(
        "--base-url",
        default=os.environ.get("ORRERY_EMBEDDING_BASE_URL", DEFAULT_EMBEDDING_BASE_URL),
    )
    parser.add_argument(
        "--model",
        default=os.environ.get("ORRERY_EMBEDDING_MODEL", DEFAULT_EMBEDDING_MODEL),
    )
    parser.add_argument("--api-key", default=os.environ.get("ORRERY_EMBEDDING_API_KEY") or None)
    parser.add_argument("--min-score", type=float, default=DEFAULT_EMBEDDING_MIN_SCORE)
    parser.add_argument("--sweep", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    args = parser.parse_args()

    data = json.loads(args.dataset.read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = data["cases"]
    pool = CATALOG.records_for_node("public")

    report: dict[str, Any] = {
        "dataset": str(args.dataset),
        "catalog_public_entries": len(pool),
        "total_cases": len(cases),
        "positives": sum(1 for c in cases if not c.get("expect_empty")),
        "negatives": sum(1 for c in cases if c.get("expect_empty")),
    }
    if args.mode in ("keyword", "both"):
        report["keyword"] = eval_keyword(cases)
    if args.mode in ("embedding", "both"):
        sweep = [0.45, 0.50, 0.55, 0.58, 0.60, 0.62, 0.65, 0.68, 0.70] if args.sweep else None
        report["embedding"] = eval_embedding(
            cases,
            base_url=args.base_url,
            model=args.model,
            api_key=args.api_key,
            min_score=args.min_score,
            sweep_thresholds=sweep,
        )

    if args.as_json:
        print(json.dumps(report, indent=2))
        return

    print(
        f"Dataset: {args.dataset.name} "
        f"({report['total_cases']} cases: {report['positives']} positive, "
        f"{report['negatives']} negative; {report['catalog_public_entries']} public entries)"
    )
    for label in ("keyword", "embedding"):
        if label not in report:
            continue
        r = report[label]
        extra = (
            f" [model={r['model']}, min_score={r['min_score']:.2f}]"
            if label == "embedding"
            else ""
        )
        print(
            f"\n[{label.upper()}]{extra}\n"
            f"  recall@1:       {r['recall_at_1']*100:5.1f}%\n"
            f"  recall@3:       {r['recall_at_3']*100:5.1f}% ({r['hit_at_3_count']}/{r['positives']})\n"
            f"  recall@5:       {r['recall_at_5']*100:5.1f}%\n"
            f"  MRR:            {r['mrr']:.4f}\n"
            f"  false-hit rate: {r['false_hit_rate']*100:5.1f}% ({r['false_hit_count']}/{r['negatives']})"
        )
        if r.get("sweep"):
            print("  threshold sweep:")
            for row in r["sweep"]:
                print(
                    f"    min_score={row['min_score']:.2f}  "
                    f"recall@3={row['recall_at_3']*100:5.1f}%  "
                    f"false-hit={row['false_hit_rate']*100:5.1f}% ({row['false_hit_count']}/{r['negatives']})  "
                    f"MRR={row['mrr']:.4f}"
                )


if __name__ == "__main__":
    main()
