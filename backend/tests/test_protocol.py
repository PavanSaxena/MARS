"""Protocol-level tests for the leakage-safe evaluation layer."""

from __future__ import annotations

import os
import sys
from pathlib import Path

# Add backend and MARS root
current_dir = Path(__file__).resolve().parent
backend_root = current_dir.parent
mars_root = backend_root.parent
if str(backend_root) not in sys.path:
    sys.path.insert(0, str(backend_root))
if str(mars_root) not in sys.path:
    sys.path.insert(0, str(mars_root))

from evaluation.dataset import load_cases, split_cases, visible_corpus
from evaluation.eval_replay import build_replay_cases
from evaluation.eval_retrieval import run_retrieval_evaluation


def test_visible_corpus_excludes_target_and_future_decisions():
    cases = load_cases()
    target = split_cases(cases)["test"][0]
    corpus = visible_corpus(cases, as_of_date=target.decision_date, target_case_id=target.case_id)
    assert target.case_id not in {row["case_id"] for row in corpus}
    assert all(row["decision_date"] < target.decision_date for row in corpus)


def test_visible_corpus_hides_future_outcomes():
    cases = load_cases()
    target = split_cases(cases)["validation"][0]
    corpus = visible_corpus(cases, as_of_date=target.decision_date, target_case_id=target.case_id)
    assert all(
        row["outcome_visible"] or row["outcome_label"] == "unknown"
        for row in corpus
    )
    assert all(
        (not row["outcome_visible"]) or row["observation_date"] <= target.decision_date
        for row in corpus
    )


def test_retrieval_smoke_has_no_leakage():
    result = run_retrieval_evaluation(split_name="validation", max_queries=5)
    assert result["queries_evaluated"] == 5
    assert result["leakage_violations"] == []


def test_replay_packet_smoke_has_no_leakage():
    packet = build_replay_cases(split_name="validation", max_cases=5, k=3)
    assert packet["cases"] == 5
    assert packet["leakage_violations"] == []
    for case in packet["replay_cases"]:
        for system in ["naive_bm25_rag", "hybrid_rag_optional_dense"]:
            ids = {doc["case_id"] for doc in case["systems"][system]["retrieved_cases"]}
            assert case["case_id"] not in ids


def test_eval_retrieval_strict_temporal_and_bounded_ndcg():
    import numpy as np
    from evaluation.eval_retrieval import BM25Retriever, MARSHybridRetriever, NaiveDenseRetriever, compute_ndcg_at_k

    corpus = [
        {
            "case_id": "C-PAST",
            "decision_date": "2024-01-01",
            "department": "Finance",
            "action_type": "expand",
            "decision_title": "Liquidity allocation",
            "decision_description": "Treasury hedging strategy",
            "decision_rationale": "Yield optimization",
            "cross_dept_impact": "Operations",
        },
        {
            "case_id": "C-SAME",
            "decision_date": "2025-01-30",
            "department": "Finance",
            "action_type": "expand",
            "decision_title": "Liquidity allocation sibling",
            "decision_description": "Treasury hedging strategy",
            "decision_rationale": "Yield optimization",
            "cross_dept_impact": "Operations",
        },
        {
            "case_id": "C-TARGET",
            "decision_date": "2025-01-30",
            "department": "Finance",
            "action_type": "expand",
            "decision_title": "Liquidity allocation target",
            "decision_description": "Treasury hedging strategy",
            "decision_rationale": "Yield optimization",
            "cross_dept_impact": "Operations",
        },
    ]
    embs = np.array([[1.0, 0.0], [1.0, 0.0], [1.0, 0.0]], dtype=np.float32)
    q_emb = np.array([1.0, 0.0], dtype=np.float32)

    bm25_res = BM25Retriever(corpus).retrieve("Liquidity allocation", k=5, as_of_date="2025-01-30", target_case_id="C-TARGET")
    dense_res = NaiveDenseRetriever(corpus, embs).retrieve(q_emb, k=5, as_of_date="2025-01-30", target_case_id="C-TARGET")
    mars_res = MARSHybridRetriever(corpus, embs).retrieve(
        "Liquidity allocation", q_emb, target_department="Finance", k=5, as_of_date="2025-01-30", target_case_id="C-TARGET"
    )

    for res in (bm25_res, dense_res, mars_res):
        assert [r["case_id"] for r in res] == ["C-PAST"]

    ndcg = compute_ndcg_at_k(corpus, corpus[2], k=5, corpus=corpus)
    assert 0.0 <= ndcg <= 1.0


def test_geval_rubric_is_outcome_blinded():
    from evaluation.eval_generation import GEVAL_COT_RUBRIC

    assert "{outcome_label}" not in GEVAL_COT_RUBRIC
    assert "{outcome_excerpt}" not in GEVAL_COT_RUBRIC
    assert "Validated Real-World Outcome" not in GEVAL_COT_RUBRIC


def test_retriever_enforces_exclude_case_id_and_strict_as_of_date(monkeypatch):
    import app.storage.retriever as retriever

    class _FakeExec:
        def __init__(self, data):
            self.data = data

    class _FakeClient:
        def rpc(self, _name, _params):
            class _Call:
                def execute(_self):
                    return _FakeExec([
                        {"case_id": "C-TARGET", "decision_date": "2025-01-30", "observation_date": "2025-05-01", "outcome_label": "failure", "outcome_summary": "leaked"},
                        {"case_id": "C-SAME", "decision_date": "2025-01-30", "observation_date": "2025-05-01", "outcome_label": "failure", "outcome_summary": "leaked"},
                        {"case_id": "C-PAST-UNOBS", "decision_date": "2024-11-01", "observation_date": "2025-05-01", "outcome_label": "failure", "outcome_summary": "secret future"},
                        {"case_id": "C-PAST-OBS", "decision_date": "2024-08-01", "observation_date": "2024-11-01", "outcome_label": "success", "outcome_summary": "observed prior"},
                    ])
            return _Call()

    monkeypatch.setattr(retriever, "get_embedding", lambda _q: [0.1] * 384)
    monkeypatch.setattr(retriever, "get_supabase_client", lambda: _FakeClient())

    rows = retriever.retrieve_cases("query", k=5, domain="finance", as_of_date="2025-01-30", exclude_case_id="C-TARGET")
    assert [r["case_id"] for r in rows] == ["C-PAST-UNOBS", "C-PAST-OBS"]
    assert rows[0]["outcome_label"] == "unresolved"
    assert rows[0]["outcome_summary"] == "Outcome not yet observed as of query date."
    assert rows[1]["outcome_label"] == "success"


def test_compute_stats_rank_biserial_sign():
    from evaluation.compute_stats import wilcox

    w, p, r = wilcox([5.0, 5.0, 4.0, 5.0, 4.0, 5.0], [2.0, 2.0, 2.0, 3.0, 2.0, 2.0])
    assert w > 0
    assert p < 0.05
    assert r > 0.0
