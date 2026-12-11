# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0

"""Offline threshold & disambiguation-delta calibrator for CXAS Vector Steering.

Runs in milliseconds using `numpy` on `symmetric_embeddings.json` (zero cloud
API calls required for Leave-One-Out calibration; optional held-out + OOD JSONL
evaluation also supported) to find the Pareto-optimal `(similarity_threshold,
disambiguation_delta)` pair for a specific intent corpus.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from config_loader import (  # noqa: E402
    load_vector_steering_config,
    resolve_safe_path,
)

DEFAULT_THRESHOLDS: tuple[float, ...] = (
    0.66,
    0.68,
    0.70,
    0.72,
    0.75,
    0.78,
    0.80,
    0.82,
    0.85,
)
DEFAULT_DELTAS: tuple[float, ...] = (
    0.03,
    0.04,
    0.05,
    0.06,
    0.08,
    0.10,
    0.12,
    0.14,
)


def load_embeddings_matrix(
    jsonl_path: str,
) -> tuple[list[str], np.ndarray]:
    """Loads `(intent_labels, l2_normalized_matrix)` from a Vertex AI JSONL file."""
    resolved = resolve_safe_path(jsonl_path)
    intents: list[str] = []
    vectors: list[list[float]] = []

    with open(resolved, encoding="utf-8") as handle:
        for line in handle:
            raw = line.strip()
            if not raw:
                continue
            rec = json.loads(raw)
            rec_id = str(rec.get("id") or "")
            intent = (
                rec_id.split(":::", maxsplit=1)[0].strip()
                if ":::" in rec_id
                else ""
            )
            if not intent:
                intent = str(rec.get("intent") or "unknown").strip()
            emb = rec.get("embedding")
            if not isinstance(emb, list) or not emb:
                continue
            intents.append(intent)
            vectors.append([float(v) for v in emb])

    if not vectors:
        raise ValueError(f"No valid embeddings found in {resolved}")

    mat = np.asarray(vectors, dtype=np.float32)
    norms = np.linalg.norm(mat, axis=1, keepdims=True)
    norms = np.where(norms > 0.0, norms, 1.0)
    mat = mat / norms
    return intents, mat


def compute_top_intent_pairs(
    index_intents: list[str],
    index_matrix: np.ndarray,
    *,
    query_intents: list[str] | None = None,
    query_matrix: np.ndarray | None = None,
    leave_one_out: bool = True,
    top_k_neighbors: int = 25,
) -> list[dict[str, Any]]:
    """Computes Top-2 distinct intent cosine scores per query vector."""
    if query_matrix is None or query_intents is None:
        query_matrix = index_matrix
        query_intents = index_intents
        leave_one_out = True

    sims = query_matrix @ index_matrix.T
    if leave_one_out and sims.shape[0] == sims.shape[1]:
        np.fill_diagonal(sims, -1.0)

    n_index = len(index_intents)
    top_k = min(max(1, int(top_k_neighbors)), n_index)
    results: list[dict[str, Any]] = []

    for row_idx in range(sims.shape[0]):
        row = sims[row_idx]
        if top_k < n_index:
            part_idx = np.argpartition(row, -top_k)[-top_k:]
            ordered_idx = part_idx[np.argsort(row[part_idx])[::-1]]
        else:
            ordered_idx = np.argsort(row)[::-1]

        top_intents: list[tuple[str, float]] = []
        seen: set[str] = set()
        for col in ordered_idx:
            score = float(row[col])
            if score < 0.0:
                continue
            cand = index_intents[int(col)]
            if cand not in seen:
                seen.add(cand)
                top_intents.append((cand, score))
                if len(top_intents) >= 3:
                    break

        top1_intent, top1_score = (
            top_intents[0] if len(top_intents) >= 1 else ("unknown", 0.0)
        )
        top2_intent, top2_score = (
            top_intents[1] if len(top_intents) >= 2 else ("", 0.0)
        )
        results.append(
            {
                "expected": query_intents[row_idx],
                "top1_intent": top1_intent,
                "top1_score": round(top1_score, 4),
                "top2_intent": top2_intent,
                "top2_score": round(top2_score, 4),
                "delta": round(top1_score - top2_score, 4),
                "top3_intents": [t[0] for t in top_intents],
            }
        )
    return results


def evaluate_threshold_pair(
    scored_rows: list[dict[str, Any]],
    *,
    similarity_threshold: float,
    disambiguation_delta: float,
    secondary_floor_offset: float = 0.15,
) -> dict[str, Any]:
    """Simulates Vector Steering gating across all scored queries."""
    in_domain = [
        r for r in scored_rows if r["expected"] not in ("", "unknown", "ood")
    ]
    ood_rows = [
        r for r in scored_rows if r["expected"] in ("", "unknown", "ood")
    ]

    fast_correct = 0
    fast_wrong = 0
    disambig_contains_true = 0
    disambig_total = 0
    no_match_in_domain = 0
    ood_no_match = 0
    ood_not_fast_routed = 0

    second_floor = max(0.0, similarity_threshold - secondary_floor_offset)

    for row in in_domain:
        s1 = row["top1_score"]
        s2 = row["top2_score"]
        diff = row["delta"]
        is_match = s1 >= similarity_threshold
        is_tie = (
            is_match
            and bool(row["top2_intent"])
            and (diff < disambiguation_delta and s2 >= second_floor)
        )

        if is_match and not is_tie:
            if row["top1_intent"] == row["expected"]:
                fast_correct += 1
            else:
                fast_wrong += 1
        elif is_tie:
            disambig_total += 1
            if row["expected"] in row["top3_intents"]:
                disambig_contains_true += 1
        else:
            no_match_in_domain += 1

    for row in ood_rows:
        s1 = row["top1_score"]
        s2 = row["top2_score"]
        diff = row["delta"]
        is_match = s1 >= similarity_threshold
        is_tie = (
            is_match
            and bool(row["top2_intent"])
            and (diff < disambiguation_delta and s2 >= second_floor)
        )
        if not is_match:
            ood_no_match += 1
        if (not is_match) or is_tie:
            ood_not_fast_routed += 1

    total_in = max(1, len(in_domain))
    total_fast = fast_correct + fast_wrong
    ood_no_match_pct = (
        round(100.0 * ood_no_match / len(ood_rows), 1) if ood_rows else None
    )
    ood_not_fast_routed_pct = (
        round(100.0 * ood_not_fast_routed / len(ood_rows), 1)
        if ood_rows
        else None
    )
    return {
        "similarity_threshold": similarity_threshold,
        "disambiguation_delta": disambiguation_delta,
        "fast_route_pct": round(100.0 * total_fast / total_in, 1),
        "fast_route_precision_pct": round(
            100.0 * fast_correct / max(1, total_fast), 2
        )
        if total_fast > 0
        else 100.0,
        "false_route_pct": round(100.0 * fast_wrong / total_in, 2),
        "disambiguation_pct": round(100.0 * disambig_total / total_in, 1),
        "disambiguation_top3_recall_pct": round(
            100.0 * disambig_contains_true / max(1, disambig_total), 1
        )
        if disambig_total > 0
        else 100.0,
        "no_match_in_domain_pct": round(
            100.0 * no_match_in_domain / total_in, 1
        ),
        "ood_rejection_pct": ood_no_match_pct,
        "ood_no_match_pct": ood_no_match_pct,
        "ood_not_fast_routed_pct": ood_not_fast_routed_pct,
    }


def calibrate_thresholds(
    embeddings_jsonl: str,
    *,
    eval_embeddings_jsonl: str | None = None,
    max_false_route_pct: float = 1.0,
    min_ood_rejection_pct: float = 95.0,
    top_k_neighbors: int = 25,
    thresholds: tuple[float, ...] = DEFAULT_THRESHOLDS,
    deltas: tuple[float, ...] = DEFAULT_DELTAS,
) -> dict[str, Any]:
    """Sweeps `(similarity_threshold, disambiguation_delta)` and selects Pareto optimum."""
    index_intents, index_matrix = load_embeddings_matrix(embeddings_jsonl)
    query_intents: list[str] | None = None
    query_matrix: np.ndarray | None = None
    mode = "leave_one_out"

    if eval_embeddings_jsonl:
        query_intents, query_matrix = load_embeddings_matrix(
            eval_embeddings_jsonl
        )
        mode = "held_out"

    scored = compute_top_intent_pairs(
        index_intents,
        index_matrix,
        query_intents=query_intents,
        query_matrix=query_matrix,
        leave_one_out=(mode == "leave_one_out"),
        top_k_neighbors=top_k_neighbors,
    )

    grid: list[dict[str, Any]] = []
    for sim_t in thresholds:
        for delta_t in deltas:
            grid.append(
                evaluate_threshold_pair(
                    scored,
                    similarity_threshold=sim_t,
                    disambiguation_delta=delta_t,
                )
            )

    eligible = [
        g
        for g in grid
        if g["false_route_pct"] <= max_false_route_pct
        and (
            g["ood_no_match_pct"] is None
            or g["ood_no_match_pct"] >= min_ood_rejection_pct
        )
    ]
    ranked = sorted(
        eligible or grid,
        key=lambda g: (
            -g["fast_route_pct"],
            g["false_route_pct"],
            g["no_match_in_domain_pct"],
            -g["similarity_threshold"],
            -g["disambiguation_delta"],
        ),
    )

    # Identify top confusable sibling intent pairs (smallest positive deltas)
    pair_counter: Counter[tuple[str, str]] = Counter()
    for row in scored:
        if (
            row["expected"] not in ("", "unknown", "ood")
            and row["top2_intent"]
            and row["delta"] < 0.08
        ):
            pair = tuple(sorted((row["top1_intent"], row["top2_intent"])))
            pair_counter[(pair[0], pair[1])] += 1

    has_ood = ranked[0]["ood_no_match_pct"] is not None
    warnings: list[str] = []
    if not has_ood:
        warnings.append(
            "No out-of-domain (OOD) queries supplied. Leave-One-Out scoring "
            "can be optimistic; validate with held-out + OOD queries via "
            "--eval-embeddings before lowering similarity_threshold below 0.72."
        )

    return {
        "mode": mode,
        "top_k_neighbors": top_k_neighbors,
        "indexed_vectors": len(index_intents),
        "distinct_intents": len(set(index_intents)),
        "evaluated_queries": len(scored),
        "recommended": ranked[0],
        "top_candidates": ranked[:5],
        "warnings": warnings,
        "top_confusable_pairs": [
            {"pair": list(pair), "close_tie_count": count}
            for pair, count in pair_counter.most_common(10)
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Calibrate optimal Vector Steering similarity_threshold & disambiguation_delta."
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Optional path to vector_steering.yaml (reads top_k_neighbors)",
    )
    parser.add_argument(
        "--embeddings",
        required=True,
        help="Path to indexed symmetric_embeddings.json JSONL file",
    )
    parser.add_argument(
        "--eval-embeddings",
        default=None,
        help="Optional held-out + OOD embeddings JSONL (defaults to Leave-One-Out on index)",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=None,
        help="Number of nearest neighbors retrieved (defaults to config top_k_neighbors or 25)",
    )
    parser.add_argument(
        "--max-false-route-pct",
        type=float,
        default=1.0,
        help="Maximum tolerated fast-route false-positive rate %% (default: 1.0)",
    )
    parser.add_argument(
        "--min-ood-rejection-pct",
        type=float,
        default=95.0,
        help="Minimum OOD rejection %% when OOD queries are supplied (default: 95.0)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit full JSON calibration report to stdout",
    )
    args = parser.parse_args()

    top_k = args.top_k
    if top_k is None:
        if args.config:
            top_k = load_vector_steering_config(args.config).top_k_neighbors
        else:
            top_k = 25

    report = calibrate_thresholds(
        args.embeddings,
        eval_embeddings_jsonl=args.eval_embeddings,
        max_false_route_pct=args.max_false_route_pct,
        min_ood_rejection_pct=args.min_ood_rejection_pct,
        top_k_neighbors=top_k,
    )

    if args.json:
        print(json.dumps(report, indent=2))
        return 0

    rec = report["recommended"]
    print(
        f"=== Vector Steering Threshold Calibration ({report['mode']}) ===\n"
        f"  Indexed Vectors   : {report['indexed_vectors']} "
        f"({report['distinct_intents']} intents, top_k={report['top_k_neighbors']})\n"
        f"  Evaluated Queries : {report['evaluated_queries']}\n"
        f"  Recommended Config:\n"
        f"    thresholds:\n"
        f"      similarity_threshold: {rec['similarity_threshold']}\n"
        f"      disambiguation_delta: {rec['disambiguation_delta']}\n"
        f"  Expected Metrics:\n"
        f"    0-LLM Fast-Route Rate : {rec['fast_route_pct']}%\n"
        f"    Fast-Route Precision  : {rec['fast_route_precision_pct']}%\n"
        f"    False-Route Rate      : {rec['false_route_pct']}%\n"
        f"    Disambiguation Rate   : {rec['disambiguation_pct']}% "
        f"(Top-3 recall: {rec['disambiguation_top3_recall_pct']}%)\n"
        f"    In-Domain NO_MATCH    : {rec['no_match_in_domain_pct']}%"
    )
    if rec["ood_no_match_pct"] is not None:
        print(
            f"    OOD NO_MATCH Rate     : {rec['ood_no_match_pct']}% "
            f"(not fast-routed: {rec['ood_not_fast_routed_pct']}%)"
        )
    for warn in report.get("warnings") or []:
        print(f"  [WARNING] {warn}")
    if report["top_confusable_pairs"]:
        print("\nTop Confusable Sibling Pairs (tight cosine delta < 0.08):")
        for item in report["top_confusable_pairs"][:5]:
            print(
                f"  - {item['pair'][0]} <-> {item['pair'][1]} "
                f"({item['close_tie_count']} close ties)"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main())
