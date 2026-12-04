"""Retrieval Evaluation Engine and Indexing for MARS.

Consolidates:
1. Leakage-Safe Historical Precedent Retrieval:
   - Temporal leave-target-out retrieval evaluation over chronological splits.
   - Self-contained BM25Index, DenseIndex, and HybridIndex (with MMR).
2. BEIR / RAGChecker Benchmark:
   - Evaluation comparing Baseline R1 (BM25), Baseline R2 (Naive Dense Vector),
     and MARS (Domain-Filtered Hybrid + MMR Diversity + Cross-Dept Expansion).
"""

from __future__ import annotations

import argparse
import datetime
import json
import math
import os
import re
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np

# Ensure backend and MARS root are on sys.path
MARS_DIR = Path(__file__).resolve().parent.parent
BACKEND_DIR = MARS_DIR / "backend"
if str(MARS_DIR) not in sys.path:
    sys.path.insert(0, str(MARS_DIR))
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from evaluation.dataset import (
    REPO_ROOT,
    CaseRecord,
    decision_text,
    load_cases,
    load_verified_dataset,
    load_verified_2023_dataset,
    replay_query_text,
    split_cases,
    visible_corpus,
)
from evaluation.metrics import (
    binary_relevance_metrics,
    intra_list_diversity,
    mean_dicts,
    ndcg_at_k,
)

try:
    from app.storage.embedder import get_embedding, get_embeddings
except ImportError:
    from backend.app.storage.embedder import get_embedding, get_embeddings

try:
    from app.services.case_retrieval_service import (
        _calculate_case_similarity,
        _calculate_lexical_score,
        _tokenize as _service_tokenize,
    )
except ImportError:
    try:
        from backend.app.services.case_retrieval_service import (
            _calculate_case_similarity,
            _calculate_lexical_score,
            _tokenize as _service_tokenize,
        )
    except ImportError:
        _service_tokenize = None


TOKEN_RE = re.compile(r"\b[a-zA-Z0-9_\-$]+\b")
STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from",
    "has", "in", "is", "it", "its", "of", "on", "or", "that", "the",
    "to", "was", "were", "will", "with", "we", "our", "should", "how",
    "what", "when", "where", "which", "who", "why", "can", "could", "do",
    "does", "did", "have", "had", "been", "would", "about", "into", "over",
}


def tokenize(text: str) -> List[str]:
    return [tok.lower() for tok in TOKEN_RE.findall(text or "") if len(tok) > 1 and tok.lower() not in STOPWORDS]


# =============================================================================
# Leakage-Safe Index Primitives
# =============================================================================

class BM25Index:
    def __init__(self, docs: Sequence[Dict[str, Any]], text_key: str = "decision_text", k1: float = 1.5, b: float = 0.75):
        self.docs = list(docs)
        self.k1 = k1
        self.b = b
        self.doc_tokens = [tokenize(str(doc.get(text_key, ""))) for doc in self.docs]
        self.doc_lens = [len(tokens) for tokens in self.doc_tokens]
        self.avgdl = sum(self.doc_lens) / max(1, len(self.doc_lens))
        df: Counter[str] = Counter()
        for tokens in self.doc_tokens:
            df.update(set(tokens))
        self.idf = {
            term: math.log(1 + (len(self.docs) - freq + 0.5) / (freq + 0.5))
            for term, freq in df.items()
        }

    def scores(self, query: str) -> np.ndarray:
        q_tokens = tokenize(query)
        scores = np.zeros(len(self.docs), dtype=np.float32)
        for idx, tokens in enumerate(self.doc_tokens):
            tf = Counter(tokens)
            doc_len = self.doc_lens[idx] or 1
            score = 0.0
            for qt in q_tokens:
                freq = tf.get(qt, 0)
                if not freq:
                    continue
                denom = freq + self.k1 * (1 - self.b + self.b * (doc_len / max(self.avgdl, 1e-9)))
                score += self.idf.get(qt, 0.0) * (freq * (self.k1 + 1)) / max(denom, 1e-9)
            scores[idx] = score
        return scores

    def retrieve(self, query: str, k: int = 10) -> List[Tuple[Dict[str, Any], float]]:
        scores = self.scores(query)
        order = np.argsort(-scores)[:k]
        return [(self.docs[i], float(scores[i])) for i in order]


class DenseIndex:
    def __init__(self, docs: Sequence[Dict[str, Any]]):
        self.docs = list(docs)
        texts = [str(doc.get("decision_text", "")) for doc in self.docs]
        self.embeddings = np.array(get_embeddings(texts), dtype=np.float32)

    def retrieve(self, query: str, k: int = 10) -> List[Tuple[Dict[str, Any], float]]:
        q_emb = np.array(get_embedding(query), dtype=np.float32)
        norms = np.linalg.norm(self.embeddings, axis=1) * np.linalg.norm(q_emb)
        scores = np.dot(self.embeddings, q_emb) / np.maximum(1e-9, norms)
        order = np.argsort(-scores)[:k]
        return [(self.docs[i], float(scores[i])) for i in order]


class HybridIndex:
    def __init__(
        self,
        docs: Sequence[Dict[str, Any]],
        dense_weight: float = 0.65,
        use_mmr: bool = False,
        mmr_lambda: float = 0.65,
        bm25_index: Optional[BM25Index] = None,
    ):
        self.docs = list(docs)
        self.bm25 = bm25_index if bm25_index is not None else BM25Index(self.docs)
        self.dense_weight = dense_weight
        self.use_mmr = use_mmr
        self.mmr_lambda = mmr_lambda
        self._dense: DenseIndex | None = None

    def _ensure_dense(self) -> DenseIndex:
        if self._dense is None:
            self._dense = DenseIndex(self.docs)
        return self._dense

    def retrieve(self, query: str, k: int = 10) -> List[Tuple[Dict[str, Any], float]]:
        bm25_scores = _minmax(self.bm25.scores(query))
        if self.dense_weight > 0.0:
            dense_scores = _minmax(self._dense_scores(query))
            combined = (1.0 - self.dense_weight) * bm25_scores + self.dense_weight * dense_scores
        else:
            combined = bm25_scores

        if not self.use_mmr:
            order = np.argsort(-combined)[:k]
            return [(self.docs[i], float(combined[i])) for i in order]

        # MMR Selection
        doc_tokens = [set(tokenize(str(d.get("decision_text", "")))) for d in self.docs]
        candidates = list(np.argsort(-combined)[: min(len(self.docs), max(k * 3, 20))])
        selected: List[int] = []

        while candidates and len(selected) < k:
            if not selected:
                best = candidates.pop(0)
                selected.append(best)
                continue

            def mmr_score(cand_idx: int) -> float:
                rel = float(combined[cand_idx])
                cand_tok = doc_tokens[cand_idx]
                max_sim = max((_jaccard(cand_tok, doc_tokens[s]) for s in selected), default=0.0)
                return self.mmr_lambda * rel - (1.0 - self.mmr_lambda) * max_sim

            best = max(candidates, key=mmr_score)
            candidates.remove(best)
            selected.append(best)

        return [(self.docs[i], float(combined[i])) for i in selected]

    def _dense_scores(self, query: str) -> np.ndarray:
        dense = self._ensure_dense()
        q_emb = np.array(get_embedding(query), dtype=np.float32)
        norms = np.linalg.norm(dense.embeddings, axis=1) * np.linalg.norm(q_emb)
        return np.dot(dense.embeddings, q_emb) / np.maximum(1e-9, norms)


# =============================================================================
# BEIR / RAGChecker Baseline Retrievers
# =============================================================================

class BM25Retriever:
    """Standard Okapi BM25 implementation for zero-shot text retrieval benchmark."""

    def __init__(self, corpus: List[Dict[str, Any]], k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.corpus = corpus
        self.doc_lens = []
        self.doc_tokens = []
        self.df = Counter()
        self.N = len(corpus)

        for doc in corpus:
            text = f"{doc.get('decision_title', '')} {doc.get('decision_description', '')} {doc.get('decision_rationale', '')} {doc.get('cross_dept_impact', '')}"
            tokens = list(_service_tokenize(text)) if _service_tokenize else tokenize(text)
            self.doc_tokens.append(tokens)
            self.doc_lens.append(len(tokens))
            unique_terms = set(tokens)
            for t in unique_terms:
                self.df[t] += 1

        self.avg_doc_len = sum(self.doc_lens) / max(1, self.N)
        self.idf = {}
        for t, freq in self.df.items():
            self.idf[t] = math.log((self.N - freq + 0.5) / (freq + 0.5) + 1.0)

    def retrieve(
        self,
        query: str,
        k: int = 5,
        as_of_date: Optional[str] = None,
        target_case_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        tokens = list(_service_tokenize(query)) if _service_tokenize else tokenize(query)
        scores = []
        for i in range(self.N):
            doc = self.corpus[i]
            if target_case_id and doc.get("case_id") == target_case_id:
                continue
            if as_of_date and str(doc.get("decision_date", ""))[:10] >= str(as_of_date)[:10]:
                continue
            doc_len = self.doc_lens[i]
            tf = Counter(self.doc_tokens[i])
            score = 0.0
            for t in tokens:
                if t in tf:
                    t_idf = self.idf.get(t, 0.0)
                    t_tf = tf[t]
                    denom = t_tf + self.k1 * (1.0 - self.b + self.b * (doc_len / self.avg_doc_len))
                    score += t_idf * (t_tf * (self.k1 + 1.0)) / denom
            scores.append((score, i))

        scores.sort(key=lambda x: x[0], reverse=True)
        top_k = scores[:k]
        results = []
        for s, idx in top_k:
            res = dict(self.corpus[idx])
            res["score"] = s
            results.append(res)
        return results


class NaiveDenseRetriever:
    """Standard Dense Vector Retriever using flat cosine similarity."""

    def __init__(self, corpus: List[Dict[str, Any]], corpus_embeddings: np.ndarray):
        self.corpus = corpus
        self.corpus_embeddings = corpus_embeddings

    def retrieve(
        self,
        query_emb: np.ndarray,
        k: int = 5,
        as_of_date: Optional[str] = None,
        target_case_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        scores = np.dot(self.corpus_embeddings, query_emb)
        order = np.argsort(scores)[::-1]
        results = []
        for idx in order:
            doc = self.corpus[idx]
            if target_case_id and doc.get("case_id") == target_case_id:
                continue
            if as_of_date and str(doc.get("decision_date", ""))[:10] >= str(as_of_date)[:10]:
                continue
            res = dict(doc)
            res["score"] = float(scores[idx])
            results.append(res)
            if len(results) >= k:
                break
        return results


class MARSHybridRetriever:
    """Proposed MARS Retriever: Domain-filtered hybrid + MMR diversity."""

    def __init__(self, corpus: List[Dict[str, Any]], corpus_embeddings: np.ndarray):
        self.corpus = corpus
        self.corpus_embeddings = corpus_embeddings
        self.bm25 = BM25Retriever(corpus)

    def retrieve(
        self,
        query: str,
        query_emb: np.ndarray,
        target_department: Optional[str] = None,
        k: int = 5,
        as_of_date: Optional[str] = None,
        cross_dept_impact: Optional[str] = None,
        target_case_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        # Dense scores
        dense_scores = np.dot(self.corpus_embeddings, query_emb)
        # BM25 scores (all docs; temporal & target filters applied below)
        bm25_raw = self.bm25.retrieve(query, k=len(self.corpus))
        bm25_score_map = {d["case_id"]: d["score"] for d in bm25_raw}
        max_bm25 = max(bm25_score_map.values()) if bm25_score_map else 1.0

        target_cap = (target_department or "").capitalize()
        impacted_set = set()
        if cross_dept_impact:
            impacted_set = {
                d.strip().capitalize()
                for d in re.split(r"[;,]", cross_dept_impact)
                if d.strip() and d.strip().capitalize() != target_cap
            }

        hybrid_candidates = []
        for idx, doc in enumerate(self.corpus):
            # LEAKAGE FIX: Exclude the target case itself to prevent self-retrieval
            if target_case_id and doc.get("case_id") == target_case_id:
                continue
            # STRICT TEMPORAL FIX: Exclude same-date and future decisions
            if as_of_date and str(doc.get("decision_date", ""))[:10] >= str(as_of_date)[:10]:
                continue

            cid = doc["case_id"]
            d_score = float(dense_scores[idx])
            b_score = bm25_score_map.get(cid, 0.0) / max(1e-6, max_bm25)
            doc_dept = (doc.get("department") or "").capitalize()

            if not target_cap and not impacted_set:
                raw_score = 0.65 * d_score + 0.35 * b_score
            else:
                if doc_dept == target_cap:
                    dept_match = 1.0
                elif doc_dept in impacted_set:
                    dept_match = 0.85
                else:
                    dept_match = 0.35
                raw_score = 0.55 * d_score + 0.25 * b_score + 0.20 * dept_match

            hybrid_candidates.append({
                "idx": idx,
                "doc": doc,
                "raw_score": raw_score,
                "embedding": self.corpus_embeddings[idx],
            })

        hybrid_candidates.sort(key=lambda x: x["raw_score"], reverse=True)
        pool = hybrid_candidates[: min(len(hybrid_candidates), k * 4)]

        selected: List[Dict[str, Any]] = []
        selected_embs: List[np.ndarray] = []
        mmr_lambda = 0.70

        while pool and len(selected) < k:
            if not selected:
                best = pool.pop(0)
                selected.append(best["doc"])
                selected_embs.append(best["embedding"])
                continue

            # Prioritize top cross-department candidate if impact was specified and none selected yet
            has_cross_dept = any((d.get("department") or "").capitalize() in impacted_set for d in selected)
            if impacted_set and not has_cross_dept and len(selected) >= (k - 1):
                cross_candidates = [
                    (i, c) for i, c in enumerate(pool)
                    if (c["doc"].get("department") or "").capitalize() in impacted_set
                ]
                if cross_candidates:
                    best_cross_idx, _ = cross_candidates[0]
                    chosen = pool.pop(best_cross_idx)
                    selected.append(chosen["doc"])
                    selected_embs.append(chosen["embedding"])
                    continue

            best_idx = -1
            best_mmr = -1e9
            for i, cand in enumerate(pool):
                relevance = cand["raw_score"]
                redundancy = max(float(np.dot(cand["embedding"], s_emb)) for s_emb in selected_embs)
                mmr_val = mmr_lambda * relevance - (1.0 - mmr_lambda) * redundancy
                if mmr_val > best_mmr:
                    best_mmr = mmr_val
                    best_idx = i

            chosen = pool.pop(best_idx)
            selected.append(chosen["doc"])
            selected_embs.append(chosen["embedding"])

        return selected


# =============================================================================
# Evaluation Helpers & Metrics
# =============================================================================

def _minmax(values: np.ndarray) -> np.ndarray:
    lo = float(np.min(values))
    hi = float(np.max(values))
    if math.isclose(lo, hi):
        return np.zeros_like(values, dtype=np.float32)
    return ((values - lo) / (hi - lo)).astype(np.float32)


def _jaccard(a: Set[str], b: Set[str]) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def compute_ndcg_at_k(
    retrieved_docs: List[Dict[str, Any]],
    target_doc: Dict[str, Any],
    k: int = 5,
    corpus: Optional[Sequence[Dict[str, Any]]] = None,
) -> float:
    """Compute bounded nDCG@k in [0, 1] using non-self historical relevance."""
    target_id = target_doc.get("case_id")
    target_dept = target_doc.get("department")
    target_action = target_doc.get("action_type")

    def _gain(doc: Dict[str, Any]) -> float:
        if doc.get("case_id") == target_id:
            return 0.0
        if doc.get("department") == target_dept and doc.get("action_type") == target_action:
            return 2.0
        if doc.get("department") == target_dept:
            return 1.0
        return 0.0

    dcg = sum(_gain(doc) / math.log2(i + 2) for i, doc in enumerate(retrieved_docs[:k]))
    if corpus is not None:
        ideal_gains = sorted((_gain(doc) for doc in corpus), reverse=True)[:k]
    else:
        ideal_gains = [2.0] * k
    idcg = sum(g / math.log2(i + 2) for i, g in enumerate(ideal_gains))
    return min(1.0, dcg / idcg) if idcg > 0 else 0.0


def evaluate_retriever(
    name: str,
    retriever_fn: Any,
    queries: List[Dict[str, Any]],
    corpus: List[Dict[str, Any]],
    k: int = 5,
) -> Dict[str, Any]:
    """Evaluate retriever on non-self historical relevance under strict temporal rules."""
    hits_at_1 = 0
    hits_at_3 = 0
    hits_at_5 = 0
    reciprocal_ranks = []
    ndcg_scores = []
    latencies = []

    dept_correct_count = 0
    total_retrieved = 0
    cross_dept_hits = 0
    cross_dept_opportunities = 0
    leakage_violations = 0
    per_case_records = []

    for item in queries:
        target_id = item["case_id"]
        target_dt = str(item.get("decision_date", ""))[:10]
        target_dept = (item.get("department") or "").capitalize()
        target_action = item.get("action_type")
        impacted_str = item.get("cross_dept_impact", "")
        raw_depts = [d.strip().capitalize() for d in re.split(r"[;,]", impacted_str)] if impacted_str else []
        impacted_depts = [d for d in raw_depts if d and d != target_dept]

        visible_for_query = [
            d for d in corpus
            if d.get("case_id") != target_id
            and (not target_dt or str(d.get("decision_date", ""))[:10] < target_dt)
        ]
        relevant_ids = {
            d["case_id"]
            for d in visible_for_query
            if (d.get("department") or "").capitalize() == target_dept
            and d.get("action_type") == target_action
        }

        start_t = time.perf_counter()
        retrieved_docs = retriever_fn(item)
        latencies.append((time.perf_counter() - start_t) * 1000)

        retrieved_ids = [d.get("case_id") for d in retrieved_docs]
        for d in retrieved_docs:
            if d.get("case_id") == target_id or (
                target_dt and str(d.get("decision_date", ""))[:10] >= target_dt
            ):
                leakage_violations += 1

        if len(retrieved_ids) > 0 and retrieved_ids[0] in relevant_ids:
            hits_at_1 += 1
        if any(cid in relevant_ids for cid in retrieved_ids[:3]):
            hits_at_3 += 1
        if any(cid in relevant_ids for cid in retrieved_ids[:5]):
            hits_at_5 += 1

        rr = 0.0
        for rank_idx, cid in enumerate(retrieved_ids, start=1):
            if cid in relevant_ids:
                rr = 1.0 / rank_idx
                break
        reciprocal_ranks.append(rr)

        ndcg = compute_ndcg_at_k(retrieved_docs, item, k=k, corpus=visible_for_query)
        ndcg_scores.append(ndcg)

        for d in retrieved_docs[:k]:
            total_retrieved += 1
            if (d.get("department") or "").capitalize() == target_dept:
                dept_correct_count += 1

        if impacted_depts:
            cross_dept_opportunities += 1
            retrieved_depts = {(d.get("department") or "").capitalize() for d in retrieved_docs[:k]}
            if any(imp in retrieved_depts for imp in impacted_depts):
                cross_dept_hits += 1

        per_case_records.append({
            "case_id": target_id,
            "retrieved_ids": retrieved_ids[:k],
            "mrr": round(rr, 4),
            "ndcg_at_5": round(ndcg, 4),
        })

    N = max(1, len(queries))
    return {
        "system": name,
        "queries_evaluated": len(queries),
        "hit_at_1": round(hits_at_1 / N, 4),
        "hit_at_3": round(hits_at_3 / N, 4),
        "hit_at_5": round(hits_at_5 / N, 4),
        "mrr": round(float(np.mean(reciprocal_ranks)) if reciprocal_ranks else 0.0, 4),
        "ndcg_at_5": round(float(np.mean(ndcg_scores)) if ndcg_scores else 0.0, 4),
        "dept_routing_precision": round(dept_correct_count / max(1, total_retrieved), 4),
        "cross_dept_recall": round(cross_dept_hits / max(1, cross_dept_opportunities), 4) if cross_dept_opportunities > 0 else 1.0,
        "leakage_violations": leakage_violations,
        "mean_latency_ms": round(float(np.mean(latencies)) if latencies else 0.0, 2),
        "per_case": per_case_records,
    }


def relevance_sets(target: CaseRecord, corpus: Sequence[Dict[str, Any]]) -> Tuple[Set[str], Dict[str, int]]:
    cross_dept_terms = {tok.lower() for tok in tokenize(target.cross_dept_impact)}
    graded: Dict[str, int] = {}
    exact: Set[str] = set()

    for doc in corpus:
        cid = doc["case_id"]
        same_dept = doc.get("department") == target.department
        same_action = doc.get("action_type") == target.action_type
        doc_tokens = set(tokenize(f"{doc.get('decision_title', '')} {doc.get('decision_description', '')}"))

        if same_dept and same_action:
            graded[cid] = 3
            exact.add(cid)
        elif same_dept:
            graded[cid] = 2
        elif cross_dept_terms & doc_tokens:
            graded[cid] = 1

    return exact, graded


# =============================================================================
# High-Level Benchmark Runners
# =============================================================================

def run_retrieval_evaluation(
    *,
    split_name: str = "test",
    max_queries: int | None = None,
    include_dense: bool = False,
    output: Path | None = None,
) -> Dict[str, Any]:
    """Execute leakage-safe temporal retrieval evaluation."""
    cases = load_cases()
    splits = split_cases(cases)
    query_cases = splits[split_name]
    if max_queries is not None:
        query_cases = query_cases[:max_queries]

    systems = ["bm25", "hybrid_lexical_proxy"]
    if include_dense:
        systems.extend(["dense", "hybrid", "hybrid_mmr"])

    case_emb_map: Dict[str, np.ndarray] = {}
    if include_dense:
        all_texts = [decision_text(c) for c in cases]
        all_embs = np.array(get_embeddings(all_texts), dtype=np.float32)
        all_embs = all_embs / np.maximum(1e-9, np.linalg.norm(all_embs, axis=1, keepdims=True))
        case_emb_map = {c.case_id: all_embs[i] for i, c in enumerate(cases)}

    per_system_metrics: Dict[str, List[Dict[str, float]]] = {s: [] for s in systems}
    leakage_violations = []
    per_case = []

    for case in query_cases:
        query = replay_query_text(case)
        corpus = visible_corpus(cases, as_of_date=case.decision_date, target_case_id=case.case_id)
        if not corpus:
            continue

        corpus_ids = {d["case_id"] for d in corpus}
        if case.case_id in corpus_ids:
            leakage_violations.append({"case_id": case.case_id, "violation": "target_case_in_visible_corpus"})
        if any(d["decision_date"] >= case.decision_date for d in corpus):
            leakage_violations.append({"case_id": case.case_id, "violation": "same_or_future_date_in_visible_corpus"})

        exact_rel, graded_rel = relevance_sets(case, corpus)
        bm25_index = BM25Index(corpus)
        retrieved_map: Dict[str, List[str]] = {}

        bm25_retrieved = [doc["case_id"] for doc, _ in bm25_index.retrieve(query, k=10)]
        retrieved_map["bm25"] = bm25_retrieved

        hybrid_proxy_retrieved = [
            doc["case_id"]
            for doc, _ in HybridIndex(corpus, dense_weight=0.0, use_mmr=True, bm25_index=bm25_index).retrieve(query, k=10)
        ]
        retrieved_map["hybrid_lexical_proxy"] = hybrid_proxy_retrieved

        if include_dense:
            corpus_embs = np.array([case_emb_map[d["case_id"]] for d in corpus], dtype=np.float32)
            q_emb = np.array(get_embedding(query), dtype=np.float32)
            q_emb = q_emb / max(1e-9, float(np.linalg.norm(q_emb)))
            dense_scores = corpus_embs @ q_emb
            dense_order = np.argsort(-dense_scores)[:10]
            retrieved_map["dense"] = [corpus[i]["case_id"] for i in dense_order]

            bm25_norm = _minmax(bm25_index.scores(query))
            dense_norm = _minmax(dense_scores)
            combined = 0.35 * bm25_norm + 0.65 * dense_norm
            hybrid_order = np.argsort(-combined)[:10]
            retrieved_map["hybrid"] = [corpus[i]["case_id"] for i in hybrid_order]

            # MMR over top-30 hybrid candidates
            doc_tokens = [set(tokenize(str(d.get("decision_text", "")))) for d in corpus]
            candidates = list(np.argsort(-combined)[: min(len(corpus), 30)])
            selected: List[int] = []
            while candidates and len(selected) < 10:
                if not selected:
                    selected.append(candidates.pop(0))
                    continue
                best = max(
                    candidates,
                    key=lambda idx: 0.65 * float(combined[idx])
                    - 0.35 * max((_jaccard(doc_tokens[idx], doc_tokens[s]) for s in selected), default=0.0),
                )
                candidates.remove(best)
                selected.append(best)
            retrieved_map["hybrid_mmr"] = [corpus[i]["case_id"] for i in selected]

        case_entry: Dict[str, Any] = {
            "case_id": case.case_id,
            "department": case.department,
            "decision_date": case.decision_date,
            "visible_corpus_size": len(corpus),
            "exact_relevant_count": len(exact_rel),
            "systems": {},
        }

        corpus_map = {d["case_id"]: d for d in corpus}
        for system_name, retrieved_ids in retrieved_map.items():
            metrics = binary_relevance_metrics(retrieved_ids, exact_rel, k_values=(1, 3, 5, 10))
            metrics["ndcg_at_5"] = ndcg_at_k(retrieved_ids, graded_rel, k=5)
            metrics["ndcg_at_10"] = ndcg_at_k(retrieved_ids, graded_rel, k=10)
            retrieved_docs = [corpus_map[cid] for cid in retrieved_ids if cid in corpus_map]
            metrics["diversity_at_10"] = intra_list_diversity(retrieved_docs)
            metrics["dept_precision_at_5"] = (
                sum(1 for d in retrieved_docs[:5] if d.get("department") == case.department) / max(1, len(retrieved_docs[:5]))
            )
            per_system_metrics[system_name].append(metrics)
            case_entry["systems"][system_name] = {
                "retrieved_case_ids": retrieved_ids[:10],
                "metrics": metrics,
            }

        per_case.append(case_entry)

    summary = {system_name: mean_dicts(rows) for system_name, rows in per_system_metrics.items()}
    unavailable = []
    if not include_dense:
        unavailable = ["dense", "hybrid", "hybrid_mmr (requires --include-dense)"]

    result = {
        "protocol": "MARS leakage-safe temporal retrieval evaluation",
        "split": split_name,
        "queries_evaluated": len(per_case),
        "summary": summary,
        "unavailable_systems": unavailable,
        "leakage_violations": leakage_violations,
        "per_case": per_case,
    }

    if output:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(json.dumps(result, indent=2), encoding="utf-8")

    return result


def run_retrieval_benchmark(
    corpus: Optional[List[Dict[str, Any]]] = None,
    *,
    split_name: str = "test",
    output_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Execute leakage-safe retrieval benchmark on chronological split (no oracle hints or self-retrieval)."""
    if corpus is None:
        corpus = load_verified_dataset()

    splits = split_cases(load_cases())
    eval_ids = {c.case_id for c in splits.get(split_name, [])}
    queries = [d for d in corpus if d.get("case_id") in eval_ids] if eval_ids else corpus

    print("=" * 80)
    print(f"RUNNING LEAKAGE-SAFE RETRIEVAL BENCHMARK ({len(queries)} {split_name} queries / {len(corpus)} corpus)")
    print("=" * 80)

    docs_text = [
        f"Decision Title: {d['decision_title']}\nDescription: {d['decision_description']}\nRationale: {d['decision_rationale']}\nDepartment: {d['department']}"
        for d in corpus
    ]
    raw_embeddings = get_embeddings(docs_text)
    corpus_embeddings = np.array(raw_embeddings, dtype=np.float32)
    norms = np.linalg.norm(corpus_embeddings, axis=1, keepdims=True)
    corpus_embeddings = corpus_embeddings / np.maximum(1e-9, norms)

    bm25 = BM25Retriever(corpus)
    naive_dense = NaiveDenseRetriever(corpus, corpus_embeddings)
    mars_hybrid = MARSHybridRetriever(corpus, corpus_embeddings)

    query_texts = [item["benchmark_query"] for item in queries]
    query_embeddings = np.array(get_embeddings(query_texts), dtype=np.float32)
    q_norms = np.linalg.norm(query_embeddings, axis=1, keepdims=True)
    query_embeddings = query_embeddings / np.maximum(1e-9, q_norms)
    q_idx_map = {item["case_id"]: i for i, item in enumerate(queries)}

    try:
        from app.reasoning.semantic_router import route_departments_semantically
    except ImportError:
        from backend.app.reasoning.semantic_router import route_departments_semantically

    _dept_display = {"finance": "Finance", "legal": "Legal", "operations": "Operations", "rd": "R&D"}

    def call_bm25(item):
        return bm25.retrieve(
            item["benchmark_query"],
            k=5,
            as_of_date=item.get("decision_date"),
            target_case_id=item.get("case_id"),
        )

    def call_naive_dense(item):
        idx = q_idx_map[item["case_id"]]
        return naive_dense.retrieve(
            query_embeddings[idx],
            k=5,
            as_of_date=item.get("decision_date"),
            target_case_id=item.get("case_id"),
        )

    def call_mars(item):
        idx = q_idx_map[item["case_id"]]
        routed, _ = route_departments_semantically(item["benchmark_query"])
        primary_dept = _dept_display.get(routed[0], "") if routed else None
        cross_hint = ";".join(_dept_display[d] for d in routed[1:] if d in _dept_display) or None
        return mars_hybrid.retrieve(
            query=item["benchmark_query"],
            query_emb=query_embeddings[idx],
            target_department=primary_dept,
            k=5,
            as_of_date=item.get("decision_date"),
            cross_dept_impact=cross_hint,
            target_case_id=item.get("case_id"),
        )

    print("\n1/3 Evaluating Baseline R1: BM25 Lexical Retrieval...")
    res_bm25 = evaluate_retriever("Baseline R1: BM25 Lexical", call_bm25, queries, corpus)

    print("2/3 Evaluating Baseline R2: Naive Dense Vector Retrieval...")
    res_dense = evaluate_retriever("Baseline R2: Naive Dense Vector", call_naive_dense, queries, corpus)

    print("3/3 Evaluating Proposed MARS: Semantic-Routed Hybrid + MMR...")
    res_mars = evaluate_retriever("MARS: Hybrid + MMR + Semantic Routing", call_mars, queries, corpus)

    results = {
        "benchmark": "MARS Leakage-Safe Temporal Retrieval Benchmark",
        "split": split_name,
        "corpus_size": len(corpus),
        "queries_evaluated": len(queries),
        "metrics": [res_bm25, res_dense, res_mars],
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    out_path = output_path or (MARS_DIR / "evaluation" / "results" / "retrieval_results.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2), encoding="utf-8")
    print(f"\nResults saved to: {out_path}")

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="MARS Retrieval Evaluation Engine.")
    parser.add_argument("--mode", default="leakage_safe", choices=["leakage_safe", "beir", "all"])
    parser.add_argument("--split", default="test", choices=["train", "validation", "test"])
    parser.add_argument("--max-queries", type=int, default=None)
    parser.add_argument("--include-dense", action="store_true")
    parser.add_argument(
        "--output",
        default=str(REPO_ROOT / "evaluation" / "artifacts" / "retrieval_results.json"),
    )
    args = parser.parse_args()

    if args.mode in ("leakage_safe", "all"):
        res = run_retrieval_evaluation(
            split_name=args.split,
            max_queries=args.max_queries,
            include_dense=args.include_dense,
            output=Path(args.output),
        )
        print(json.dumps({
            "output": args.output,
            "queries_evaluated": res["queries_evaluated"],
            "summary": res["summary"],
            "leakage_violations": len(res["leakage_violations"]),
        }, indent=2))

    if args.mode in ("beir", "all"):
        run_retrieval_benchmark()


if __name__ == "__main__":
    main()
