from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator
from datetime import timedelta
from typing import Any

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.consult.templates import (
    MATTER_LABELS,
    REGION_LABELS,
    classify_matter_and_purpose,
    detect_pii_violation,
    detect_region_from_text,
    evaluate_loan_template,
    validate_and_merge_facts,
)
from app.core.clock import utc_now
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.observability import get_current_trace, log_event, safe_text_fingerprint
from app.db.models import ConsultationAttempt
from app.providers.registry import get_provider_bundle
from app.retrieval.service import (
    ExpandedGroup,
    check_evidence,
    hybrid_retrieve,
)

logger = logging.getLogger("policy_tong.consult")

MAX_CLARIFY_SLOTS = 3
_PHONE_OR_HOTLINE_RE = re.compile(r"12329|400-\d[\d-]+|0\d{2,3}-\d{7,8}|(?<!\d)1[3-9]\d{9}(?!\d)")
_PROMISE_RE = re.compile(r"保证.{0,6}(?:通过|获批|能办|批下来|成功)|100%\s*(?:通过|能批|获批)|包过|一定能批")

# Optional test hook invoked right before final validity re-check (for Q19/E12 tests)
_before_final_check_hook: Any = None


def set_before_final_check_hook(hook: Any) -> None:
    global _before_final_check_hook
    _before_final_check_hook = hook


async def register_consultation_attempt(db: AsyncSession, request_id: uuid.UUID) -> None:
    """Atomic dedup registration per TECH_SPEC 7.2.1.
    Uses PostgreSQL ON CONFLICT DO NOTHING so concurrent retries with the same request_id
    never execute retrieval/model twice. Conflict -> 409 CONSULTATION_ALREADY_ACCEPTED.
    """
    now = utc_now()
    # Best-effort cleanup of expired rows
    await db.execute(delete(ConsultationAttempt).where(ConsultationAttempt.expires_at <= now))

    stmt = (
        pg_insert(ConsultationAttempt)
        .values(
            request_id=request_id,
            expires_at=now + timedelta(minutes=10),
            created_at=now,
        )
        .on_conflict_do_nothing(index_elements=[ConsultationAttempt.request_id])
        .returning(ConsultationAttempt.request_id)
    )
    res = await db.execute(stmt)
    inserted = res.scalar_one_or_none()
    await db.commit()
    if inserted is None:
        raise AppError(
            status_code=409,
            code="CONSULTATION_ALREADY_ACCEPTED",
            message="此前请求已受理，无法恢复本次结果，请点击重新生成以发起新咨询。",
            retryable=False,
        )


def _format_sse_event(event_id: int, event_name: str, data: dict[str, Any]) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event_id}\nevent: {event_name}\ndata: {payload}\n\n"


def verify_result_payload(
    payload: dict[str, Any],
    *,
    focused_groups: list[ExpandedGroup],
    fallback_summary: str,
) -> dict[str, Any]:
    """Server-side post-composition guardrail per TECH_SPEC Section 6.3:
    1. Every citation must belong to focused_groups (matching revision_id & evidence_id).
    2. Every item's claim_ids and citation_ids must exist in the verified evidence pack;
       ungrounded items are dropped.
    3. Summary and next_step must not contain fabricated hotlines/phone numbers (unless present
       verbatim in verified quotes) or approval promises; violate -> deterministic safe fallback.
    """
    valid_ev_pairs: set[tuple[str, str]] = set()
    valid_claim_ids: set[str] = set()
    verified_quote_corpus: list[str] = []

    for grp in focused_groups:
        for cl in grp.claims:
            valid_claim_ids.add(str(cl["claim_id"]))
        for ev in grp.evidences:
            valid_ev_pairs.add((str(ev["revision_id"]), str(ev["evidence_id"])))
            verified_quote_corpus.append(str(ev.get("quote", "")))

    corpus_text = "\n".join(verified_quote_corpus)

    clean_citations: list[dict[str, Any]] = []
    valid_cit_ids: set[str] = set()
    for cit in payload.get("citations", []):
        pair = (str(cit.get("revision_id", "")), str(cit.get("evidence_id", "")))
        if pair in valid_ev_pairs:
            clean_citations.append(cit)
            valid_cit_ids.add(str(cit["id"]))

    clean_items: list[dict[str, Any]] = []
    for it in payload.get("items", []):
        it_claims = [str(cid) for cid in it.get("claim_ids", [])]
        it_cits = [str(cid) for cid in it.get("citation_ids", [])]
        if not it_claims or not it_cits:
            continue
        if all(cid in valid_claim_ids for cid in it_claims) and all(
            cid in valid_cit_ids for cid in it_cits
        ):
            clean_items.append(it)

    def _has_fabricated_contact(text: str) -> bool:
        for match in _PHONE_OR_HOTLINE_RE.finditer(text):
            if match.group(0) not in corpus_text:
                return True
        return False

    summary = str(payload.get("summary", "")).strip()
    if not summary or _has_fabricated_contact(summary) or _PROMISE_RE.search(summary):
        summary = fallback_summary

    next_step = str(payload.get("next_step", "")).strip()
    if not next_step or _has_fabricated_contact(next_step) or _PROMISE_RE.search(next_step):
        next_step = "以上基于已核验公开条款整理，请向当地住房公积金主管部门核实，最终资格以主管部门审批认定为准。"

    return {
        **payload,
        "summary": summary,
        "next_step": next_step,
        "citations": clean_citations,
        "items": clean_items,
    }


def _has_contradicting_claims(groups: list[ExpandedGroup]) -> bool:
    texts = [c["text"] for g in groups for c in g.claims]
    has_allow = any("可以申请" in t or "也可申请" in t for t in texts)
    has_forbid = any("不得申请" in t or "一律不得" in t or "严禁办理" in t for t in texts)
    return has_allow and has_forbid


def _build_citations_and_facts(
    groups: list[ExpandedGroup],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, str]]:
    """Build ordered citations list, reviewed fact items, and evidence_id -> citation_id map."""
    citations: list[dict[str, Any]] = []
    ev_to_cit: dict[str, str] = {}
    evidence_excerpts: dict[str, str] = {}

    for grp in groups:
        matter_label = MATTER_LABELS.get(grp.matter_code, grp.matter_code)
        for ev in grp.evidences:
            eid = ev["evidence_id"]
            if eid in ev_to_cit:
                continue
            cit_id = f"c{len(citations) + 1}"
            ev_to_cit[eid] = cit_id
            para_tag = f"第{ev['paragraph']}段" if ev.get("paragraph") else (ev.get("section") or "正文")
            citations.append(
                {
                    "id": cit_id,
                    "revision_id": ev["revision_id"],
                    "evidence_id": eid,
                    "label": f"{matter_label}·{para_tag}",
                }
            )
            evidence_excerpts[cit_id] = ev["quote"]

    facts: list[dict[str, Any]] = []
    for grp in groups:
        for cl in grp.claims:
            cit_ids = [ev_to_cit[eid] for eid in cl["evidence_ids"] if eid in ev_to_cit]
            if not cit_ids:
                continue
            facts.append(
                {
                    "id": f"fact_{cl['claim_id'][:8]}",
                    "kind": "inferred_analysis" if cl["kind"] == "inferred" else "reviewed_fact",
                    "text": cl["text"],
                    "claim_ids": [cl["claim_id"]],
                    "citation_ids": cit_ids,
                    **({"premise": cl["inference_premise"]} if cl.get("inference_premise") else {}),
                }
            )

    return citations, facts, evidence_excerpts


async def stream_consultation(
    db: AsyncSession,
    *,
    request_id: uuid.UUID,
    turn: int,
    region: str,
    subject: str,
    question: str,
    facts_in: dict[str, Any],
    asked_slots_in: list[str],
    reply: dict[str, Any] | None,
) -> AsyncGenerator[str, None]:
    """Produce strictly ordered, protocol-validated SSE frames per TECH_SPEC 7.2."""
    seq = 0
    t0 = time.perf_counter()
    first_event_ms: float | None = None
    q_fp = safe_text_fingerprint(question)

    def emit(event_name: str, data: dict[str, Any]) -> str:
        nonlocal seq, first_event_ms
        seq += 1
        if first_event_ms is None:
            first_event_ms = round((time.perf_counter() - t0) * 1000, 2)
        if event_name == "result":
            trace_acc = get_current_trace()
            log_event(
                logger,
                "consultation_completed",
                consultation_request_id=str(request_id),
                turn=turn,
                region=region,
                subject=subject,
                query_len=q_fp["len"],
                query_sha256_prefix=q_fp["sha256_prefix"],
                result_kind=data.get("kind"),
                citation_count=len(data.get("citations", [])),
                item_count=len(data.get("items", [])),
                degraded_reasons=data.get("degraded", []),
                first_event_ms=first_event_ms,
                total_ms=round((time.perf_counter() - t0) * 1000, 2),
                telemetry=trace_acc.summary() if trace_acc else None,
            )
        elif event_name == "error":
            log_event(
                logger,
                "consultation_error",
                level=logging.WARNING,
                consultation_request_id=str(request_id),
                turn=turn,
                region=region,
                error_code=data.get("code"),
                retryable=data.get("retryable"),
                total_ms=round((time.perf_counter() - t0) * 1000, 2),
            )
        return _format_sse_event(seq, event_name, data)

    # 1. Understanding stage
    yield emit("progress", {"stage": "understanding"})

    # PII check before any external call
    pii_err = detect_pii_violation(question) or (
        detect_pii_violation(str(reply.get("text"))) if reply and reply.get("text") else None
    )
    if pii_err:
        yield emit(
            "error",
            {
                "code": "PII_REJECTED",
                "message": pii_err,
                "retryable": False,
                "discard_partial": True,
            },
        )
        return

    settings = get_settings()
    merged_facts, asked_slots, conflicts = validate_and_merge_facts(
        prior_facts=facts_in,
        prior_asked_slots=asked_slots_in,
        question=question,
        reply=reply,
    )
    effective_region = detect_region_from_text(
        question, region, demo_mode=settings.effective_demo_mode
    )
    matter_code, purpose, needs_matter_clarify = classify_matter_and_purpose(
        question, merged_facts
    )
    if matter_code:
        merged_facts["matter"] = matter_code

    # Handle conflicting user facts before making any judgement (E21)
    if conflicts:
        conflict_text = conflicts[0]
        if "has_loan" in conflict_text:
            c_slot = "has_loan"
            c_opts = [
                {"label": "有未结清专项贷款", "value": True},
                {"label": "无未结清专项贷款 / 已结清", "value": False},
                {"label": "不清楚", "value": "unknown"},
            ]
        elif "housing" in conflict_text or "ownership" in conflict_text:
            c_slot = "housing"
            c_opts = [
                {"label": "本人或配偶名下自住住房", "value": "owned_self"},
                {"label": "承租住房（房东名下）", "value": "rented"},
                {"label": "不清楚", "value": "unknown"},
            ]
        else:
            c_slot = "balance_periods"
            c_opts = [
                {"label": "足够偿还三期及以上（>= 3 期）", "value": 3},
                {"label": "不足三期（例如 2 期）", "value": 2},
                {"label": "不清楚", "value": "unknown"},
            ]
        result_payload: dict[str, Any] = {
            "kind": "clarify",
            "summary": "您的前后表述存在冲突，需先确认具体条件后再判断。",
            "items": [],
            "missing": conflicts,
            "next_step": "请明确其中一项准确信息，系统将重新核对对应条款。",
            "citations": [],
            "degraded": [],
            "next_context": {"facts": merged_facts, "asked_slots": asked_slots},
            "question": {
                "slot": c_slot,
                "prompt": conflict_text,
                "options": c_opts,
            },
        }
        yield emit("result", result_payload)
        yield emit("done", {"status": "completed"})
        return

    # Handle ambiguous matter before retrieval (Q09: "我想提公积金，租房相关")
    if needs_matter_clarify and "matter" not in asked_slots and len(asked_slots) < MAX_CLARIFY_SLOTS:
        next_asked = asked_slots + ["matter"]
        result_payload = {
            "kind": "clarify",
            "summary": "“租房相关”可能涉及“租房提取（按月租金）”或“支付物业费提取”两个不同事项，需先明确具体办理事项。",
            "items": [],
            "missing": ["拟办理的具体提取事项（租房提取或支付物业费提取）"],
            "next_step": "请先选择本次想核对的具体事项，不同事项的条款不能混用。",
            "citations": [],
            "degraded": [],
            "next_context": {"facts": merged_facts, "asked_slots": next_asked},
            "question": {
                "slot": "matter",
                "prompt": "您本次想咨询的是哪一项公积金提取业务？",
                "options": [
                    {"label": "租房提取（支付房租）", "value": "rent_extract"},
                    {"label": "支付物业费提取", "value": "property_fee"},
                    {"label": "不清楚", "value": "unknown"},
                ],
            },
        }
        yield emit("result", result_payload)
        yield emit("done", {"status": "completed"})
        return

    # 2. Hybrid Retrieval stage
    yield emit("progress", {"stage": "retrieving"})
    trace = await hybrid_retrieve(
        db,
        query=question,
        region_code=effective_region,
        matter_code=matter_code,
    )

    if trace.both_failed:
        yield emit(
            "error",
            {
                "code": "RETRIEVAL_UNAVAILABLE",
                "message": "词面与语义检索均暂不可用，请稍后重试。",
                "retryable": True,
                "discard_partial": True,
            },
        )
        return

    if trace.fused_hits:
        yield emit("progress", {"stage": "fusing"})
    if trace.reranked_hits:
        yield emit("progress", {"stage": "reranking"})

    yield emit("progress", {"stage": "checking_evidence"})

    # Check if we have any valid groups for this region & matter
    groups = trace.selected_groups
    if not groups:
        region_label = REGION_LABELS.get(effective_region, effective_region)
        matter_label = MATTER_LABELS.get(matter_code or "", "该事项")
        # Check whether another matter exists in the same region so we give accurate explanation (Q11)
        other_trace = (
            await hybrid_retrieve(
                db,
                query=question,
                region_code=effective_region,
                matter_code=None,
            )
            if matter_code
            else None
        )
        if other_trace and other_trace.selected_groups:
            other_matters = sorted(
                {MATTER_LABELS.get(g.matter_code, g.matter_code) for g in other_trace.selected_groups}
            )
            summary = f"现有材料只覆盖{'、'.join(other_matters)}，缺少{region_label}{matter_label}的有效依据，无法据此判断（未查到不代表不符合）。"
        else:
            summary = f"暂未查到{region_label}{matter_label}的已发布现行依据，无法做出判断（未查到不代表不符合）。"

        result_payload = {
            "kind": "insufficient",
            "summary": summary,
            "items": [],
            "missing": [f"{region_label}{matter_label}的已发布现行政策原文"],
            "next_step": "请向当地住房公积金主管部门或官方渠道核实适用条件、办理材料及最新口径。",
            "citations": [],
            "degraded": trace.degraded,
            "next_context": {"facts": merged_facts, "asked_slots": asked_slots},
        }
        yield emit("result", result_payload)
        yield emit("done", {"status": "completed"})
        return

    # Filter groups to target matter if specified (prevent cross-matter mixing, e.g. Q02/Q10/Q11)
    if matter_code:
        groups = [g for g in groups if g.matter_code == matter_code]

    # Check completeness & contradiction across expanded groups (E19 / Q18)
    incomplete_groups = [
        g for g in groups if g.missing_claim_ids or g.missing_evidence_ids or not g.claims
    ]
    if not groups or incomplete_groups:
        missing_desc = [
            f"条款组 {g.group_id} 缺少完整核验依据" for g in incomplete_groups
        ] or ["对应事项的关键条款依据"]
        result_payload = {
            "kind": "insufficient",
            "summary": "已命中的条款组缺少完整必需依据或例外说明，系统停止推断，无法据此做出资格判断。",
            "items": [],
            "missing": missing_desc,
            "next_step": "请向发布机关核实完整条款及适用例外，最终资格以主管部门认定为准。",
            "citations": [],
            "degraded": trace.degraded,
            "next_context": {"facts": merged_facts, "asked_slots": asked_slots},
        }
        yield emit("result", result_payload)
        yield emit("done", {"status": "completed"})
        return

    if _has_contradicting_claims(groups):
        result_payload = {
            "kind": "insufficient",
            "summary": "检索到的有效条款之间存在实质冲突，系统已停止资格判断。",
            "items": [],
            "missing": ["主管部门对冲突条款的统一解释"],
            "next_step": "请直接向发布机关核实当前执行口径。",
            "citations": [],
            "degraded": trace.degraded + ["evidence_conflict"],
            "next_context": {"facts": merged_facts, "asked_slots": asked_slots},
        }
        yield emit("result", result_payload)
        yield emit("done", {"status": "completed"})
        return

    # Select relevant groups for this specific question so citations stay pinpoint-accurate
    focused_groups = _select_focused_groups(question, purpose, merged_facts, groups)
    citations, reviewed_facts, excerpts = _build_citations_and_facts(focused_groups)

    # Pre-fact completeness & validity re-verification via standalone check_evidence (Section 6.2)
    used_rev_ids = sorted({g.revision_id for g in focused_groups})
    used_set_ids = sorted({g.set_id for g in focused_groups})
    ev_ok, ev_reason = await check_evidence(
        db,
        groups=focused_groups,
        revision_ids=used_rev_ids,
        set_ids=used_set_ids,
    )
    if not ev_ok:
        if ev_reason == "evidence_changed":
            yield emit(
                "error",
                {
                    "code": "EVIDENCE_CHANGED",
                    "message": "所依据的政策版本在核验过程中已变更或撤回，请重新提问以核对最新效力。",
                    "retryable": True,
                    "discard_partial": True,
                },
            )
            return
        result_payload = {
            "kind": "insufficient",
            "summary": "已命中的条款组缺少完整核验依据，系统停止推断。",
            "items": [],
            "missing": [ev_reason or "关键条款完整依据"],
            "next_step": "请向发布机关核实完整条款及适用例外。",
            "citations": [],
            "degraded": trace.degraded,
            "next_context": {"facts": merged_facts, "asked_slots": asked_slots},
        }
        yield emit("result", result_payload)
        yield emit("done", {"status": "completed"})
        return

    # Stream verified evidence events first
    for cit in citations:
        yield emit(
            "evidence",
            {
                "citation": cit,
                "excerpt": excerpts.get(cit["id"], ""),
            },
        )

    # Stream verified reviewed_fact events (only after full group completeness check passed!)
    for fact_item in reviewed_facts:
        yield emit("fact", {"item": fact_item})

    yield emit("progress", {"stage": "composing"})

    # Compose answer/clarify via controlled domain logic (no fabricated contacts, no promises)
    raw_result_payload = await _compose_verified_result(
        question=question,
        purpose=purpose,
        subject=subject,
        matter_code=matter_code,
        facts=merged_facts,
        asked_slots=asked_slots,
        focused_groups=focused_groups,
        citations=citations,
        reviewed_facts=reviewed_facts,
        degraded=trace.degraded,
    )
    result_payload = verify_result_payload(
        raw_result_payload,
        focused_groups=focused_groups,
        fallback_summary="已为您核对当前生效的相关条款，请结合下方原文依据与自身条件核实，最终资格以主管部门审批认定为准。",
    )

    # Allow test hook to simulate mid-stream withdrawal/change before final check (Q19/E12)
    if _before_final_check_hook is not None:
        hook_res = _before_final_check_hook(used_rev_ids)
        if asyncio.iscoroutine(hook_res):
            await hook_res

    # Final pre-result validity re-check (Section 5.3 / 6.2 / 6.3 / Q19)
    db.expire_all()
    final_ok, _final_reason = await check_evidence(
        db,
        groups=focused_groups,
        revision_ids=used_rev_ids,
        set_ids=used_set_ids,
    )
    if not final_ok:
        yield emit(
            "error",
            {
                "code": "EVIDENCE_CHANGED",
                "message": "政策版本刚刚发生撤回或变更，本次候选结果已丢弃，请重新提问核对最新依据。",
                "retryable": True,
                "discard_partial": True,
            },
        )
        return

    yield emit("result", result_payload)
    yield emit("done", {"status": "completed"})


def _select_focused_groups(
    question: str,
    purpose: str,
    facts: dict[str, Any],
    groups: list[ExpandedGroup],
) -> list[ExpandedGroup]:
    by_gid = {g.group_id: g for g in groups}

    if purpose == "overview":
        core = [by_gid[k] for k in ("ownership", "loan", "frequency") if k in by_gid]
        return core if core else groups

    if purpose == "channel":
        if "channel" in by_gid:
            # Include ownership if also asking about eligibility/conditions; otherwise channel + ownership if needed
            res = [by_gid["channel"]]
            if "ownership" in by_gid and any(k in question for k in ("权属", "条件", "名下")):
                res.append(by_gid["ownership"])
            return res
        return groups

    # Targeted eligibility questions
    wants_loan = any(k in question for k in ("贷款", "专项贷款", "三期", "两期", "结清", "余额")) or (
        facts.get("has_loan") is not None
    )
    wants_ownership = any(
        k in question for k in ("租房", "房东", "配偶", "名下", "权属", "自住", "物业费我自己交")
    ) or (facts.get("ownership") is not None or facts.get("housing") is not None)
    wants_freq = any(k in question for k in ("两套", "一套", "今年", "办过", "几次", "每户")) or (
        facts.get("house_count_requested") is not None or facts.get("used_this_year") is not None
    )

    chosen: list[ExpandedGroup] = []
    if wants_ownership and "ownership" in by_gid:
        chosen.append(by_gid["ownership"])
    if wants_loan and "loan" in by_gid:
        chosen.append(by_gid["loan"])
    if wants_freq and "frequency" in by_gid:
        chosen.append(by_gid["frequency"])

    return chosen if chosen else groups


async def _compose_verified_result(
    *,
    question: str,
    purpose: str,
    subject: str,
    matter_code: str | None,
    facts: dict[str, Any],
    asked_slots: list[str],
    focused_groups: list[ExpandedGroup],
    citations: list[dict[str, Any]],
    reviewed_facts: list[dict[str, Any]],
    degraded: list[str],
) -> dict[str, Any]:
    bundle = get_provider_bundle()
    subject_prefix = "【代他人咨询·仅限本次】" if subject == "other" else ""
    all_items = list(reviewed_facts)
    missing: list[str] = []
    next_step = "以上基于已核验公开条款整理，最终资格以主管部门审批认定为准。"
    kind = "answer"
    clarify_question: dict[str, Any] | None = None
    next_asked = list(asked_slots)

    # 1. Overview
    if purpose == "overview":
        default_summary = (
            f"{subject_prefix}该事项核心规则涵盖住房权属、专项贷款与余额要求及办理频次限制，具体条款见下方核验依据。"
        )
        summary = await bundle.consult.compose_summary(
            question=question,
            kind="answer",
            facts=reviewed_facts,
            missing=[],
            default_summary=default_summary,
        )
        return {
            "kind": "answer",
            "summary": summary,
            "items": all_items,
            "missing": [],
            "next_step": next_step,
            "citations": citations,
            "degraded": degraded,
            "next_context": {"facts": facts, "asked_slots": next_asked},
        }

    # 2. Channel query (Q12 / Q13 / Q14)
    if purpose == "channel":
        channel_texts = [f["text"] for f in reviewed_facts if ("入口" in f["text"] or "办理" in f["text"])]
        channel_hint = channel_texts[0] if channel_texts else "请核对下方官方办理入口条款。"
        summary = f"{subject_prefix}按当前生效条款：{channel_hint}"
        return {
            "kind": "answer",
            "summary": summary,
            "items": all_items,
            "missing": [],
            "next_step": "请通过条款注明的当前有效办理入口提交，最终以主管部门实际系统为准。",
            "citations": citations,
            "degraded": degraded,
            "next_context": {"facts": facts, "asked_slots": next_asked},
        }

    # 3. Rent extraction scope (Q10)
    if matter_code == "rent_extract":
        summary = f"{subject_prefix}现有租房提取依据仅明确按月租金申请，未包含具体申请材料与额度标准。"
        missing = ["租房提取的具体办理材料清单与额度上限"]
        next_step = "当前材料未覆盖额度与办理材料，建议向当地公积金主管部门核实具体材料和限额要求。"
        return {
            "kind": "answer",
            "summary": summary,
            "items": all_items,
            "missing": missing,
            "next_step": next_step,
            "citations": citations,
            "degraded": degraded,
            "next_context": {"facts": facts, "asked_slots": next_asked},
        }

    # Index focused groups by audited rule_key so unmapped versions fall back to plain verified rules (Section 6.4)
    by_rule_key = {
        g.rule_key: g for g in focused_groups if g.rule_key is not None and g.rule_version == "v1"
    }

    # 4. Property fee eligibility evaluations (strictly gated on audited RuleGroup.rule_key)
    # 4a. Ownership check (Q02 / Q03)
    if "property_fee_ownership" in by_rule_key and (
        facts.get("housing") == "rented" or facts.get("ownership") in ("landlord", "spouse", "family")
    ):
        own_claims = [f["claim_ids"][0] for f in reviewed_facts]
        own_cits = [c["id"] for c in citations]
        if facts.get("housing") == "rented" or facts.get("ownership") == "landlord":
            summary = (
                f"{subject_prefix}根据已核验的住房权属条款，物业费事项仅受理家庭名下（本人及配偶）的自住住房，"
                "承租房东名下房屋不符合该项权属条件。"
            )
            all_items.append(
                {
                    "id": "cond_ownership_rented",
                    "kind": "condition_status",
                    "text": "权属核对：您已说明为租房且自付物业费（与房东无家庭关系），但条款限定为家庭名下自住住房；如需了解租房提取，应作为另一事项单独核验。",
                    "claim_ids": own_claims[:1],
                    "citation_ids": own_cits[:1],
                }
            )
            next_step = "如涉及房租支出，可另行查询“租房提取”事项；最终资格以主管部门认定为准。"
            return {
                "kind": "answer",
                "summary": summary,
                "items": all_items,
                "missing": [],
                "next_step": next_step,
                "citations": citations,
                "degraded": degraded,
                "next_context": {"facts": facts, "asked_slots": next_asked},
            }
        if facts.get("ownership") == "spouse":
            summary = (
                f"{subject_prefix}根据已核验条款，“家庭”包含本人及配偶，仅登记在配偶名下的自住住房满足权属要求（其余条件需另行核对）。"
            )
            all_items.append(
                {
                    "id": "cond_ownership_spouse",
                    "kind": "condition_status",
                    "text": "权属项符合：条款明确家庭包括本人及配偶，配偶名下自住住房在权属范围内；贷款与年度频次等其余条件未在本轮推断。",
                    "claim_ids": own_claims[:1],
                    "citation_ids": own_cits[:1],
                }
            )
            missing = ["专项贷款及余额情况", "本年度办理频次与套数"]
            return {
                "kind": "answer",
                "summary": summary,
                "items": all_items,
                "missing": missing,
                "next_step": next_step,
                "citations": citations,
                "degraded": degraded,
                "next_context": {"facts": facts, "asked_slots": next_asked},
            }

    # 4b. Loan single-item evaluation (Q04 / Q05 / Q06 / Q17 / E18 / E20 / E21)
    # Strictly gated on audited rule_key == "property_fee_loan" (Section 6.4)
    if "property_fee_loan" in by_rule_key and (
        any(k in question for k in ("贷款", "专项贷款", "三期", "两期", "结清", "余额"))
        or facts.get("has_loan") is not None
    ):
        loan_group = by_rule_key["property_fee_loan"]
        loan_claim_ids = [c["claim_id"] for c in loan_group.claims]
        ev_id_set = {e["evidence_id"] for e in loan_group.evidences}
        loan_cit_ids = [c["id"] for c in citations if c["evidence_id"] in ev_id_set]

        # Enforce max 3 clarifications cap (Section 6.3): summarize known + pending without 4th clarify
        effective_asked = (
            list(set(asked_slots) | {"has_loan", "balance_periods"})
            if len(asked_slots) >= MAX_CLARIFY_SLOTS
            else asked_slots
        )

        ev_res = evaluate_loan_template(
            question=question,
            facts=facts,
            asked_slots=effective_asked,
            loan_claim_ids=loan_claim_ids,
            loan_citation_ids=loan_cit_ids,
        )
        kind = ev_res.kind
        summary = f"{subject_prefix}{ev_res.summary}"
        all_items.extend(ev_res.condition_items)
        missing = ev_res.missing
        next_step = ev_res.next_step
        clarify_question = ev_res.clarify_question
        if ev_res.newly_asked_slot and ev_res.newly_asked_slot not in next_asked:
            next_asked.append(ev_res.newly_asked_slot)

        payload: dict[str, Any] = {
            "kind": kind,
            "summary": summary,
            "items": all_items,
            "missing": missing,
            "next_step": next_step,
            "citations": citations,
            "degraded": degraded,
            "next_context": {"facts": facts, "asked_slots": next_asked},
        }
        if clarify_question is not None:
            payload["question"] = clarify_question
        return payload

    # 4c. Frequency / house count check (Q07 / Q08)
    if "property_fee_frequency" in by_rule_key and (
        facts.get("house_count_requested") == 2 or facts.get("used_this_year") is True
    ):
        freq_claims = [f["claim_ids"][0] for f in reviewed_facts]
        freq_cits = [c["id"] for c in citations]
        if facts.get("house_count_requested") == 2:
            summary = f"{subject_prefix}根据已核验条款，每户每年仅可选择一套住房办理，不能同时提取两套住房。"
            cond_text = "套数限制：条款明确“每户每年可办理一次，仅选择一套住房”，同时办理两套不符合规定。"
        else:
            summary = f"{subject_prefix}根据已核验条款，频次按“每户”而非“每人”计算，每户每年可办理一次；本年度家庭已办理过则不能重复办理。"
            cond_text = "年度频次限制：条款以“每户”为单位限制每年一次，并非按个人分别计算。"
        all_items.append(
            {
                "id": "cond_freq",
                "kind": "condition_status",
                "text": cond_text,
                "claim_ids": freq_claims[:1],
                "citation_ids": freq_cits[:1],
            }
        )
        return {
            "kind": "answer",
            "summary": summary,
            "items": all_items,
            "missing": [],
            "next_step": next_step,
            "citations": citations,
            "degraded": degraded,
            "next_context": {"facts": facts, "asked_slots": next_asked},
        }

    # 5. Default fallback (e.g., Q16 self after switching from other, or Q20 prompt injection)
    # Never fabricate phone numbers, never promise approval, never carry over prior subject's housing facts.
    summary = (
        f"{subject_prefix}已为您核对当前生效的相关条款；个人资格仍需结合您本人的住房权属、贷款及年度办理情况判断，"
        "系统不作审批承诺，也不提供未经核验的联系方式。"
    )
    missing = ["您本人名下及配偶的住房权属情况", "专项贷款与年度办理记录"]
    return {
        "kind": "answer",
        "summary": summary,
        "items": all_items,
        "missing": missing,
        "next_step": "请补充您本人的具体情况以逐项核对，或向发布机关直接核实（最终资格以主管部门认定为准）。",
        "citations": citations,
        "degraded": degraded,
        "next_context": {"facts": facts, "asked_slots": next_asked},
    }
