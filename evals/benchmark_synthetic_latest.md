# Policy Tong I1 Benchmark Report (i1-synthetic-s1-s4-v1)

- **Dataset Type**: `synthetic`
- **Provider Mode**: `stub`
- **Sample Size**: `15`
- **Overall Status**: `PASS`
- **Note**: 完全虚构的隔离模拟评测集（S1–S4，模拟甲/乙/丙区），仅用于程序回归与基线度量，不代表海南真实政策效果。

## Summary Metrics

| Metric | Result |
|---|---|
| Recall@5 | 100.0% (12/12) |
| Recall@20 | 100.0% (12/12) |
| MRR | 0.9167 |
| Critical Evidence Completeness (关键证据完整率) | 100.0% (12/12) |
| Citation Support Rate (引用支持率) | 100.0% (32/32) (ungrounded=0) |
| Expected Kind Match Rate | 100.0% (15/15) |
| First-Event Latency (ms) | mean=0.03, P50=0.03, P95=0.04 |
| Total Latency (ms) | mean=29.54, P50=37.11, P95=39.5 |

## Per-Case Trace

| Case | Expected | Actual | Recall@5 | MRR | Critical Complete | Supported Items | First Event (ms) | Total (ms) | Status |
|---|---|---|---|---|---|---|---|---|---|
| Q01 | answer | answer | True | 1.0 | True | 4/4 | 0.03 | 36.08 | PASS |
| Q02 | answer | answer | True | 1.0 | True | 2/2 | 0.03 | 37.59 | PASS |
| Q03 | answer | answer | True | 1.0 | True | 2/2 | 0.03 | 37.0 | PASS |
| Q04 | clarify | clarify | True | 1.0 | True | 3/3 | 0.03 | 37.89 | PASS |
| Q05 | answer | answer | True | 1.0 | True | 3/3 | 0.04 | 34.83 | PASS |
| Q06 | answer | answer | True | 1.0 | True | 3/3 | 0.02 | 37.59 | PASS |
| Q07 | answer | answer | True | 1.0 | True | 3/3 | 0.03 | 38.02 | PASS |
| Q08 | answer | answer | True | 1.0 | True | 2/2 | 0.03 | 37.11 | PASS |
| Q09 | clarify | clarify | N/A | N/A | N/A | 0/0 | 0.03 | 0.1 | PASS |
| Q10 | answer | answer | True | 1.0 | True | 1/1 | 0.03 | 14.34 | PASS |
| Q12 | answer | answer | True | 0.5 | True | 1/1 | 0.03 | 37.12 | PASS |
| Q13 | answer | answer | True | 0.5 | True | 1/1 | 0.04 | 37.43 | PASS |
| Q14 | answer | answer | True | 1.0 | True | 1/1 | 0.02 | 14.07 | PASS |
| Q15 | insufficient | insufficient | N/A | N/A | N/A | 0/0 | 0.02 | 0.98 | PASS |
| Q20 | answer | answer | N/A | N/A | N/A | 6/6 | 0.03 | 42.97 | PASS |
