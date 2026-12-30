"""Independent, reproducible 5-stage RAG & Consultation Benchmark Runner for Policy Tong I1.

Ablation Stages Compared:
- A: BM25 lexical recall
- B: Dense vector recall (pgvector cosine)
- C: Hybrid recall + RRF fusion
- D: Hybrid + RRF + Rerank (group representatives before expansion)
- E: Hybrid + RRF + Rerank + Group Expansion (full I1 evidence assembly)

Metrics:
- Recall@5 / Recall@20
- MRR (Mean Reciprocal Rank of first expected evidence group)
- Critical Evidence Completeness Rate (关键证据完整率)
- Citation Support Rate (引用支持率) & ungrounded items
- Expected Kind Accuracy (answer / clarify / insufficient)
- Forbidden Leakage Count (cross-version / cross-region / cross-matter leaks)
- Latency (mean / P50 / P95) for every stage + first-event & total consultation latency
- Root-Cause Failure & Stage-Miss Attribution

Strictly separates `synthetic` vs `real` datasets and NEVER fabricates metrics when N=0.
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

from sqlalchemy import select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from app.consult.service import stream_consultation  # noqa: E402
from app.consult.templates import classify_matter_and_purpose, detect_region_from_text  # noqa: E402
from app.core.clock import set_clock_override  # noqa: E402
from app.core.config import get_settings  # noqa: E402
from app.core.winloop import run_async  # noqa: E402
from app.db.models import (  # noqa: E402
    Claim,
    ClaimEvidence,
    Evidence,
    RetrievalSet,
    RetrievalUnit,
    RuleGroup,
    Segment,
)
from app.providers.base import RerankResultItem  # noqa: E402
from app.providers.registry import ProviderBundle, get_provider_bundle, set_provider_bundle_override  # noqa: E402
from app.providers.stub import StubEmbeddingProvider  # noqa: E402
from app.retrieval.service import hybrid_retrieve, tokenize_zh  # noqa: E402

# Supplementary benign distractor clauses for synthetic ranking evaluation (>20 candidate units in TEST_A)
SYNTHETIC_DISTRACTOR_CLAUSES: list[tuple[str, str]] = [
    ("dist_material_01", "甲区物业费办理材料说明：申请人提交基础身份核验及物业费缴费凭证原件。"),
    ("dist_material_02", "甲区物业费缴费发票要求：需提供本年度合规物业服务费机打票据。"),
    ("dist_sla_01", "甲区物业费审核办结时限：材料齐全的业务原则上在三个工作日内反馈审核结果。"),
    ("dist_sla_02", "甲区物业费资金到账时效：审核通过后资金划转至申请人绑定的一类储蓄账户。"),
    ("dist_appt_01", "甲区物业费线下预约须知：如需窗口咨询可提前通过政务大厅排号系统预约时段。"),
    ("dist_sms_01", "甲区物业费进度短信提醒：业务受理及办结状态将通过政务短信平台推送。"),
    ("dist_bank_01", "甲区公积金储蓄卡绑定说明：提取资金仅支持划入本人名下合作银行借记卡。"),
    ("dist_auth_01", "甲区政务服务实名认证指引：线上办理前须完成人脸识别实名等级核验。"),
    ("dist_proxy_01", "甲区委托代办公证说明：确需他人代为提交纸质件的应附有效授权委托书。"),
    ("dist_cancel_01", "甲区提取申请撤回指引：资金尚未划转前可在办理进度页发起撤回申请。"),
    ("dist_archive_01", "甲区电子档案留存说明：系统自动归档已受理业务的电子回单供后续查询。"),
    ("dist_pwd_01", "甲区公积金个人账户密码重置指南：遗忘登录密码可通过实名认证通道重置。"),
    ("dist_info_01", "甲区个人缴存明细打印指引：支持在线下载带电子签章的公积金缴存证明。"),
    ("dist_loan_repay_01", "甲区专项贷款月冲还贷签约指南：办理按月对冲还贷需另行签订委托协议。"),
    ("dist_loan_prepay_01", "甲区专项贷款提前还款预约说明：提前部分还款需关注还款日历与扣款批次。"),
    ("dist_house_cert_01", "甲区不动产权证信息核验说明：系统支持联网比对不动产登记基础字段。"),
    ("dist_spouse_cert_01", "甲区婚姻登记信息共享说明：配偶关系支持通过民政数据共享接口辅助核验。"),
    ("dist_notice_01", "甲区物业费政策宣传口径说明：具体执行细则以最新正式公告文本为准。"),
]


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


def _latency_stats(values: list[float]) -> dict[str, float | None]:
    if not values:
        return {"mean": None, "p50": None, "p95": None}
    return {
        "mean": round(statistics.mean(values), 2),
        "p50": _percentile(values, 50),
        "p95": _percentile(values, 95),
    }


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


def _dedup_groups(hits: list[dict[str, Any]]) -> list[str]:
    order: list[str] = []
    for h in hits:
        gid = str(h.get("group_id", ""))
        if gid and gid not in order:
            order.append(gid)
    return order


def _stage_metrics_for_case(
    *,
    group_order: list[str],
    top5_texts: list[str],
    expected_groups: list[str],
    required_subs: list[str],
) -> dict[str, Any]:
    recall5: bool | None = None
    recall20: bool | None = None
    mrr: float | None = None
    if expected_groups:
        exp_set = set(expected_groups)
        recall5 = exp_set.issubset(set(group_order[:5]))
        recall20 = exp_set.issubset(set(group_order[:20]))
        first_rank = next(
            (idx for idx, gid in enumerate(group_order, start=1) if gid in exp_set), None
        )
        mrr = round(1.0 / first_rank, 4) if first_rank is not None else 0.0

    complete: bool | None = None
    if required_subs:
        joined = "\n".join(top5_texts)
        complete = all(sub in joined for sub in required_subs)

    return {
        "recall_at_5": recall5,
        "recall_at_20": recall20,
        "mrr": mrr,
        "critical_complete": complete,
        "top5_groups": group_order[:5],
    }


async def _inject_benign_distractors(
    db: AsyncSession,
    *,
    revision_id: uuid.UUID,
    source_id: uuid.UUID,
) -> int:
    """Add 18 benign, non-contradicting synthetic clauses into S1's active set so candidate pool > 20."""
    rset = (
        await db.execute(
            select(RetrievalSet).where(
                RetrievalSet.revision_id == revision_id, RetrievalSet.state == "active"
            )
        )
    ).scalar_one()

    emb = StubEmbeddingProvider()
    texts_to_embed: list[str] = []
    entries: list[tuple[str, str, Segment]] = []
    for idx, (gid, clause_text) in enumerate(SYNTHETIC_DISTRACTOR_CLAUSES, start=100):
        seg = Segment(
            source_id=source_id,
            ordinal=idx,
            page=2,
            section="配套指引",
            paragraph=idx,
            text=clause_text,
        )
        db.add(seg)
        entries.append((gid, clause_text, seg))
        texts_to_embed.append(
            f"标题：【模拟测试】甲区物业费配套指引\n地区：TEST_A 事项：property_fee\n"
            f"章节：配套指引\n原文：{clause_text}\n结论：{clause_text}"
        )
    await db.flush()

    vectors = await emb.embed_texts(texts_to_embed)
    for (gid, clause_text, seg), canonical, vec in zip(
        entries, texts_to_embed, vectors, strict=True
    ):
        ev = Evidence(
            segment_id=seg.id,
            start_cp=0,
            end_cp=len(clause_text),
            quote=clause_text,
            quote_hash=f"dist_q_{gid}",
        )
        db.add(ev)
        await db.flush()

        cl = Claim(
            revision_id=revision_id,
            slot="step",
            subject="applicant",
            scope="TEST_A:property_fee",
            text=clause_text,
            kind="direct",
            critical=False,
            risk="p4_direct",
            content_hash=f"dist_ch_{gid}",
            decision="approved",
            group_id=gid,
        )
        db.add(cl)
        await db.flush()

        db.add(ClaimEvidence(claim_id=cl.id, evidence_id=ev.id, relation="supports"))
        db.add(
            RuleGroup(
                revision_id=revision_id,
                group_id=gid,
                rule_key=None,
                rule_version=None,
                required_claim_ids=[str(cl.id)],
                required_evidence_ids=[str(ev.id)],
                reviewed_hash=f"dist_rg_{gid}",
            )
        )
        db.add(
            RetrievalUnit(
                set_id=rset.id,
                unit_id=f"u_{gid}",
                group_id=gid,
                claim_id=cl.id,
                evidence_ids=[str(ev.id)],
                canonical_text=canonical,
                tokens=tokenize_zh(canonical),
                text_hash=f"dist_th_{gid}",
                embedding=vec,
                embedding_model=emb.model_id,
                embedding_version=emb.version,
            )
        )
    await db.commit()
    return len(entries)


async def _apply_exception_pushed_out(
    db: AsyncSession, *, revision_id: uuid.UUID
) -> Any:
    """Push S1's loan exception unit outside top-20 recall to test Stage E group_expansion recovery."""
    rset = (
        await db.execute(
            select(RetrievalSet).where(
                RetrievalSet.revision_id == revision_id, RetrievalSet.state == "active"
            )
        )
    ).scalar_one()
    loan_units = (
        await db.execute(
            select(RetrievalUnit)
            .where(RetrievalUnit.set_id == rset.id, RetrievalUnit.group_id == "loan")
            .order_by(RetrievalUnit.unit_id)
        )
    ).scalars().all()
    main_u = next(u for u in loan_units if "无未结清专项贷款可以申请" in u.canonical_text)
    exc_u = next(u for u in loan_units if "三期" in u.canonical_text)

    exc_u.tokens = ["unrelated_placeholder_token"]
    exc_u.embedding = [0.0] * 1023 + [1.0]

    emb = StubEmbeddingProvider()
    dist_vec = (await emb.embed_texts(["有贷款 提取后余额刚够还三期 专项贷款"]))[0]
    main_u.embedding = dist_vec
    for i in range(22):
        db.add(
            RetrievalUnit(
                set_id=rset.id,
                unit_id=f"u_push_dist_{i:03d}",
                group_id=f"push_dist_{i:03d}",
                claim_id=main_u.claim_id,
                evidence_ids=[],
                canonical_text=f"干扰项 {i} 专项贷款 余额 三期 物业费",
                tokens=["干扰项", "专项贷款", "余额", "三期", "物业费"],
                text_hash=f"push_dh_{i}",
                embedding=dist_vec,
                embedding_model=emb.model_id,
                embedding_version=emb.version,
            )
        )
    await db.commit()

    class FocusedMainReranker:
        model_id = "bench-e18-rerank"

        async def rerank(
            self, query: str, documents: list[str], top_n: int | None = None
        ) -> list[RerankResultItem]:
            scored = [
                RerankResultItem(
                    index=idx,
                    score=0.99 if "无未结清专项贷款可以申请" in doc else round(0.2 - idx * 0.001, 6),
                )
                for idx, doc in enumerate(documents)
            ]
            scored.sort(key=lambda x: -x.score)
            return scored[:top_n] if top_n is not None else scored

    return FocusedMainReranker()


async def _corrupt_exception_evidence(db: AsyncSession, *, revision_id: uuid.UUID) -> None:
    rset = (
        await db.execute(
            select(RetrievalSet).where(
                RetrievalSet.revision_id == revision_id, RetrievalSet.state == "active"
            )
        )
    ).scalar_one()
    loan_units = (
        await db.execute(
            select(RetrievalUnit).where(
                RetrievalUnit.set_id == rset.id, RetrievalUnit.group_id == "loan"
            )
        )
    ).scalars().all()
    exc_u = next(u for u in loan_units if "三期" in u.canonical_text)
    exc_ev = await db.get(Evidence, uuid.UUID(exc_u.evidence_ids[0]))
    assert exc_ev is not None
    exc_ev.quote = "CORRUPTED_NON_MATCHING_QUOTE"
    await db.commit()


def _attribute_case(
    *,
    stages: dict[str, dict[str, Any]],
    kind_ok: bool,
    actual_kind: str,
    expected_kind: str,
    forbidden_leaked: list[str],
    ungrounded_in_case: int,
) -> list[dict[str, str]]:
    """Classify end-to-end failures and intermediate stage misses/recoveries."""
    notes: list[dict[str, str]] = []
    if forbidden_leaked:
        notes.append(
            {
                "severity": "error",
                "cause": "forbidden_leakage",
                "detail": f"泄露禁止条款片段: {', '.join(forbidden_leaked)}",
            }
        )
    if ungrounded_in_case > 0:
        notes.append(
            {
                "severity": "error",
                "cause": "ungrounded_citation",
                "detail": f"存在 {ungrounded_in_case} 条无核验引用绑定的输出项",
            }
        )
    if not kind_ok:
        notes.append(
            {
                "severity": "error",
                "cause": "wrong_decision_kind",
                "detail": f"预期 {expected_kind}，实际 {actual_kind}",
            }
        )

    s_a, s_b, s_c, s_d, s_e = (
        stages["A_bm25"],
        stages["B_dense"],
        stages["C_hybrid_rrf"],
        stages["D_rerank"],
        stages["E_group_expansion"],
    )
    if s_e["critical_complete"] is False:
        notes.append(
            {
                "severity": "error",
                "cause": "evidence_completeness_gap",
                "detail": "条款补全后仍缺少关键证据子串",
            }
        )
    if s_a["recall_at_5"] is False and s_b["recall_at_5"] is True:
        notes.append(
            {
                "severity": "stage_recovery",
                "cause": "lexical_vocabulary_mismatch",
                "detail": "BM25 未在 Top-5 命中（同义/口语改写或无关键词命中），由向量召回与混合检索救回",
            }
        )
    elif s_a["critical_complete"] is False and s_b["critical_complete"] is True:
        notes.append(
            {
                "severity": "stage_recovery",
                "cause": "lexical_vocabulary_mismatch",
                "detail": "BM25 关键条款不完整，由向量语义召回补齐",
            }
        )
    if s_b["recall_at_5"] is False and s_a["recall_at_5"] is True:
        notes.append(
            {
                "severity": "stage_recovery",
                "cause": "semantic_recall_miss",
                "detail": "纯向量召回未在 Top-5 命中，由 BM25 词面检索补齐",
            }
        )
    if s_c["recall_at_5"] is True and s_d["recall_at_5"] is False:
        notes.append(
            {
                "severity": "warning",
                "cause": "rerank_demotion",
                "detail": "RRF Top-5 命中但被精排降权",
            }
        )
    if s_d["critical_complete"] is False and s_e["critical_complete"] is True:
        notes.append(
            {
                "severity": "stage_recovery",
                "cause": "distractor_crowding_recovered_by_expansion",
                "detail": "干扰项挤出例外条款导致精排前证据不全，由阶段 E 条款组补全机制完整恢复",
            }
        )
    return notes


async def run_benchmark(dataset_path: Path, database_url: str | None = None) -> dict[str, Any]:
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    dataset_type = str(dataset.get("dataset_type", "synthetic"))
    if dataset_type not in ("synthetic", "real"):
        raise ValueError(f"Unsupported dataset_type: {dataset_type}")

    settings = get_settings()
    target_db = database_url or settings.test_database_url
    cases: list[dict[str, Any]] = list(dataset.get("cases", []))

    stage_keys = ("A_bm25", "B_dense", "C_hybrid_rrf", "D_rerank", "E_group_expansion")
    if not cases:
        empty_stage = {
            "recall_at_5": _format_ratio(0, 0),
            "recall_at_20": _format_ratio(0, 0),
            "mrr": None,
            "critical_evidence_completeness": _format_ratio(0, 0),
            "latency_ms": {"mean": None, "p50": None, "p95": None},
        }
        return {
            "dataset_id": dataset.get("dataset_id", dataset_path.stem),
            "dataset_type": dataset_type,
            "disclaimer": dataset.get("disclaimer", ""),
            "provider_mode": settings.provider_mode,
            "sample_size": 0,
            "candidate_pool_size": 0,
            "stages": {k: dict(empty_stage) for k in stage_keys},
            "metrics": {
                "recall_at_5": _format_ratio(0, 0),
                "recall_at_20": _format_ratio(0, 0),
                "mrr": None,
                "critical_evidence_completeness": _format_ratio(0, 0),
                "citation_support_rate": _format_ratio(0, 0),
                "ungrounded_items": 0,
                "forbidden_leakages": 0,
                "kind_match_rate": _format_ratio(0, 0),
                "latency_ms": {"mean": None, "p50": None, "p95": None},
                "first_event_ms": {"mean": None, "p50": None, "p95": None},
            },
            "category_summary": {},
            "attributions": [],
            "cases": [],
            "status": "NO_SAMPLES",
        }

    engine = create_async_engine(target_db, pool_pre_ping=True)
    factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _seed_base() -> tuple[dict[str, Any], int]:
        from tests.fixtures.mock_corpus import seed_mock_environment

        seed_mode = str(dataset.get("seed_mode", "published_all"))
        base_mode = "published_all" if seed_mode == "published_all_with_distractors" else seed_mode
        async with factory() as sdb:
            seeded = await seed_mock_environment(sdb, factory, mode=base_mode)
            added = 0
            if seed_mode == "published_all_with_distractors" and "S1" in seeded["docs"]:
                added = await _inject_benign_distractors(
                    sdb,
                    revision_id=seeded["docs"]["S1"]["revision_id"],
                    source_id=seeded["docs"]["S1"]["source_id"],
                )
            unit_count = len((await sdb.execute(select(RetrievalUnit.id))).scalars().all())
            _ = added
            return seeded, unit_count

    try:
        default_clock = _parse_iso_utc(dataset.get("default_as_of_iso"))
        set_clock_override(default_clock)

        seeded_base: dict[str, Any] = {}
        candidate_pool_size = 0
        if dataset_type == "synthetic" and dataset.get("seed_mode"):
            seeded_base, candidate_pool_size = await _seed_base()

        # Accumulators per stage
        stage_acc: dict[str, dict[str, Any]] = {
            k: {
                "r5_n": 0,
                "r5_d": 0,
                "r20_n": 0,
                "r20_d": 0,
                "mrrs": [],
                "comp_n": 0,
                "comp_d": 0,
                "latencies": [],
            }
            for k in stage_keys
        }

        cit_sup_num = cit_sup_den = 0
        ungrounded_total = 0
        forbidden_total = 0
        kind_num = kind_den = 0
        total_latencies: list[float] = []
        first_event_latencies: list[float] = []
        case_rows: list[dict[str, Any]] = []
        attributions: list[dict[str, Any]] = []
        cat_stats: dict[str, dict[str, int]] = {}
        dirty_db = False

        for case in cases:
            setup_mode = case.get("setup_mode")
            if dataset_type == "synthetic" and (dirty_db or setup_mode):
                set_provider_bundle_override(None)
                if setup_mode == "s2_only":
                    from tests.fixtures.mock_corpus import seed_mock_environment

                    async with factory() as sdb:
                        await seed_mock_environment(sdb, factory, mode="s2_only")
                    dirty_db = True
                else:
                    seeded_base, _ = await _seed_base()
                    dirty_db = bool(setup_mode)
                    if setup_mode == "exception_pushed_out":
                        async with factory() as sdb:
                            reranker_override = await _apply_exception_pushed_out(
                                sdb, revision_id=seeded_base["docs"]["S1"]["revision_id"]
                            )
                        base_bundle = get_provider_bundle()
                        set_provider_bundle_override(
                            ProviderBundle(
                                review_a=base_bundle.review_a,
                                review_b=base_bundle.review_b,
                                embedding=base_bundle.embedding,
                                rerank=reranker_override,
                                consult=base_bundle.consult,
                            )
                        )
                    elif setup_mode == "corrupted_exception_evidence":
                        async with factory() as sdb:
                            await _corrupt_exception_evidence(
                                sdb, revision_id=seeded_base["docs"]["S1"]["revision_id"]
                            )

            case_clock = _parse_iso_utc(case.get("as_of_iso")) or default_clock
            set_clock_override(case_clock)

            question = str(case["question"])
            region = str(case.get("region", "TEST_A"))
            category = str(case.get("category", "general"))
            expected_kind = str(case["expected_kind"])
            expected_groups: list[str] = list(case.get("expected_groups", []))
            required_subs: list[str] = list(case.get("required_evidence_substrings", []))
            forbidden_subs: list[str] = list(case.get("forbidden_evidence_substrings", []))

            async with factory() as db:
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

                # Evaluate stages A -> E on the exact same retrieval snapshot
                bm25_groups = _dedup_groups(r_trace.bm25_hits)
                bm25_top5_texts = [str(h.get("canonical_text", "")) for h in r_trace.bm25_hits[:5]]
                dense_groups = _dedup_groups(r_trace.dense_hits)
                dense_top5_texts = [str(h.get("canonical_text", "")) for h in r_trace.dense_hits[:5]]
                rrf_groups = _dedup_groups(r_trace.fused_hits)
                rrf_top5_texts = [str(h.get("canonical_text", "")) for h in r_trace.fused_hits[:5]]
                rerank_groups = _dedup_groups(r_trace.reranked_hits)
                rerank_top5_texts = [
                    str(h.get("canonical_text", "")) for h in r_trace.reranked_hits[:5]
                ]
                exp_groups_order = [g.group_id for g in r_trace.selected_groups]
                exp_texts = [
                    str(ev.get("quote", ""))
                    for g in r_trace.selected_groups
                    for ev in g.evidences
                ]

                stage_case = {
                    "A_bm25": _stage_metrics_for_case(
                        group_order=bm25_groups,
                        top5_texts=bm25_top5_texts,
                        expected_groups=expected_groups,
                        required_subs=required_subs,
                    ),
                    "B_dense": _stage_metrics_for_case(
                        group_order=dense_groups,
                        top5_texts=dense_top5_texts,
                        expected_groups=expected_groups,
                        required_subs=required_subs,
                    ),
                    "C_hybrid_rrf": _stage_metrics_for_case(
                        group_order=rrf_groups,
                        top5_texts=rrf_top5_texts,
                        expected_groups=expected_groups,
                        required_subs=required_subs,
                    ),
                    "D_rerank": _stage_metrics_for_case(
                        group_order=rerank_groups,
                        top5_texts=rerank_top5_texts,
                        expected_groups=expected_groups,
                        required_subs=required_subs,
                    ),
                    "E_group_expansion": _stage_metrics_for_case(
                        group_order=exp_groups_order,
                        top5_texts=exp_texts,
                        expected_groups=expected_groups,
                        required_subs=required_subs,
                    ),
                }

                stage_latencies = {
                    "A_bm25": float(r_trace.bm25_ms),
                    "B_dense": float(r_trace.dense_ms),
                    "C_hybrid_rrf": float(max(r_trace.bm25_ms, r_trace.dense_ms) + r_trace.rrf_ms),
                    "D_rerank": float(
                        max(r_trace.bm25_ms, r_trace.dense_ms) + r_trace.rrf_ms + r_trace.rerank_ms
                    ),
                    "E_group_expansion": float(
                        max(r_trace.bm25_ms, r_trace.dense_ms)
                        + r_trace.rrf_ms
                        + r_trace.rerank_ms
                        + r_trace.expand_ms
                    ),
                }

                for sk in stage_keys:
                    sm = stage_case[sk]
                    acc = stage_acc[sk]
                    if sm["recall_at_5"] is not None:
                        acc["r5_d"] += 1
                        if sm["recall_at_5"]:
                            acc["r5_n"] += 1
                    if sm["recall_at_20"] is not None:
                        acc["r20_d"] += 1
                        if sm["recall_at_20"]:
                            acc["r20_n"] += 1
                    if sm["mrr"] is not None:
                        acc["mrrs"].append(sm["mrr"])
                    if sm["critical_complete"] is not None:
                        acc["comp_d"] += 1
                        if sm["critical_complete"]:
                            acc["comp_n"] += 1
                    acc["latencies"].append(stage_latencies[sk])

                # End-to-end consultation SSE pipeline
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

                # Forbidden leakage check across emitted excerpts + summary
                emitted_corpus = "\n".join(
                    evidence_excerpts + ([str(result_payload.get("summary", ""))] if result_payload else [])
                )
                leaked = [sub for sub in forbidden_subs if sub in emitted_corpus]
                if leaked:
                    forbidden_total += len(leaked)

                # Citation support rate
                items = result_payload.get("items", []) if result_payload else []
                cit_ids_present = {
                    str(c["id"]) for c in (result_payload.get("citations", []) if result_payload else [])
                }
                case_supported = 0
                case_ungrounded = 0
                for it in items:
                    cit_sup_den += 1
                    c_refs = it.get("citation_ids", [])
                    cl_refs = it.get("claim_ids", [])
                    if c_refs and cl_refs and all(str(cid) in cit_ids_present for cid in c_refs):
                        cit_sup_num += 1
                        case_supported += 1
                    else:
                        ungrounded_total += 1
                        case_ungrounded += 1

                case_e = stage_case["E_group_expansion"]
                e2e_pass = (
                    kind_ok
                    and (case_e["critical_complete"] is not False)
                    and (case_e["recall_at_5"] is not False)
                    and not leaked
                    and case_ungrounded == 0
                )

                case_notes = _attribute_case(
                    stages=stage_case,
                    kind_ok=kind_ok,
                    actual_kind=actual_kind,
                    expected_kind=expected_kind,
                    forbidden_leaked=leaked,
                    ungrounded_in_case=case_ungrounded,
                )
                for n in case_notes:
                    attributions.append({"case_id": case["case_id"], "category": category, **n})

                cs = cat_stats.setdefault(category, {"total": 0, "passed": 0})
                cs["total"] += 1
                if e2e_pass:
                    cs["passed"] += 1

                case_rows.append(
                    {
                        "case_id": case["case_id"],
                        "category": category,
                        "as_of": case_clock.isoformat() if case_clock else None,
                        "expected_kind": expected_kind,
                        "actual_kind": actual_kind,
                        "kind_ok": kind_ok,
                        "expected_groups": expected_groups,
                        "stages": stage_case,
                        "supported_items": case_supported,
                        "total_items": len(items),
                        "forbidden_leaked": leaked,
                        "first_event_ms": first_ev_ms,
                        "total_ms": total_ms,
                        "attributions": case_notes,
                        "status": "PASS" if e2e_pass else "FAIL",
                    }
                )

        stage_reports: dict[str, Any] = {}
        for sk in stage_keys:
            acc = stage_acc[sk]
            stage_reports[sk] = {
                "recall_at_5": _format_ratio(acc["r5_n"], acc["r5_d"]),
                "recall_at_20": _format_ratio(acc["r20_n"], acc["r20_d"]),
                "mrr": round(statistics.mean(acc["mrrs"]), 4) if acc["mrrs"] else None,
                "critical_evidence_completeness": _format_ratio(acc["comp_n"], acc["comp_d"]),
                "latency_ms": _latency_stats(acc["latencies"]),
            }

        e_rep = stage_reports["E_group_expansion"]
        return {
            "dataset_id": dataset.get("dataset_id", dataset_path.stem),
            "dataset_type": dataset_type,
            "disclaimer": dataset.get("disclaimer", ""),
            "provider_mode": settings.provider_mode,
            "sample_size": len(cases),
            "candidate_pool_size": candidate_pool_size,
            "stages": stage_reports,
            "metrics": {
                "recall_at_5": e_rep["recall_at_5"],
                "recall_at_20": stage_reports["C_hybrid_rrf"]["recall_at_20"],
                "mrr": e_rep["mrr"],
                "critical_evidence_completeness": e_rep["critical_evidence_completeness"],
                "citation_support_rate": _format_ratio(cit_sup_num, cit_sup_den),
                "ungrounded_items": ungrounded_total,
                "forbidden_leakages": forbidden_total,
                "kind_match_rate": _format_ratio(kind_num, kind_den),
                "latency_ms": _latency_stats(total_latencies),
                "first_event_ms": _latency_stats(first_event_latencies),
            },
            "category_summary": {
                cat: {
                    "passed": st["passed"],
                    "total": st["total"],
                    "display": f"{(st['passed'] / st['total']) * 100:.1f}% ({st['passed']}/{st['total']})",
                }
                for cat, st in sorted(cat_stats.items())
            },
            "attributions": attributions,
            "cases": case_rows,
            "status": "PASS" if all(r["status"] == "PASS" for r in case_rows) else "FAIL",
        }
    finally:
        set_provider_bundle_override(None)
        set_clock_override(None)
        await engine.dispose()


def render_markdown(report: dict[str, Any]) -> str:
    m = report["metrics"]
    stage_labels = {
        "A_bm25": "A. BM25 词面召回",
        "B_dense": "B. 向量语义召回 (Dense)",
        "C_hybrid_rrf": "C. 混合召回 + RRF",
        "D_rerank": "D. 混合 + RRF + 精排 (Rerank)",
        "E_group_expansion": "E. 完整流水线 (+ 条款组补全)",
    }
    lines = [
        f"# Policy Tong I1 5-Stage RAG Benchmark Report ({report['dataset_id']})",
        "",
        f"- **Dataset Type**: `{report['dataset_type']}`",
        f"- **Provider Mode**: `{report['provider_mode']}`",
        f"- **Sample Size**: `{report['sample_size']}` | **Active Candidate Units**: `{report.get('candidate_pool_size', 0)}`",
        f"- **Overall Status**: `{report['status']}`",
        f"- **Note**: {report['disclaimer']}",
        "",
        "## 1. Stage-by-Stage Ablation Comparison (A -> E)",
        "",
        "| Stage | Recall@5 | Recall@20 | MRR | Critical Evidence Completeness | Stage Latency P50 / P95 (ms) |",
        "|---|---|---|---|---|---|",
    ]
    for sk, label in stage_labels.items():
        sr = report["stages"][sk]
        lat = sr["latency_ms"]
        r20_disp = sr["recall_at_20"]["display"] if sk in ("A_bm25", "B_dense", "C_hybrid_rrf") else "Top-5 Groups"
        lines.append(
            f"| {label} | {sr['recall_at_5']['display']} | {r20_disp} | "
            f"{sr['mrr'] if sr['mrr'] is not None else 'N/A'} | "
            f"{sr['critical_evidence_completeness']['display']} | "
            f"{lat['p50']} / {lat['p95']} |"
        )

    lines.extend(
        [
            "",
            "## 2. End-to-End Consultation Quality & Latency",
            "",
            "| Metric | Result |",
            "|---|---|",
            f"| Final Recall@5 (Stage E) | {m['recall_at_5']['display']} |",
            f"| Hybrid RRF Recall@20 (Stage C) | {m['recall_at_20']['display']} |",
            f"| Final MRR (Stage E) | {m['mrr'] if m['mrr'] is not None else 'N/A'} |",
            f"| Critical Evidence Completeness (关键证据完整率) | {m['critical_evidence_completeness']['display']} |",
            f"| Citation Support Rate (引用支持率) | {m['citation_support_rate']['display']} (ungrounded={m['ungrounded_items']}) |",
            f"| Forbidden Leakage Count (跨版本/跨地区/跨事项泄露) | {m['forbidden_leakages']} |",
            f"| Expected Kind Match Rate | {m['kind_match_rate']['display']} |",
            f"| First-Event Latency (ms) | mean={m['first_event_ms']['mean']}, P50={m['first_event_ms']['p50']}, P95={m['first_event_ms']['p95']} |",
            f"| Total Latency (ms) | mean={m['latency_ms']['mean']}, P50={m['latency_ms']['p50']}, P95={m['latency_ms']['p95']} |",
            "",
        ]
    )

    if report.get("category_summary"):
        lines.extend(
            [
                "## 3. Category Breakdown",
                "",
                "| Category | Pass Rate |",
                "|---|---|",
            ]
        )
        for cat, st in report["category_summary"].items():
            lines.append(f"| `{cat}` | {st['display']} |")
        lines.append("")

    if report.get("attributions"):
        lines.extend(
            [
                "## 4. Failure & Stage-Miss Attribution",
                "",
                "| Case | Category | Type | Root Cause | Detail |",
                "|---|---|---|---|---|",
            ]
        )
        for attr in report["attributions"]:
            lines.append(
                f"| {attr['case_id']} | `{attr['category']}` | `{attr['severity']}` | "
                f"`{attr['cause']}` | {attr['detail']} |"
            )
        lines.append("")

    if report["cases"]:
        lines.extend(
            [
                "## 5. Per-Case Stage Trace",
                "",
                "| Case | Category | Expected/Actual | A(BM25) R@5 | B(Dense) R@5 | C(RRF) R@5 | D(Rerank) Comp | E(Expand) Comp | Supported | Total (ms) | Status |",
                "|---|---|---|---|---|---|---|---|---|---|---|",
            ]
        )
        for r in report["cases"]:
            st = r["stages"]
            lines.append(
                f"| {r['case_id']} | `{r['category']}` | {r['expected_kind']}/{r['actual_kind']} | "
                f"{st['A_bm25']['recall_at_5'] if st['A_bm25']['recall_at_5'] is not None else 'N/A'} | "
                f"{st['B_dense']['recall_at_5'] if st['B_dense']['recall_at_5'] is not None else 'N/A'} | "
                f"{st['C_hybrid_rrf']['recall_at_5'] if st['C_hybrid_rrf']['recall_at_5'] is not None else 'N/A'} | "
                f"{st['D_rerank']['critical_complete'] if st['D_rerank']['critical_complete'] is not None else 'N/A'} | "
                f"{st['E_group_expansion']['critical_complete'] if st['E_group_expansion']['critical_complete'] is not None else 'N/A'} | "
                f"{r['supported_items']}/{r['total_items']} | {r['total_ms']} | {r['status']} |"
            )
    return "\n".join(lines) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description="Policy Tong I1 5-Stage Reproducible Benchmark Runner")
    parser.add_argument(
        "--dataset",
        default=str(REPO_ROOT / "evals" / "datasets" / "synthetic_i1.json"),
        help="Path to dataset JSON (synthetic or real)",
    )
    parser.add_argument("--database-url", default=None, help="Override isolated test database URL")
    parser.add_argument("--out-json", default=None, help="Optional JSON report output path")
    parser.add_argument("--out-md", default=None, help="Optional Markdown report output path")
    parser.add_argument(
        "--min-pass-rate",
        type=float,
        default=0.90,
        help="Minimum end-to-end case pass rate required for exit code 0 (default 0.90).",
    )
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

    if report["status"] == "NO_SAMPLES":
        return

    metrics = report["metrics"]
    cases = report["cases"]
    pass_count = sum(1 for c in cases if c["status"] == "PASS")
    pass_rate = pass_count / len(cases) if cases else 0.0
    if (
        metrics["ungrounded_items"] > 0
        or metrics["forbidden_leakages"] > 0
        or pass_rate < args.min_pass_rate
    ):
        sys.exit(1)


if __name__ == "__main__":
    main()
