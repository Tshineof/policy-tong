"""Independent, reproducible RAG & Consultation Benchmark Runner for Policy Tong I1.

Measures:
- Recall@5 / Recall@20 (over hybrid RRF candidates & post-expansion groups)
- MRR (Mean Reciprocal Rank of first expected evidence group in RRF output)
- Critical Evidence Completeness Rate (关键证据完整率)
- Citation Support Rate (引用支持率) & ungrounded item count
- Expected Kind Accuracy (answer / clarify / insufficient)
- End-to-end latency (P50 / P95 / mean) & first-event latency

Strictly separates `synthetic` vs `real` datasets and never fabricates metrics
when sample size / denominator is 0 (reports `N/A`).
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SERVER_ROOT = REPO_ROOT / "server"
for p in (str(REPO_ROOT), str(SERVER_ROOT)):
    if p not in sys.path:
        sys.path.insert(0, p)

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from app.consult.service import stream_consultation  # noqa: E402
from app.consult.templates import classify_matter_and_purpose, detect_region_from_text  # noqa: E402
from app.core.clock import set_clock_override  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.winloop import run_async  # noqa: E402
from app.retrieval.service import hybrid_retrieve  # noqa: E402


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * (pct / 100.0)
    lo = math.floor(k)
    hi = math.ceil(k)
    if lo == hi:
        return round(ordered[int(k)], 2)
    return round(ordered[lo] * (hi - k) + ordered[hi] * (k - lo), 2)


def _format_ratio(num: int, den: int) -> dict[str, Any]:
    if den == 0:
        return {"numerator": 0, "denominator": 0, "rate": None, "display": "N/A (0/0)"}
    rate = num / den
    return {
        "numerator": num,
        "denominator": den,
        "rate": round(rate, 4),
        "display": f"{rate * 100:.1f}% ({num}/{den})",
    }


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


async def run_benchmark(dataset_path: Path, database_url: str | None = None) -> dict[str, Any]:
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    dataset_type = str(dataset.get("dataset_type", "synthetic"))
    if dataset_type not in ("synthetic", "real"):
        raise ValueError(f"Unsupported dataset_type: {dataset_type}")

    settings = get_settings()
    target_db = database_url or settings.test_database_url
    cases: list[dict[str, Any]] = list(dataset.get("cases", []))

    if not cases:
        return {
            "dataset_id": dataset.get("dataset_id", dataset_path.stem),
            "dataset_type": dataset_type,
            "disclaimer": dataset.get("disclaimer", ""),
            "provider_mode": settings.provider_mode,
            "sample_size": 0,
            "metrics": {
                "recall_at_5": _format_ratio(0, 0),
                "recall_at_20": _format_ratio(0, 0),
                "mrr": None,
                "critical_evidence_completeness": _format_ratio(0, 0),
                "citation_support_rate": _format_ratio(0, 0),
                "ungrounded_items": 0,
                "kind_match_rate": _format_ratio(0, 0),
                "latency_ms": {"mean": None, "p50": None, "p95": None},
                "first_event_ms": {"mean": None, "p50": None, "p95": None},
            },
            "cases": [],
            "status": "NO_SAMPLES",
        }

    engine = create_async_engine(target_db, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    try:
        default_clock = _parse_iso_utc(dataset.get("default_as_of_iso"))
        set_clock_override(default_clock)

        # Seed isolated test DB ONLY for synthetic datasets (NEVER touch real data!)
        if dataset_type == "synthetic" and dataset.get("seed_mode"):
            from tests.fixtures.mock_corpus import seed_mock_environment

            async with factory() as db:
                await seed_mock_environment(db, factory, mode=str(dataset["seed_mode"]))

        recall5_num = recall5_den = 0
        recall20_num = recall20_den = 0
        mrr_scores: list[float] = []
        comp_num = comp_den = 0
        cit_sup_num = cit_sup_den = 0
        ungrounded_total = 0
        kind_num = kind_den = 0
        total_latencies: list[float] = []
        first_event_latencies: list[float] = []
        case_rows: list[dict[str, Any]] = []

        for case in cases:
            case_clock = _parse_iso_utc(case.get("as_of_iso")) or default_clock
            set_clock_override(case_clock)

            question = str(case["question"])
            region = str(case.get("region", "TEST_A"))
            expected_kind = str(case["expected_kind"])
            expected_groups: list[str] = list(case.get("expected_groups", []))
            required_subs: list[str] = list(case.get("required_evidence_substrings", []))

            async with factory() as db:
                # 1. Measure pure retrieval ranking (Recall@K & MRR) when expected_groups defined
                effective_region = detect_region_from_text(
                    question, region, demo_mode=(dataset_type == "synthetic")
                )
                matter_code, _purpose, _clarify = classify_matter_and_purpose(question, {})
                r_trace = await hybrid_retrieve(
                    db,
                    query=question,
                    region_code=effective_region,
                    matter_code=matter_code,
                )

                rrf_group_order: list[str] = []
                for h in r_trace.fused_hits:
                    gid = str(h["group_id"])
                    if gid not in rrf_group_order:
                        rrf_group_order.append(gid)

                case_recall5: bool | None = None
                case_recall20: bool | None = None
                case_mrr: float | None = None
                if expected_groups:
                    top5 = set(rrf_group_order[:5])
                    top20 = set(rrf_group_order[:20])
                    exp_set = set(expected_groups)
                    case_recall5 = exp_set.issubset(top5)
                    case_recall20 = exp_set.issubset(top20)
                    recall5_den += 1
                    recall20_den += 1
                    if case_recall5:
                        recall5_num += 1
                    if case_recall20:
                        recall20_num += 1

                    first_rank: int | None = None
                    for idx, gid in enumerate(rrf_group_order, start=1):
                        if gid in exp_set:
                            first_rank = idx
                            break
                    case_mrr = round(1.0 / first_rank, 4) if first_rank is not None else 0.0
                    mrr_scores.append(case_mrr)

                # 2. Measure end-to-end consultation SSE pipeline
                t0 = time.perf_counter()
                first_ev_ms: float | None = None
                evidence_excerpts: list[str] = []
                result_payload: dict[str, Any] | None = None
                saw_done = False

                gen = stream_consultation(
                    db,
                    request_id=uuid.uuid4(),
                    turn=1,
                    region=region,
                    subject="self",
                    question=question,
                    facts_in={},
                    asked_slots_in=[],
                    reply=None,
                )
                async for raw_frame in gen:
                    now_ms = round((time.perf_counter() - t0) * 1000, 2)
                    if first_ev_ms is None:
                        first_ev_ms = now_ms
                    ev_name = None
                    ev_data = None
                    for line in raw_frame.strip().splitlines():
                        if line.startswith("event: "):
                            ev_name = line[7:]
                        elif line.startswith("data: "):
                            ev_data = json.loads(line[6:])
                    if ev_name == "evidence" and isinstance(ev_data, dict):
                        evidence_excerpts.append(str(ev_data.get("excerpt", "")))
                    elif ev_name == "result" and isinstance(ev_data, dict):
                        result_payload = ev_data
                    elif ev_name == "done":
                        saw_done = True

                total_ms = round((time.perf_counter() - t0) * 1000, 2)
                total_latencies.append(total_ms)
                if first_ev_ms is not None:
                    first_event_latencies.append(first_ev_ms)

                actual_kind = result_payload["kind"] if result_payload else "error"
                kind_ok = saw_done and actual_kind == expected_kind
                kind_den += 1
                if kind_ok:
                    kind_num += 1

                # Critical evidence completeness
                case_complete: bool | None = None
                if required_subs:
                    joined_excerpts = "\n".join(evidence_excerpts)
                    case_complete = all(sub in joined_excerpts for sub in required_subs)
                    comp_den += 1
                    if case_complete:
                        comp_num += 1

                # Citation support rate over all emitted items
                items = result_payload.get("items", []) if result_payload else []
                cit_ids_present = {
                    str(c["id"]) for c in (result_payload.get("citations", []) if result_payload else [])
                }
                case_supported = 0
                for it in items:
                    cit_sup_den += 1
                    c_refs = it.get("citation_ids", [])
                    cl_refs = it.get("claim_ids", [])
                    if c_refs and cl_refs and all(str(cid) in cit_ids_present for cid in c_refs):
                        cit_sup_num += 1
                        case_supported += 1
                    else:
                        ungrounded_total += 1

                case_rows.append(
                    {
                        "case_id": case["case_id"],
                        "as_of": case_clock.isoformat() if case_clock else None,
                        "expected_kind": expected_kind,
                        "actual_kind": actual_kind,
                        "kind_ok": kind_ok,
                        "expected_groups": expected_groups,
                        "retrieved_rrf_groups": rrf_group_order[:5],
                        "recall_at_5": case_recall5,
                        "recall_at_20": case_recall20,
                        "mrr": case_mrr,
                        "critical_complete": case_complete,
                        "supported_items": case_supported,
                        "total_items": len(items),
                        "bm25_ms": r_trace.bm25_ms,
                        "dense_ms": r_trace.dense_ms,
                        "rerank_ms": r_trace.rerank_ms,
                        "first_event_ms": first_ev_ms,
                        "total_ms": total_ms,
                        "status": (
                            "PASS"
                            if kind_ok and (case_complete is not False) and (case_recall5 is not False)
                            else "FAIL"
                        ),
                    }
                )

        return {
            "dataset_id": dataset.get("dataset_id", dataset_path.stem),
            "dataset_type": dataset_type,
            "disclaimer": dataset.get("disclaimer", ""),
            "provider_mode": settings.provider_mode,
            "sample_size": len(cases),
            "metrics": {
                "recall_at_5": _format_ratio(recall5_num, recall5_den),
                "recall_at_20": _format_ratio(recall20_num, recall20_den),
                "mrr": round(statistics.mean(mrr_scores), 4) if mrr_scores else None,
                "critical_evidence_completeness": _format_ratio(comp_num, comp_den),
                "citation_support_rate": _format_ratio(cit_sup_num, cit_sup_den),
                "ungrounded_items": ungrounded_total,
                "kind_match_rate": _format_ratio(kind_num, kind_den),
                "latency_ms": {
                    "mean": round(statistics.mean(total_latencies), 2) if total_latencies else None,
                    "p50": _percentile(total_latencies, 50),
                    "p95": _percentile(total_latencies, 95),
                },
                "first_event_ms": {
                    "mean": round(statistics.mean(first_event_latencies), 2)
                    if first_event_latencies
                    else None,
                    "p50": _percentile(first_event_latencies, 50),
                    "p95": _percentile(first_event_latencies, 95),
                },
            },
            "cases": case_rows,
            "status": "PASS" if all(r["status"] == "PASS" for r in case_rows) else "FAIL",
        }
    finally:
        set_clock_override(None)
        await engine.dispose()


def render_markdown(report: dict[str, Any]) -> str:
    m = report["metrics"]
    lines = [
        f"# Policy Tong I1 Benchmark Report ({report['dataset_id']})",
        "",
        f"- **Dataset Type**: `{report['dataset_type']}`",
        f"- **Provider Mode**: `{report['provider_mode']}`",
        f"- **Sample Size**: `{report['sample_size']}`",
        f"- **Overall Status**: `{report['status']}`",
        f"- **Note**: {report['disclaimer']}",
        "",
        "## Summary Metrics",
        "",
        "| Metric | Result |",
        "|---|---|",
        f"| Recall@5 | {m['recall_at_5']['display']} |",
        f"| Recall@20 | {m['recall_at_20']['display']} |",
        f"| MRR | {m['mrr'] if m['mrr'] is not None else 'N/A'} |",
        f"| Critical Evidence Completeness (关键证据完整率) | {m['critical_evidence_completeness']['display']} |",
        f"| Citation Support Rate (引用支持率) | {m['citation_support_rate']['display']} (ungrounded={m['ungrounded_items']}) |",
        f"| Expected Kind Match Rate | {m['kind_match_rate']['display']} |",
        f"| First-Event Latency (ms) | mean={m['first_event_ms']['mean']}, P50={m['first_event_ms']['p50']}, P95={m['first_event_ms']['p95']} |",
        f"| Total Latency (ms) | mean={m['latency_ms']['mean']}, P50={m['latency_ms']['p50']}, P95={m['latency_ms']['p95']} |",
        "",
    ]
    if report["cases"]:
        lines.extend(
            [
                "## Per-Case Trace",
                "",
                "| Case | Expected | Actual | Recall@5 | MRR | Critical Complete | Supported Items | First Event (ms) | Total (ms) | Status |",
                "|---|---|---|---|---|---|---|---|---|---|",
            ]
        )
        for r in report["cases"]:
            lines.append(
                f"| {r['case_id']} | {r['expected_kind']} | {r['actual_kind']} | "
                f"{r['recall_at_5'] if r['recall_at_5'] is not None else 'N/A'} | "
                f"{r['mrr'] if r['mrr'] is not None else 'N/A'} | "
                f"{r['critical_complete'] if r['critical_complete'] is not None else 'N/A'} | "
                f"{r['supported_items']}/{r['total_items']} | "
                f"{r['first_event_ms']} | {r['total_ms']} | {r['status']} |"
            )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Policy Tong I1 Reproducible Benchmark Runner")
    parser.add_argument(
        "--dataset",
        default=str(REPO_ROOT / "evals" / "datasets" / "synthetic_i1.json"),
        help="Path to dataset JSON (synthetic or real)",
    )
    parser.add_argument("--database-url", default=None, help="Override isolated test database URL")
    parser.add_argument("--out-json", default=None, help="Optional JSON report output path")
    parser.add_argument("--out-md", default=None, help="Optional Markdown report output path")
    args = parser.parse_args()

    report = run_async(run_benchmark(Path(args.dataset), database_url=args.database_url))
    md = render_markdown(report)
    print(md)

    if args.out_json:
        Path(args.out_json).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if args.out_md:
        Path(args.out_md).write_text(md, encoding="utf-8")

    if report["status"] == "FAIL":
        sys.exit(1)


if __name__ == "__main__":
    main()
