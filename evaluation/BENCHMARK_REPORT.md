# MARS Master Benchmark Report
**Leakage-Safe Chronological Evaluation · Independent Frontier Judging · Statistical Inference**

**Dataset:** Apple Corporate Decision Corpus (`2,080` paired decisions and outcomes across `2023Q1–2026Q1`)  
**Chronological Splits:** `train = 1,280` (`2023–2024`), `validation = 320` (`2025 H1`), `test = 480` (`2025 H2–2026 Q1`)  
**Audit Standard:** Zero target self-retrieval (`exclude_case_id`), strict prior decision cutoff (`decision_date < query_date`), and strict outcome censoring (`observation_date <= query_date`).

---

## 1. Generation Quality Benchmark (`n = 100` Stratified `test` Cases · `400` Evaluations)

- **Sample:** `100` deduplicated chronological `test` cases (`25` Finance, `25` Operations, `25` R&D, `25` Legal)
- **Generator Model (uncapped across all systems):** `groq:openai/gpt-oss-120b`
- **Independent Outcome-Blinded Judge:** `qwen/qwen3.8-27b` (`GEVAL_COT_RUBRIC` with `outcome_label` and `observation_excerpt` removed)
- **Routing:** `force_pipeline=False` (dynamic semantic routing enabled on `MARS`)
- **Artifact:** `evaluation/results/quality_experiment_results_100case.json`

### 1.1 Overall Multi-Dimensional G-Eval Scores (`1–5` Likert)

| System ID | Architecture | ActAlign | ConflAware | FactGround | RiskFore | Composite | 95% Bootstrap CI |
|:---|:---|---:|---:|---:|---:|---:|:---|
| **G1** | Baseline G1: Zero-Shot CoT | `4.920` | `4.950` | `2.900` | `4.960` | `4.433` | `[4.372, 4.478]` |
| **G2** | Baseline G2: Single-Agent Multi-Persona | `4.890` | `5.000` | `2.860` | `4.980` | `4.433` | `[4.383, 4.475]` |
| **G3** | Baseline G3: Hybrid RAG Single-Agent | `4.930` | `4.950` | `3.850` | `4.970` | `4.675` | `[4.588, 4.758]` |
| **MARS** | **Multi-Agent Hybrid + MMR + Cross-Dept** | `4.870` | `4.890` | **`4.680`** | `4.840` | **`4.820`** | `[4.675, 4.933]` |

### 1.2 Paired Wilcoxon Signed-Rank Tests (`n = 100`, One-Tailed: `MARS > Baseline`)

| Comparison | Wilcoxon $W$ | $p$-value | Rank-Biserial $r_{rb}$ | Cohen's $d$ | Significance |
|:---|---:|---:|---:|---:|:---:|
| **MARS > G1 (Zero-Shot CoT)** | `4401.0` | `< 0.0001` | `+0.852` | `0.753` | `***` ($p < 0.001$) |
| **MARS > G2 (Multi-Persona)** | `4441.5` | `< 0.0001` | `+0.831` | `0.767` | `***` ($p < 0.001$) |
| **MARS > G3 (Hybrid RAG)** | `853.5` | `0.0001` | `+0.649` | `0.255` | `***` ($p < 0.001$) |

By dimension vs. best baseline: **Factual Grounding** shows a significant advantage (`4.680` vs. `3.850` for G3, $p < 0.0001$, $r_{rb} = +0.815$, `***`). Action Alignment (`4.870` vs. `4.930`, $p = 0.7171$), Conflict Awareness (`4.890` vs. `5.000`, $p = 0.9488$), and Risk Foresight (`4.840` vs. `4.980`, $p = 0.9806$) show no statistically significant difference (`ns`).

### 1.3 Per-Department Composite Breakdown (`25` Cases / Department)

| Department | G1 | G2 | G3 | MARS | MARS vs. Best Baseline |
|:---|---:|---:|---:|---:|---:|
| **Finance** | `4.350` | `4.420` | `4.610` | **`4.890`** | `+0.280` |
| **Operations** | `4.490` | `4.410` | `4.680` | **`4.950`** | `+0.270` |
| **R&D** | `4.430` | `4.460` | `4.840` | **`4.990`** | `+0.150` |
| **Legal** | `4.460` | `4.440` | **`4.570`** | `4.450` | `-0.120` |

Forensic citation audit across all `400` evaluations confirmed **`0` self, `0` same-date, and `0` future citations** across `MARS`'s `489` case citations (`0` retrieval leakage in both `G3` and `MARS`).

---

## 2. Information Retrieval Benchmark (`test` Split, `n = 480`, `0` Leakage Violations)

### 2.1 BEIR-Style System Comparison (`evaluation/results/retrieval_results.json`)

| System | Hit@1 | Hit@3 | Hit@5 | MRR | nDCG@5 | Dept Prec | Cross-Dept Rec | Latency (ms) |
|:---|---:|---:|---:|---:|---:|---:|---:|---:|
| **BM25 Lexical** | **`0.4188`** | `0.6937` | `0.7458` | **`0.5561`** | **`0.6929`** | `0.9783` | **`0.0958`** | `13.63` |
| **Naive Dense (`MiniLM`)** | `0.2771` | **`0.7604`** | `0.8750` | `0.5180` | `0.6724` | `0.9879` | `0.0375` | `1.38` |
| **MARS Hybrid + MMR + Semantic Routing** | `0.3354` | `0.6979` | **`0.8792`** | `0.5374` | `0.6878` | **`0.9979`** | `0.0083` | `123.93` |

### 2.2 Temporal Retrieval Ablation (`evaluation/artifacts/retrieval_results.json`, `n = 480`)

| System | Hit@5 | MRR | nDCG@5 | Diversity@10 |
|:---|---:|---:|---:|---:|
| `bm25` | `0.8917` | `0.6718` | `0.7386` | `0.5375` |
| `dense` | `0.7458` | `0.5075` | `0.6182` | `0.6641` |
| `hybrid` | `0.8479` | `0.5795` | `0.6798` | `0.6327` |
| `hybrid_mmr` | `0.8750` | `0.6144` | `0.6677` | **`0.6825`** |

---

## 3. Blinded Semantic Routing (`test` Split, `n = 480`, `evaluation/artifacts/routing_results.json`)

Evaluated with `department` and `cross_dept_impact` labels stripped from input queries (`--blinded`) against heuristic multi-department target sets:

- **Micro Precision:** `0.9011` (`90.1%`)
- **Micro Recall:** `0.7188` (`71.9%`)
- **Micro F1:** `0.7997` (`80.0%`)
- **Exact-Match Rate:** `0.2458` (`24.6%`)
- **Average Active Departments:** `2.1688` (`45.8%` selected-agent reduction vs. static `4`-agent fan-out; deterministic replay prompt-token trace in `evaluation/artifacts/replay_outputs.json`: `493.56` vs. `703.14` tokens)
- **Per-Department F1 (Recall):** Operations `0.8894` (`0.9650`), Finance `0.8529` (`0.7500`), R&D `0.6995` (`0.5818`), Legal `0.5794` (`0.4160`)
- **MultiCorp-QA External Benchmark (`24` queries):** Micro F1 `0.72`, Exact Match `0.4167`

---

## 4. Confidence Calibration, Dynamic Weighting, & Conformal Risk (`test` Split, `n = 480`)

### 4.1 Calibration (`evaluation/artifacts/calibration_results.json`)

| Predictive Method | Brier Score | NLL | ECE |
|:---|---:|---:|---:|
| **Constant Train Base Rate (`0.7047`)** | **`0.2041`** | **`0.5982`** | **`0.0099`** |
| **MARS Recency-Weighted ($\lambda = 0.08$)** | `0.2251` | `0.7031` | `0.1125` |
| **Standard RAG (Unweighted)** | `0.2252` | `0.7036` | `0.1130` |

### 4.2 Dynamic Weighting Ablation (`gain = 0.50`, `evaluation/artifacts/dynamic_weighting_ablation.json`)

| Weighting Policy | Brier | NLL | ECE | MCE |
|:---|---:|---:|---:|---:|
| `static_default` (`0.45, 0.20, 0.35`) | **`0.2161`** | **`0.6320`** | `0.0916` | `0.9009` |
| `registry_prior` | `0.2161` | `0.6324` | `0.1000` | `0.9038` |
| `query_adaptive_dynamic` (`gain = 0.50`) | `0.2167` | `0.6366` | **`0.0818`** | **`0.3781`** |

### 4.3 Inductive Split Conformal Prediction ($\alpha = 0.05$)

- **Calibrated Non-Conformity Quantile ($\hat{q}$):** `0.8159`
- **Empirical Test Coverage:** `94.58%` (target `95.0%`)
- **Mean Interval Width:** `0.9841`
- **Human-Review Abstention Rate:** `96.67%`

> **Scientific Disclosure:** Under strict temporal isolation, precedent similarity/recency confidence scores do not beat the historical base rate (`Brier = 0.2041`) as probability predictors on this single-firm corpus, and distribution-free conformal bounds trigger `ABSTAIN_FOR_HUMAN_REVIEW` on `96.7%` of cases.

---

## 5. Limitations & Audit Scope
1. **Single-Company Corpus:** All `2,080` records cover Apple Inc. disclosures (`2023–2026`); multi-company generalization beyond the 24-query MultiCorp routing test remains future work.
2. **Human Evaluation:** `evaluation/artifacts/blind_human_eval_packet.json` is generated and leakage-free, while `evaluation/artifacts/human_eval_scoring_template.csv` currently has `0` human-scored rows.
3. **Prior Prototype Retractions:** Legacy claims (`nDCG > 1.0`, `0.999` self-retrieval Recall@5, `+95.9%` longitudinal Brier gain, simulated `p = 0.0`, Fleiss' $\kappa = 0.5088$, and `q_hat = 0.284`) remain formally retracted per `MARS_PUBLICATION_EVIDENCE_AUDIT.md`.
