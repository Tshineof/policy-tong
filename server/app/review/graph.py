from __future__ import annotations

import asyncio
import re
import uuid
from typing import Any, Literal, TypedDict

from langgraph.graph import END, START, StateGraph
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import selectinload

from app.core.clock import utc_now
from app.core.security import canonical_hash, sha256_text
from app.db.models import (
    Claim,
    ClaimEvidence,
    Evidence,
    Finding,
    Job,
    ModelRun,
    Revision,
    RevisionSource,
    RuleGroup,
    Segment,
)
from app.ingest.service import locate_quote_in_segment
from app.providers.base import (
    CrossReviewOutput,
    ExtractionOutput,
    ProviderFatalError,
    ProviderTransientError,
    ReviewModelProvider,
)
from app.providers.registry import get_provider_bundle
from app.publication.service import (
    LIMITING_KEYWORDS,
    compute_claim_content_hash,
    compute_rule_group_hash,
)


class ReviewGraphState(TypedDict, total=False):
    job_id: str
    revision_id: str
    input_hash: str
    lease_token: str
    region_code: str
    matter_code: str
    policy_title: str
    valid_input: bool
    superseded: bool
    fatal_error: str | None
    extract_a: dict[str, Any]
    extract_b: dict[str, Any]
    aligned_claims: list[dict[str, Any]]
    review_checklist: list[dict[str, Any]]
    review_input_hash: str
    cross_a: dict[str, Any]
    cross_b: dict[str, Any]
    coverage_gaps: list[dict[str, Any]]
    final_status: Literal["succeeded", "partial", "failed", "superseded"]


async def _load_revision_segments(
    db: AsyncSession, revision_id: uuid.UUID
) -> tuple[Revision | None, list[Segment]]:
    rev_res = await db.execute(
        select(Revision)
        .options(
            selectinload(Revision.policy),
            selectinload(Revision.revision_sources).selectinload(RevisionSource.source),
        )
        .where(Revision.id == revision_id)
    )
    rev = rev_res.scalar_one_or_none()
    if rev is None:
        return None, []
    src_ids = [rs.source_id for rs in rev.revision_sources]
    if not src_ids:
        return rev, []
    segs = (
        await db.execute(
            select(Segment)
            .where(Segment.source_id.in_(src_ids))
            .order_by(Segment.source_id, Segment.ordinal)
        )
    ).scalars().all()
    return rev, list(segs)


async def _verify_lease_and_input(
    db: AsyncSession, job_id: uuid.UUID, lease_token: uuid.UUID, expected_input_hash: str
) -> tuple[bool, bool]:
    """Return (lease_valid, is_superseded)."""
    job = await db.get(Job, job_id)
    if job is None or job.lease_token != lease_token:
        return False, False
    if job.lease_until is not None and job.lease_until < utc_now():
        return False, False
    if job.revision_id is None:
        return False, False
    rev = await db.get(Revision, job.revision_id)
    if rev is None or (rev.input_hash and rev.input_hash != expected_input_hash):
        return False, True
    return True, False


async def _find_reusable_run(
    db: AsyncSession,
    *,
    revision_id: uuid.UUID,
    stage: str,
    branch: str,
    input_hash: str,
    model_id: str,
    prompt_version: str,
) -> ModelRun | None:
    res = await db.execute(
        select(ModelRun)
        .where(
            ModelRun.revision_id == revision_id,
            ModelRun.stage == stage,
            ModelRun.branch == branch,
            ModelRun.input_hash == input_hash,
            ModelRun.model_id == model_id,
            ModelRun.prompt_version == prompt_version,
            ModelRun.status == "succeeded",
        )
        .order_by(ModelRun.created_at.desc())
    )
    return res.scalars().first()


def _normalize_claim_text(text: str) -> str:
    return re.sub(r"[\s，。、；：！？（）()]+", "", text).lower()


def _detect_risk_tokens(text: str) -> set[str]:
    found: set[str] = set()
    for kw in LIMITING_KEYWORDS:
        if kw in text:
            found.add(kw)
    for num in re.findall(r"\d+|一|二|两|三|四|五|六|七|八|九|十", text):
        found.add(f"num:{num}")
    return found


def build_review_graph(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    provider_a: ReviewModelProvider | None = None,
    provider_b: ReviewModelProvider | None = None,
) -> Any:
    """Assemble the bounded LangGraph StateGraph per TECH_SPEC 5.2.1."""

    def _get_providers() -> tuple[ReviewModelProvider, ReviewModelProvider]:
        bundle = get_provider_bundle()
        pa = provider_a or bundle.review_a
        pb = provider_b or bundle.review_b
        if pa.model_id == pb.model_id:
            raise ValueError("Dual-review branches must use distinct model_id values.")
        return pa, pb

    async def check_input(state: ReviewGraphState) -> dict[str, Any]:
        job_id = uuid.UUID(state["job_id"])
        rev_id = uuid.UUID(state["revision_id"])
        lease_token = uuid.UUID(state["lease_token"])
        async with session_factory() as db:
            ok, superseded = await _verify_lease_and_input(
                db, job_id, lease_token, state["input_hash"]
            )
            if superseded:
                return {"valid_input": False, "superseded": True, "final_status": "superseded"}
            if not ok:
                return {"valid_input": False, "fatal_error": "LEASE_LOST", "final_status": "failed"}

            rev, segs = await _load_revision_segments(db, rev_id)
            if rev is None or not segs:
                return {
                    "valid_input": False,
                    "fatal_error": "MISSING_SEGMENTS",
                    "final_status": "failed",
                }
            if any(rs.source.verification != "verified" for rs in rev.revision_sources):
                return {
                    "valid_input": False,
                    "fatal_error": "UNVERIFIED_SOURCE",
                    "final_status": "failed",
                }
            return {
                "valid_input": True,
                "superseded": False,
                "region_code": rev.policy.region_code,
                "matter_code": rev.policy.matter_code,
                "policy_title": rev.policy.title,
            }

    async def _run_extract_branch(
        state: ReviewGraphState, branch: Literal["a", "b"]
    ) -> dict[str, Any]:
        key = "extract_a" if branch == "a" else "extract_b"
        if not state.get("valid_input"):
            return {key: {"status": "skipped", "error_code": state.get("fatal_error")}}

        pa, pb = _get_providers()
        provider = pa if branch == "a" else pb
        job_id = uuid.UUID(state["job_id"])
        rev_id = uuid.UUID(state["revision_id"])
        lease_token = uuid.UUID(state["lease_token"])
        input_hash = state["input_hash"]

        async with session_factory() as db:
            reusable = await _find_reusable_run(
                db,
                revision_id=rev_id,
                stage="extract",
                branch=branch,
                input_hash=input_hash,
                model_id=provider.model_id,
                prompt_version=provider.prompt_version,
            )
            if reusable is not None and reusable.typed_result is not None:
                return {
                    key: {
                        "status": "succeeded",
                        "run_id": str(reusable.id),
                        "reused": True,
                        "model_id": reusable.model_id,
                    }
                }

            rev, segs = await _load_revision_segments(db, rev_id)
            assert rev is not None
            seg_dicts = [
                {
                    "id": str(s.id),
                    "ordinal": s.ordinal,
                    "page": s.page,
                    "section": s.section,
                    "paragraph": s.paragraph,
                    "text": s.text,
                }
                for s in segs
            ]

            run = ModelRun(
                job_id=job_id,
                revision_id=rev_id,
                stage="extract",
                branch=branch,
                model_id=provider.model_id,
                prompt_version=provider.prompt_version,
                input_hash=input_hash,
                status="running",
            )
            db.add(run)
            await db.commit()
            await db.refresh(run)

            try:
                out, meta = await provider.extract_claims(
                    region_code=state["region_code"],
                    matter_code=state["matter_code"],
                    title=state["policy_title"],
                    segments=seg_dicts,
                )
            except (ProviderTransientError, ProviderFatalError, Exception) as exc:
                err_code = getattr(exc, "code", type(exc).__name__)
                run.status = "failed"
                run.error_code = str(err_code)
                await db.commit()
                return {key: {"status": "failed", "run_id": str(run.id), "error_code": str(err_code)}}

            ok, superseded = await _verify_lease_and_input(db, job_id, lease_token, input_hash)
            if not ok:
                run.status = "failed"
                run.error_code = "SUPERSEDED" if superseded else "LEASE_LOST"
                await db.commit()
                return {
                    key: {
                        "status": "failed",
                        "run_id": str(run.id),
                        "error_code": run.error_code,
                    }
                }

            run.status = "succeeded"
            run.reported_version = meta.reported_version
            run.typed_result = out.model_dump()
            run.usage = meta.usage
            run.latency_ms = meta.latency_ms
            await db.commit()
            return {
                key: {
                    "status": "succeeded",
                    "run_id": str(run.id),
                    "reused": False,
                    "model_id": provider.model_id,
                }
            }

    async def extract_a(state: ReviewGraphState) -> dict[str, Any]:
        return await _run_extract_branch(state, "a")

    async def extract_b(state: ReviewGraphState) -> dict[str, Any]:
        return await _run_extract_branch(state, "b")

    async def align(state: ReviewGraphState) -> dict[str, Any]:
        if state.get("superseded"):
            return {"final_status": "superseded"}
        if not state.get("valid_input"):
            return {"final_status": "failed"}

        ea = state.get("extract_a", {})
        eb = state.get("extract_b", {})
        if ea.get("status") != "succeeded" or eb.get("status") != "succeeded":
            return {"final_status": "partial"}

        rev_id = uuid.UUID(state["revision_id"])
        async with session_factory() as db:
            run_a = await db.get(ModelRun, uuid.UUID(ea["run_id"]))
            run_b = await db.get(ModelRun, uuid.UUID(eb["run_id"]))
            _, segs = await _load_revision_segments(db, rev_id)
            seg_map = {str(s.id): s for s in segs}

            out_a = ExtractionOutput.model_validate(run_a.typed_result) if run_a and run_a.typed_result else ExtractionOutput(summary="", claims=[])
            out_b = ExtractionOutput.model_validate(run_b.typed_result) if run_b and run_b.typed_result else ExtractionOutput(summary="", claims=[])

            def _anchor_key(draft: Any) -> str:
                seg_ids = sorted({q.segment_id for q in draft.quotes})
                return f"{draft.slot}|{draft.group_id}|{','.join(seg_ids)}|{_normalize_claim_text(draft.statement)[:24]}"

            # Match A and B claims by anchor or normalized statement + slot
            matched_b_indices: set[int] = set()
            aligned: list[dict[str, Any]] = []
            checklist: list[dict[str, Any]] = []

            for idx_a, ca in enumerate(out_a.claims):
                best_b_idx: int | None = None
                norm_a = _normalize_claim_text(ca.statement)
                segs_a = {q.segment_id for q in ca.quotes}
                for idx_b, cb in enumerate(out_b.claims):
                    if idx_b in matched_b_indices:
                        continue
                    norm_b = _normalize_claim_text(cb.statement)
                    segs_b = {q.segment_id for q in cb.quotes}
                    if ca.slot == cb.slot and (
                        norm_a == norm_b
                        or (segs_a and segs_a == segs_b and ca.group_id == cb.group_id)
                    ):
                        best_b_idx = idx_b
                        break

                matched_cb: Any = out_b.claims[best_b_idx] if best_b_idx is not None else None
                if best_b_idx is not None:
                    matched_b_indices.add(best_b_idx)

                claim_key = f"c_{idx_a}_{best_b_idx if best_b_idx is not None else 'only_a'}"
                # Verify quotes verbatim in segment text
                valid_quotes: list[dict[str, Any]] = []
                quote_issues: list[str] = []
                for q in ca.quotes:
                    seg = seg_map.get(q.segment_id)
                    if seg is None:
                        quote_issues.append("quote_segment_not_in_revision")
                        continue
                    span = locate_quote_in_segment(seg.text, q.quote)
                    if span is None:
                        quote_issues.append("quote_not_found_or_ambiguous")
                        continue
                    valid_quotes.append(
                        {
                            "segment_id": q.segment_id,
                            "quote": q.quote,
                            "start_cp": span[0],
                            "end_cp": span[1],
                        }
                    )

                needs_review = False
                disagreement = False
                block_reasons: list[str] = list(quote_issues)
                if not valid_quotes:
                    block_reasons.append("missing_evidence")
                    needs_review = True
                if ca.direct_or_inferred == "gap" or ca.missing:
                    block_reasons.append("missing_key_slot")
                    needs_review = True
                if ca.counterexample:
                    needs_review = True
                if ca.direct_or_inferred == "inferred":
                    needs_review = True

                # Check agreement with B
                if matched_cb is None:
                    disagreement = True
                    needs_review = True
                    block_reasons.append("only_branch_a_extracted")
                else:
                    if _normalize_claim_text(ca.statement) != _normalize_claim_text(matched_cb.statement):
                        disagreement = True
                        needs_review = True
                    if _detect_risk_tokens(ca.statement) != _detect_risk_tokens(matched_cb.statement):
                        disagreement = True
                        needs_review = True
                    if ca.direct_or_inferred != matched_cb.direct_or_inferred:
                        disagreement = True
                        needs_review = True

                # Check if statement alters/narrows key limiting tokens from its own quote
                for vq in valid_quotes:
                    q_text = str(vq["quote"])
                    if "家庭" in q_text and "家庭" not in ca.statement and "仅限本人" in ca.statement:
                        block_reasons.append("scope_narrowed_from_quote")
                        needs_review = True

                # Determine risk level
                if (
                    not valid_quotes
                    or ca.direct_or_inferred == "gap"
                    or "quote_not_found_or_ambiguous" in quote_issues
                    or "scope_narrowed_from_quote" in block_reasons
                ):
                    risk = "p1_block"
                elif disagreement or ca.counterexample:
                    risk = "p2_conflict"
                elif ca.direct_or_inferred == "inferred":
                    risk = "p3_inferred"
                else:
                    risk = "p4_direct"

                entry = {
                    "claim_key": claim_key,
                    "slot": ca.slot,
                    "subject": ca.subject,
                    "scope": ca.scope,
                    "statement": ca.statement,
                    "kind": ca.direct_or_inferred,
                    "critical": ca.critical,
                    "group_id": ca.group_id,
                    "inference_premise": ca.inference_premise,
                    "missing": ca.missing,
                    "counterexample": ca.counterexample,
                    "quotes": valid_quotes,
                    "risk": risk,
                    "block_reasons": sorted(set(block_reasons)),
                    "branch_a": ca.model_dump(),
                    "branch_b": matched_cb.model_dump() if matched_cb is not None else None,
                    "summary": out_a.summary or out_b.summary,
                }
                aligned.append(entry)
                if needs_review:
                    checklist.append(
                        {
                            "claim_key": claim_key,
                            "slot": ca.slot,
                            "statement": ca.statement,
                            "branch_a_statement": ca.statement,
                            "branch_b_statement": matched_cb.statement if matched_cb else None,
                            "quotes": [
                                {"segment_id": q["segment_id"], "quote": q["quote"]}
                                for q in valid_quotes
                            ],
                        }
                    )

            # Claims extracted ONLY by branch B
            for idx_b, cb in enumerate(out_b.claims):
                if idx_b in matched_b_indices:
                    continue
                claim_key = f"c_only_b_{idx_b}"
                valid_quotes = []
                quote_issues = []
                for q in cb.quotes:
                    seg = seg_map.get(q.segment_id)
                    if seg is None:
                        quote_issues.append("quote_segment_not_in_revision")
                        continue
                    span = locate_quote_in_segment(seg.text, q.quote)
                    if span is None:
                        quote_issues.append("quote_not_found_or_ambiguous")
                        continue
                    valid_quotes.append(
                        {
                            "segment_id": q.segment_id,
                            "quote": q.quote,
                            "start_cp": span[0],
                            "end_cp": span[1],
                        }
                    )
                block_reasons = sorted(set(quote_issues + ["only_branch_b_extracted"] + ([] if valid_quotes else ["missing_evidence"])))
                risk = "p1_block" if not valid_quotes else "p2_conflict"
                entry = {
                    "claim_key": claim_key,
                    "slot": cb.slot,
                    "subject": cb.subject,
                    "scope": cb.scope,
                    "statement": cb.statement,
                    "kind": cb.direct_or_inferred,
                    "critical": cb.critical,
                    "group_id": cb.group_id,
                    "inference_premise": cb.inference_premise,
                    "missing": cb.missing,
                    "counterexample": cb.counterexample,
                    "quotes": valid_quotes,
                    "risk": risk,
                    "block_reasons": block_reasons,
                    "branch_a": None,
                    "branch_b": cb.model_dump(),
                    "summary": out_a.summary or out_b.summary,
                }
                aligned.append(entry)
                checklist.append(
                    {
                        "claim_key": claim_key,
                        "slot": cb.slot,
                        "statement": cb.statement,
                        "branch_a_statement": None,
                        "branch_b_statement": cb.statement,
                        "quotes": [
                            {"segment_id": q["segment_id"], "quote": q["quote"]}
                            for q in valid_quotes
                        ],
                    }
                )

            review_input_hash = canonical_hash(
                {
                    "input_hash": state["input_hash"],
                    "extract_a_run": ea["run_id"],
                    "extract_b_run": eb["run_id"],
                    "checklist": checklist,
                }
            )
            return {
                "aligned_claims": aligned,
                "review_checklist": checklist,
                "review_input_hash": review_input_hash,
            }

    async def _run_cross_branch(
        state: ReviewGraphState, branch: Literal["a", "b"]
    ) -> dict[str, Any]:
        pa, pb = _get_providers()
        provider = pa if branch == "a" else pb
        job_id = uuid.UUID(state["job_id"])
        rev_id = uuid.UUID(state["revision_id"])
        lease_token = uuid.UUID(state["lease_token"])
        r_hash = state["review_input_hash"]

        async with session_factory() as db:
            reusable = await _find_reusable_run(
                db,
                revision_id=rev_id,
                stage="cross_review",
                branch=branch,
                input_hash=r_hash,
                model_id=provider.model_id,
                prompt_version=provider.prompt_version,
            )
            if reusable is not None and reusable.typed_result is not None:
                return {"status": "succeeded", "run_id": str(reusable.id), "reused": True}

            _, segs = await _load_revision_segments(db, rev_id)
            seg_dicts = [{"id": str(s.id), "ordinal": s.ordinal, "text": s.text} for s in segs]

            run = ModelRun(
                job_id=job_id,
                revision_id=rev_id,
                stage="cross_review",
                branch=branch,
                model_id=provider.model_id,
                prompt_version=provider.prompt_version,
                input_hash=r_hash,
                status="running",
            )
            db.add(run)
            await db.commit()
            await db.refresh(run)

            try:
                out, meta = await provider.cross_review(
                    region_code=state["region_code"],
                    matter_code=state["matter_code"],
                    segments=seg_dicts,
                    checklist=state["review_checklist"],
                )
            except (ProviderTransientError, ProviderFatalError, Exception) as exc:
                err_code = getattr(exc, "code", type(exc).__name__)
                run.status = "failed"
                run.error_code = str(err_code)
                await db.commit()
                return {"status": "failed", "run_id": str(run.id), "error_code": str(err_code)}

            ok, superseded = await _verify_lease_and_input(
                db, job_id, lease_token, state["input_hash"]
            )
            if not ok:
                run.status = "failed"
                run.error_code = "SUPERSEDED" if superseded else "LEASE_LOST"
                await db.commit()
                return {"status": "failed", "run_id": str(run.id), "error_code": run.error_code}

            run.status = "succeeded"
            run.reported_version = meta.reported_version
            run.typed_result = out.model_dump()
            run.usage = meta.usage
            run.latency_ms = meta.latency_ms
            await db.commit()
            return {"status": "succeeded", "run_id": str(run.id), "reused": False}

    async def cross_review(state: ReviewGraphState) -> dict[str, Any]:
        ca, cb = await asyncio.gather(
            _run_cross_branch(state, "a"),
            _run_cross_branch(state, "b"),
        )
        return {"cross_a": ca, "cross_b": cb}

    async def coverage_check(state: ReviewGraphState) -> dict[str, Any]:
        rev_id = uuid.UUID(state["revision_id"])
        aligned = state.get("aligned_claims", [])
        linked_seg_ids: set[str] = set()
        for entry in aligned:
            for q in entry.get("quotes", []):
                linked_seg_ids.add(str(q["segment_id"]))

        gaps: list[dict[str, Any]] = []
        async with session_factory() as db:
            _, segs = await _load_revision_segments(db, rev_id)
            for seg in segs:
                sid = str(seg.id)
                has_limiting = any(kw in seg.text for kw in LIMITING_KEYWORDS) or bool(
                    re.search(r"\d+", seg.text)
                )
                if has_limiting and sid not in linked_seg_ids:
                    gaps.append(
                        {
                            "segment_id": sid,
                            "ordinal": seg.ordinal,
                            "reason": "unlinked_limiting_segment",
                            "excerpt": seg.text[:160],
                            "resolved": False,
                        }
                    )
        return {"coverage_gaps": gaps}

    async def partial_fail(state: ReviewGraphState) -> dict[str, Any]:
        job_id = uuid.UUID(state["job_id"])
        rev_id = uuid.UUID(state["revision_id"])
        lease_token = uuid.UUID(state["lease_token"])
        failed_branches: list[str] = []
        for stage_key, label in (
            ("extract_a", "extract:a"),
            ("extract_b", "extract:b"),
            ("cross_a", "cross_review:a"),
            ("cross_b", "cross_review:b"),
        ):
            info = state.get(stage_key)
            if isinstance(info, dict) and info.get("status") == "failed":
                failed_branches.append(label)

        async with session_factory() as db:
            ok, superseded = await _verify_lease_and_input(
                db, job_id, lease_token, state["input_hash"]
            )
            job = await db.get(Job, job_id)
            rev = await db.get(Revision, rev_id)
            if superseded or state.get("superseded"):
                if job:
                    job.state = "superseded"
                    job.stage = "superseded"
                    job.lease_until = None
                    job.lease_token = None
                await db.commit()
                return {"final_status": "superseded"}
            if not ok:
                return {"final_status": "failed"}

            if job:
                job.state = "partial" if failed_branches else "failed"
                job.stage = "partial_failed"
                job.failed_branches = failed_branches
                job.last_error = state.get("fatal_error") or f"部分分支失败: {', '.join(failed_branches)}"
                job.lease_until = None
                job.lease_token = None
            if rev and rev.state not in ("published", "withdrawn"):
                rev.state = "analysis_failed"
            await db.commit()
        return {"final_status": "partial" if failed_branches else "failed"}

    async def save_review_queue(state: ReviewGraphState) -> dict[str, Any]:
        job_id = uuid.UUID(state["job_id"])
        rev_id = uuid.UUID(state["revision_id"])
        lease_token = uuid.UUID(state["lease_token"])
        input_hash = state["input_hash"]

        async with session_factory() as db:
            ok, superseded = await _verify_lease_and_input(db, job_id, lease_token, input_hash)
            job = await db.get(Job, job_id)
            if superseded:
                if job:
                    job.state = "superseded"
                    job.lease_until = None
                    job.lease_token = None
                    await db.commit()
                return {"final_status": "superseded"}
            if not ok:
                return {"final_status": "failed"}

            rev = await db.get(Revision, rev_id)
            if rev is None or rev.state in ("published", "withdrawn"):
                return {"final_status": "superseded"}

            # Load cross-review verdicts if executed
            cross_verdicts: dict[str, list[tuple[str, uuid.UUID, Any]]] = {}
            for branch_key, branch_name in (("cross_a", "a"), ("cross_b", "b")):
                cinfo = state.get(branch_key)
                if isinstance(cinfo, dict) and cinfo.get("status") == "succeeded":
                    run_obj = await db.get(ModelRun, uuid.UUID(cinfo["run_id"]))
                    if run_obj and run_obj.typed_result:
                        parsed_cv = CrossReviewOutput.model_validate(run_obj.typed_result)
                        for v in parsed_cv.verdicts:
                            cross_verdicts.setdefault(v.claim_key, []).append(
                                (branch_name, run_obj.id, v)
                            )

            # Clear old draft claims/findings/rule_groups for this revision before writing fresh queue
            await db.execute(delete(Finding).where(Finding.revision_id == rev_id))
            await db.execute(delete(RuleGroup).where(RuleGroup.revision_id == rev_id))
            await db.execute(delete(Claim).where(Claim.revision_id == rev_id))
            await db.flush()

            ea_run_id = uuid.UUID(state["extract_a"]["run_id"])
            eb_run_id = uuid.UUID(state["extract_b"]["run_id"])

            aligned = state.get("aligned_claims", [])
            group_claims: dict[str, list[str]] = {}
            group_evidences: dict[str, list[str]] = {}
            summary_text: str | None = None

            for entry in aligned:
                if not summary_text and entry.get("summary"):
                    summary_text = str(entry["summary"])

                # Create Evidence rows
                created_ev_ids: list[str] = []
                for q in entry.get("quotes", []):
                    ev = Evidence(
                        segment_id=uuid.UUID(q["segment_id"]),
                        start_cp=int(q["start_cp"]),
                        end_cp=int(q["end_cp"]),
                        quote=str(q["quote"]),
                        quote_hash=sha256_text(str(q["quote"])),
                    )
                    db.add(ev)
                    await db.flush()
                    created_ev_ids.append(str(ev.id))

                # Escalate risk if cross-review found contradicted or insufficient
                risk = str(entry["risk"])
                block_reasons = list(entry.get("block_reasons", []))
                cv_list = cross_verdicts.get(str(entry["claim_key"]), [])
                for _bname, _rid, v in cv_list:
                    if v.verdict in ("contradicted", "insufficient"):
                        risk = "p1_block"
                        reason_tag = f"cross_review_{v.verdict}"
                        if reason_tag not in block_reasons:
                            block_reasons.append(reason_tag)
                    elif v.verdict == "incomplete" and risk == "p4_direct":
                        risk = "p2_conflict"

                chash = compute_claim_content_hash(
                    slot=str(entry["slot"]),
                    subject=str(entry["subject"]),
                    scope=str(entry["scope"]),
                    text=str(entry["statement"]),
                    kind=str(entry["kind"]),
                    critical=bool(entry["critical"]),
                    group_id=str(entry["group_id"]),
                    evidence_ids=created_ev_ids,
                )
                claim = Claim(
                    revision_id=rev_id,
                    slot=str(entry["slot"]),
                    subject=str(entry["subject"]),
                    scope=str(entry["scope"]),
                    text=str(entry["statement"]),
                    kind=str(entry["kind"]),
                    critical=bool(entry["critical"]),
                    risk=risk,
                    content_hash=chash,
                    decision="pending",
                    group_id=str(entry["group_id"]),
                    inference_premise=entry.get("inference_premise"),
                    missing_info=entry.get("missing"),
                    counterexample=entry.get("counterexample"),
                    block_reasons=block_reasons,
                )
                db.add(claim)
                await db.flush()

                for eid in created_ev_ids:
                    db.add(
                        ClaimEvidence(
                            claim_id=claim.id,
                            evidence_id=uuid.UUID(eid),
                            relation="support",
                        )
                    )

                gid = str(entry["group_id"])
                group_claims.setdefault(gid, []).append(str(claim.id))
                group_evidences.setdefault(gid, []).extend(created_ev_ids)

                # Save per-branch extract findings
                for bname, run_id, bdata in (
                    ("a", ea_run_id, entry.get("branch_a")),
                    ("b", eb_run_id, entry.get("branch_b")),
                ):
                    if bdata is not None:
                        verdict = "supported" if created_ev_ids else "insufficient"
                        reason = f"分支 {bname.upper()} 提取：{bdata.get('statement', '')[:120]}"
                        missing = [bdata["missing"]] if bdata.get("missing") else []
                    else:
                        verdict = "incomplete"
                        reason = f"分支 {bname.upper()} 未提取该结论。"
                        missing = ["not_extracted"]
                    db.add(
                        Finding(
                            run_id=run_id,
                            revision_id=rev_id,
                            claim_id=claim.id,
                            branch=bname,
                            stage="extract",
                            verdict=verdict,
                            reason_summary=reason,
                            evidence_ids=created_ev_ids,
                            missing_slots=missing,
                        )
                    )

                # Save cross-review findings
                for bname, run_id, v in cv_list:
                    db.add(
                        Finding(
                            run_id=run_id,
                            revision_id=rev_id,
                            claim_id=claim.id,
                            branch=bname,
                            stage="cross_review",
                            verdict=v.verdict,
                            reason_summary=v.reason_summary,
                            evidence_ids=created_ev_ids,
                            missing_slots=v.missing_slots,
                        )
                    )

            # Create default rule_groups for admin review
            for gid, cids in group_claims.items():
                eids = sorted(set(group_evidences.get(gid, [])))
                rule_key = _default_rule_key_for_group(gid)
                rule_ver = "v1" if rule_key else None
                db.add(
                    RuleGroup(
                        revision_id=rev_id,
                        group_id=gid,
                        required_claim_ids=sorted(cids),
                        required_evidence_ids=eids,
                        rule_key=rule_key,
                        rule_version=rule_ver,
                        reviewed_hash=compute_rule_group_hash(
                            group_id=gid,
                            required_claim_ids=cids,
                            required_evidence_ids=eids,
                            rule_key=rule_key,
                            rule_version=rule_ver,
                        ),
                    )
                )

            rev.summary = summary_text or rev.summary or "已完成双路独立提取，待人工逐条核验。"
            rev.coverage_gaps = state.get("coverage_gaps", [])
            rev.state = "in_review"
            rev.lock_version += 1

            if job:
                job.state = "succeeded"
                job.stage = "completed"
                job.failed_branches = []
                job.last_error = None
                job.lease_until = None
                job.lease_token = None
            await db.commit()
        return {"final_status": "succeeded"}

    def _route_after_align(state: ReviewGraphState) -> str:
        if state.get("final_status") in ("partial", "failed", "superseded"):
            return "partial_fail"
        if state.get("review_checklist"):
            return "cross_review"
        return "coverage_check"

    def _route_after_cross(state: ReviewGraphState) -> str:
        ca = state.get("cross_a", {})
        cb = state.get("cross_b", {})
        if ca.get("status") != "succeeded" or cb.get("status") != "succeeded":
            return "partial_fail"
        return "coverage_check"

    graph = StateGraph(ReviewGraphState)
    graph.add_node("check_input", check_input)
    graph.add_node("extract_a", extract_a)
    graph.add_node("extract_b", extract_b)
    graph.add_node("align", align)
    graph.add_node("cross_review", cross_review)
    graph.add_node("coverage_check", coverage_check)
    graph.add_node("partial_fail", partial_fail)
    graph.add_node("save_review_queue", save_review_queue)

    graph.add_edge(START, "check_input")
    graph.add_edge("check_input", "extract_a")
    graph.add_edge("check_input", "extract_b")
    graph.add_edge(["extract_a", "extract_b"], "align")
    graph.add_conditional_edges(
        "align",
        _route_after_align,
        {
            "partial_fail": "partial_fail",
            "cross_review": "cross_review",
            "coverage_check": "coverage_check",
        },
    )
    graph.add_conditional_edges(
        "cross_review",
        _route_after_cross,
        {
            "partial_fail": "partial_fail",
            "coverage_check": "coverage_check",
        },
    )
    graph.add_edge("coverage_check", "save_review_queue")
    graph.add_edge("save_review_queue", END)
    graph.add_edge("partial_fail", END)

    return graph.compile()


def _default_rule_key_for_group(group_id: str) -> str | None:
    mapping = {
        "ownership": "property_fee_ownership",
        "loan": "property_fee_loan",
        "frequency": "property_fee_frequency",
        "channel": "property_fee_channel",
        "rent_scope": "rent_extract_scope",
    }
    return mapping.get(group_id)
