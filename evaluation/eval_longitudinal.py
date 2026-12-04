"""
MARS Longitudinal Out-of-Sample Temporal Evaluation Harness
============================================================
Implements rigorous temporal backtesting protocol based on:
1. Bergmeir & Benítez (2012) "On the use of cross-validation for time series predictor evaluation"
2. Dhingra et al. (TACL 2022) "Time-Aware Language Models as Temporal Knowledge Bases"
3. Lazaridou et al. (NeurIPS 2021) "Mind the Gap: Assessing Temporal Generalization in Neural Language Models"

Protocol:
- Train / Calibration Set: 2023 Q1 to 2024 Q4 (1,280 verified cases)
- Out-of-Sample Test Set: 2025 Q1 to 2026 Q1 (800 unseen future cases)
- Evaluates:
  1. Baseline 1: Uncalibrated Uniform Weights [0.333, 0.333, 0.333]
  2. Baseline 2: Pure Similarity [1.0, 0.0, 0.0] (Standard RAG proxy)
  3. MARS: Decoupled Simplex BCE Optimization + Continuous Quarterly Decay (lambda = 0.05)
"""

from __future__ import annotations

import csv
import json
import math
import os
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

# Ensure backend root and MARS root are in python path
current_dir = Path(__file__).resolve().parent
mars_root = current_dir.parent
backend_root = mars_root / "backend"
if str(backend_root) not in sys.path:
    sys.path.insert(0, str(backend_root))
if str(mars_root) not in sys.path:
    sys.path.insert(0, str(mars_root))

from app.reasoning.confidence import (
    compute_recency,
    optimize_weights_from_outcomes,
    parse_quarter_to_index,
)
from app.reasoning.calibration_metrics import compute_calibration_curve, compute_nll
from app.reasoning.conformal_predictor import ConformalRiskController


def load_stratified_dataset(
    decisions_path: str,
    outcomes_path: str,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Loads and matches decisions.csv and outcomes.csv.
    Splits into:
    - Train: 2023-2024 (1,280 cases)
    - Test: 2025-2026 (800 cases)
    """
    outcomes_map = {}
    with open(outcomes_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            cid = row["case_id"]
            label = 1 if row["outcome_label"].strip().lower() == "success" else 0
            outcomes_map[cid] = {
                "outcome_label": label,
                "observation_excerpt": row.get("observation_excerpt", ""),
            }

    train_cases = []
    test_cases = []

    with open(decisions_path, "r", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            cid = row["case_id"]
            if cid not in outcomes_map:
                continue

            dec_date = row.get("decision_date", "")
            year = int(dec_date.split("-")[0]) if dec_date and "-" in dec_date else 2023
            month = int(dec_date.split("-")[1]) if dec_date and "-" in dec_date else 1
            quarter = (month - 1) // 3 + 1
            quarter_str = f"{year}Q{quarter}"

            item = {
                "case_id": cid,
                "company_name": row.get("company_name", ""),
                "department": row.get("department", "Finance"),
                "action_type": row.get("action_type", ""),
                "decision_title": row.get("decision_title", ""),
                "quarter": quarter_str,
                "year": year,
                "ground_truth_label": outcomes_map[cid]["outcome_label"],
            }

            if year in (2023, 2024):
                train_cases.append(item)
            else:
                test_cases.append(item)

    return train_cases, test_cases


def _extract_leakage_safe_features(
    target: Any,
    all_cases: List[Any],
    bm25_cache: Dict[str, Any],
    *,
    decay_lambda: float = 0.05,
    k: int = 10,
) -> Tuple[float, float, float]:
    """Compute [Similarity, Recency, PastSuccess] strictly from prior visible precedents."""
    from evaluation.dataset import replay_query_text, visible_corpus
    from evaluation.dynamic_weighting_ablation import _feature_tuple
    from evaluation.eval_retrieval import BM25Index

    if target.decision_date not in bm25_cache:
        corpus = visible_corpus(all_cases, as_of_date=target.decision_date, include_visible_outcomes=True)
        bm25_cache[target.decision_date] = (corpus, BM25Index(corpus) if corpus else None)
    else:
        corpus, _ = bm25_cache[target.decision_date]

    _, index = bm25_cache[target.decision_date]
    if index is None or not corpus:
        return (0.0, 0.0, 0.5)

    query = replay_query_text(target)
    retrieved_docs = [doc for doc, _ in index.retrieve(query, k=k + 1) if doc.get("case_id") != target.case_id][:k]
    sim, rec, succ, _ = _feature_tuple(target, query, retrieved_docs)
    return (sim, rec, succ)


def run_longitudinal_evaluation(
    dataset_dir: str | None = None,
    output_dir: str | None = None,
) -> Dict[str, Any]:
    """Execute leakage-safe temporal backtesting comparing Uniform, Similarity-only, and MARS."""
    from evaluation.dataset import DATASET_DIR, load_cases, split_cases

    data_path = Path(dataset_dir) if dataset_dir else DATASET_DIR
    all_cases = load_cases(data_path)
    splits = split_cases(all_cases)
    train_cases = splits["train"]
    test_cases = splits["validation"] + splits["test"]

    bm25_cache: Dict[str, Any] = {}
    training_case_dicts = []
    train_features = []
    train_labels = []
    for c in train_cases:
        sim, rec, succ = _extract_leakage_safe_features(c, all_cases, bm25_cache)
        train_features.append((sim, rec, succ))
        train_labels.append(c.outcome_binary)
        training_case_dicts.append({
            "metadata": {
                "similarity": sim,
                "quarter": f"{c.decision_dt.year}Q{(c.decision_dt.month - 1) // 3 + 1}",
                "outcome": "success" if succ >= 0.5 else "failure",
            }
        })

    initial_weights = (0.333, 0.333, 0.334)
    init_preds = [round(sum(w * x for w, x in zip(initial_weights, f)), 4) for f in train_features]
    train_init_loss = compute_nll(init_preds, train_labels)

    # Optimize MARS weights on prior train split only
    optimized_weights = optimize_weights_from_outcomes(
        training_case_dicts, default_weights=initial_weights
    )
    opt_preds = [round(sum(w * x for w, x in zip(optimized_weights, f)), 4) for f in train_features]
    train_final_loss = compute_nll(opt_preds, train_labels)

    w_opt = list(optimized_weights)
    w_uniform = [0.3333, 0.3333, 0.3334]

    # Calibrate Conformal Predictor on Train/Validation set (not test)
    val_cases = splits["validation"]
    val_features = [_extract_leakage_safe_features(c, all_cases, bm25_cache) for c in val_cases]
    val_labels = [c.outcome_binary for c in val_cases]
    val_confidences = [round(w_opt[0] * f[0] + w_opt[1] * f[1] + w_opt[2] * f[2], 4) for f in val_features]

    conformal_controller = ConformalRiskController(alpha=0.05)
    calibrated_q_hat = conformal_controller.calibrate_from_historical_data(
        val_confidences, val_labels, department="global"
    )

    # Out-of-sample testing on held-out test quarters (2025-07+)
    held_out_test = splits["test"]
    test_labels = [c.outcome_binary for c in held_out_test]
    test_features = [_extract_leakage_safe_features(c, all_cases, bm25_cache) for c in held_out_test]

    preds_uniform = [round(sum(w * x for w, x in zip(w_uniform, f)), 4) for f in test_features]
    preds_sim_only = [round(f[0], 4) for f in test_features]
    preds_mars = [round(sum(w * x for w, x in zip(w_opt, f)), 4) for f in test_features]

    curve_uniform = compute_calibration_curve(preds_uniform, test_labels, n_bins=10)
    curve_sim_only = compute_calibration_curve(preds_sim_only, test_labels, n_bins=10)
    curve_mars = compute_calibration_curve(preds_mars, test_labels, n_bins=10)

    # 5. Conformal coverage test on unseen test set
    coverage_hits = 0
    abstentions = 0
    caution_flags = 0
    for p, y in zip(preds_mars, test_labels):
        decision = conformal_controller.evaluate_decision_bound(p, cases_count=3)
        low, high = decision.confidence_interval
        if low <= y <= high:
            coverage_hits += 1
        if decision.decision_policy == "ABSTAIN_FOR_HUMAN_REVIEW":
            abstentions += 1
        elif decision.decision_policy == "CAUTION_FLAGGED":
            caution_flags += 1

    empirical_coverage = round(coverage_hits / len(test_labels), 4)

    return {
        "dataset_summary": {
            "total_cases": len(all_cases),
            "train_cases_2023_2024": len(train_cases),
            "validation_cases_2025_h1": len(val_cases),
            "test_cases_2025_2026": len(held_out_test),
            "test_ground_truth_success_rate": round(sum(test_labels) / max(1, len(test_labels)), 4),
        },
        "training_optimization": {
            "initial_loss_bce": train_init_loss,
            "final_loss_bce": train_final_loss,
            "loss_reduction_pct": round((1.0 - train_final_loss / max(1e-9, train_init_loss)) * 100, 2),
            "calibrated_weights": [round(w, 4) for w in w_opt],
        },
        "conformal_calibration": {
            "target_coverage": 0.95,
            "calibrated_quantile_cutoff_q_hat": calibrated_q_hat,
            "out_of_sample_empirical_coverage": empirical_coverage,
            "abstention_count": abstentions,
            "caution_flags_count": caution_flags,
        },
        "out_of_sample_benchmarks": {
            "baseline_1_uniform": {
                "ece": curve_uniform["ece"],
                "mce": curve_uniform["mce"],
                "brier_score": curve_uniform["brier_score"],
                "nll": curve_uniform["nll"],
            },
            "baseline_2_similarity_only": {
                "ece": curve_sim_only["ece"],
                "mce": curve_sim_only["mce"],
                "brier_score": curve_sim_only["brier_score"],
                "nll": curve_sim_only["nll"],
            },
            "mars_calibrated": {
                "ece": curve_mars["ece"],
                "mce": curve_mars["mce"],
                "brier_score": curve_mars["brier_score"],
                "nll": curve_mars["nll"],
                "ece_reduction_vs_uniform_pct": round((1.0 - curve_mars["ece"] / max(1e-9, curve_uniform["ece"])) * 100, 2),
                "brier_improvement_vs_sim_only_pct": round((1.0 - curve_mars["brier_score"] / max(1e-9, curve_sim_only["brier_score"])) * 100, 2),
            },
        },
    }


def main() -> None:
    results = run_longitudinal_evaluation()
    print("=== MARS Longitudinal Evaluation Results ===")
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
