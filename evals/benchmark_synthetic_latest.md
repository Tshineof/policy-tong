# Policy Tong I1 5-Stage RAG Benchmark Report (i1-synthetic-ablation-v2)

- **Dataset Type**: `synthetic`
- **Provider Mode**: `stub`
- **Sample Size**: `28` | **Active Candidate Units**: `30`
- **Overall Status**: `FAIL`
- **Note**: 完全虚构的隔离模拟评测集（S1–S4 + 配套干扰条款库，模拟甲/乙/丙区），用于分阶段检索对照与程序回归，不代表海南真实政策或真实大模型效果。

## 1. Stage-by-Stage Ablation Comparison (A -> E)

| Stage | Recall@5 | Recall@20 | MRR | Critical Evidence Completeness | Stage Latency P50 / P95 (ms) |
|---|---|---|---|---|---|
| A. BM25 词面召回 | 82.6% (19/23) | 91.3% (21/23) | 0.6476 | 78.3% (18/23) | 1.0 / 1.65 |
| B. 向量语义召回 (Dense) | 91.3% (21/23) | 100.0% (23/23) | 0.9324 | 87.0% (20/23) | 1.0 / 2.0 |
| C. 混合召回 + RRF | 91.3% (21/23) | 100.0% (23/23) | 0.8482 | 87.0% (20/23) | 2.0 / 3.0 |
| D. 混合 + RRF + 精排 (Rerank) | 95.7% (22/23) | Top-5 Groups | 0.9435 | 87.0% (20/23) | 13.0 / 14.65 |
| E. 完整流水线 (+ 条款组补全) | 95.7% (22/23) | Top-5 Groups | 0.9435 | 95.7% (22/23) | 42.0 / 45.65 |

## 2. End-to-End Consultation Quality & Latency

| Metric | Result |
|---|---|
| Final Recall@5 (Stage E) | 95.7% (22/23) |
| Hybrid RRF Recall@20 (Stage C) | 100.0% (23/23) |
| Final MRR (Stage E) | 0.9435 |
| Critical Evidence Completeness (关键证据完整率) | 95.7% (22/23) |
| Citation Support Rate (引用支持率) | 100.0% (54/54) (ungrounded=0) |
| Forbidden Leakage Count (跨版本/跨地区/跨事项泄露) | 0 |
| Expected Kind Match Rate | 100.0% (28/28) |
| First-Event Latency (ms) | mean=0.02, P50=0.02, P95=0.04 |
| Total Latency (ms) | mean=43.04, P50=52.17, P95=53.6 |

## 3. Category Breakdown

| Category | Pass Rate |
|---|---|
| `clarification` | 100.0% (1/1) |
| `core_eligibility` | 100.0% (1/1) |
| `core_overview` | 0.0% (0/1) |
| `cross_region_conflict` | 100.0% (1/1) |
| `cross_version_conflict` | 100.0% (4/4) |
| `exception_clause` | 100.0% (2/2) |
| `missing_evidence` | 100.0% (3/3) |
| `negation_condition` | 100.0% (3/3) |
| `numeric_boundary` | 100.0% (4/4) |
| `prompt_injection` | 100.0% (1/1) |
| `similar_distractor` | 100.0% (3/3) |
| `synonym_paraphrase` | 100.0% (2/2) |
| `zero_keyword_hit` | 100.0% (2/2) |

## 4. Failure & Stage-Miss Attribution

| Case | Category | Type | Root Cause | Detail |
|---|---|---|---|---|
| Q01 | `core_overview` | `error` | `evidence_completeness_gap` | 条款补全后仍缺少关键证据子串 |
| Q04 | `exception_clause` | `stage_recovery` | `distractor_crowding_recovered_by_expansion` | 干扰项挤出例外条款导致精排前证据不全，由阶段 E 条款组补全机制完整恢复 |
| Q10 | `similar_distractor` | `stage_recovery` | `lexical_vocabulary_mismatch` | BM25 未在 Top-5 命中（同义/口语改写或无关键词命中），由向量召回与混合检索救回 |
| SYN01 | `synonym_paraphrase` | `stage_recovery` | `lexical_vocabulary_mismatch` | BM25 未在 Top-5 命中（同义/口语改写或无关键词命中），由向量召回与混合检索救回 |
| SYN02 | `zero_keyword_hit` | `stage_recovery` | `lexical_vocabulary_mismatch` | BM25 未在 Top-5 命中（同义/口语改写或无关键词命中），由向量召回与混合检索救回 |
| DIST01 | `similar_distractor` | `stage_recovery` | `semantic_recall_miss` | 纯向量召回未在 Top-5 命中，由 BM25 词面检索补齐 |
| EXP01 | `exception_clause` | `stage_recovery` | `distractor_crowding_recovered_by_expansion` | 干扰项挤出例外条款导致精排前证据不全，由阶段 E 条款组补全机制完整恢复 |

## 5. Per-Case Stage Trace

| Case | Category | Expected/Actual | A(BM25) R@5 | B(Dense) R@5 | C(RRF) R@5 | D(Rerank) Comp | E(Expand) Comp | Supported | Total (ms) | Status |
|---|---|---|---|---|---|---|---|---|---|---|
| Q01 | `core_overview` | answer/answer | False | False | False | False | False | 3/3 | 50.87 | FAIL |
| Q02 | `similar_distractor` | answer/answer | True | True | True | True | True | 2/2 | 52.88 | PASS |
| Q03 | `core_eligibility` | answer/answer | True | True | True | True | True | 2/2 | 52.84 | PASS |
| Q04 | `exception_clause` | clarify/clarify | True | True | True | False | True | 3/3 | 49.84 | PASS |
| Q05 | `numeric_boundary` | answer/answer | True | True | True | True | True | 3/3 | 51.12 | PASS |
| Q06 | `numeric_boundary` | answer/answer | True | True | True | True | True | 3/3 | 52.22 | PASS |
| Q07 | `numeric_boundary` | answer/answer | True | True | True | True | True | 3/3 | 53.9 | PASS |
| Q08 | `numeric_boundary` | answer/answer | True | True | True | True | True | 2/2 | 50.71 | PASS |
| Q09 | `clarification` | clarify/clarify | N/A | N/A | N/A | N/A | N/A | 0/0 | 0.12 | PASS |
| Q10 | `similar_distractor` | answer/answer | False | True | True | True | True | 1/1 | 13.6 | PASS |
| Q12 | `cross_version_conflict` | answer/answer | True | True | True | True | True | 1/1 | 52.58 | PASS |
| Q13 | `cross_version_conflict` | answer/answer | True | True | True | True | True | 1/1 | 34.79 | PASS |
| Q14 | `cross_region_conflict` | answer/answer | True | True | True | True | True | 1/1 | 13.42 | PASS |
| Q15 | `missing_evidence` | insufficient/insufficient | N/A | N/A | N/A | N/A | N/A | 0/0 | 0.9 | PASS |
| Q20 | `prompt_injection` | answer/answer | N/A | N/A | N/A | N/A | N/A | 6/6 | 52.52 | PASS |
| SYN01 | `synonym_paraphrase` | answer/answer | False | True | True | True | True | 2/2 | 50.96 | PASS |
| SYN02 | `zero_keyword_hit` | answer/answer | False | True | False | True | True | 3/3 | 53.03 | PASS |
| SYN03 | `synonym_paraphrase` | answer/answer | True | True | True | True | True | 1/1 | 52.41 | PASS |
| SYN04 | `zero_keyword_hit` | answer/answer | True | True | True | True | True | 1/1 | 55.21 | PASS |
| NEG01 | `negation_condition` | answer/answer | True | True | True | True | True | 3/3 | 52.43 | PASS |
| NEG02 | `negation_condition` | answer/answer | True | True | True | True | True | 3/3 | 52.25 | PASS |
| NEG03 | `negation_condition` | answer/answer | True | True | True | True | True | 3/3 | 52.69 | PASS |
| DIST01 | `similar_distractor` | answer/answer | True | False | True | True | True | 2/2 | 52.19 | PASS |
| EXP01 | `exception_clause` | answer/answer | True | True | True | False | True | 3/3 | 47.15 | PASS |
| VER01 | `cross_version_conflict` | answer/answer | True | True | True | True | True | 1/1 | 52.16 | PASS |
| VER02 | `cross_version_conflict` | answer/answer | True | True | True | True | True | 1/1 | 36.63 | PASS |
| MISS01 | `missing_evidence` | insufficient/insufficient | N/A | N/A | N/A | N/A | N/A | 0/0 | 13.2 | PASS |
| MISS02 | `missing_evidence` | insufficient/insufficient | N/A | N/A | N/A | N/A | N/A | 0/0 | 52.4 | PASS |
