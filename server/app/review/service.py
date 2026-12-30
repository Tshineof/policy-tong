from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.clock import utc_now
from app.core.errors import AppError
from app.core.security import canonical_hash
from app.db.models import (
    Claim,
    ClaimEvidence,
    Evidence,
    Finding,
    Job,
    Policy,
    RetrievalSet,
    ReviewDecision,
    Revision,
    RevisionSource,
    RuleGroup,
    Source,
)
from app.publication.service import (
    compute_claim_content_hash,
    compute_rule_group_hash,
    derive_business_effect,
    evaluate_claim_can_batch,
)

RISK_PRIORITY = {
    "p1_block": 1,
    "p2_conflict": 2,
    "p3_inferred": 3,
    "p4_direct": 4,
}


async def compute_revision_input_hash(db: AsyncSession, revision_id: uuid.UUID) -> str:
    rs_res = await db.execute(
        select(RevisionSource)
        .options(selectinload(RevisionSource.source))
        .where(RevisionSource.revision_id == revision_id)
    )
    rows = sorted(
        [(str(rs.source_id), rs.source.sha256, rs.purpose) for rs in rs_res.scalars().all()]
    )
    return canonical_hash({"revision_id": str(revision_id), "sources": rows})


async def create_revision(
    db: AsyncSession,
    *,
    source_ids: list[uuid.UUID],
    policy_id: uuid.UUID | None = None,
    title: str | None = None,
    issuer: str | None = None,
    doc_no: str | None = None,
    region_code: str | None = None,
    matter_code: str | None = None,
    previous_id: uuid.UUID | None = None,
    issued_on: date | None = None,
    valid_from: date | None = None,
    valid_until_exclusive: date | None = None,
    date_notes: str | None = None,
) -> Revision:
    if not source_ids:
        raise AppError(status_code=400, code="SOURCES_REQUIRED", message="至少需要关联一份来源材料。")

    sources = (
        await db.execute(select(Source).where(Source.id.in_(source_ids)))
    ).scalars().all()
    if len(sources) != len(set(source_ids)):
        raise AppError(status_code=404, code="SOURCE_NOT_FOUND", message="部分来源不存在。")

    if policy_id is not None:
        policy = await db.get(Policy, policy_id)
        if policy is None:
            raise AppError(status_code=404, code="POLICY_NOT_FOUND", message="政策主题不存在。")
    else:
        first_src = sources[0]
        if not title:
            title = first_src.title or "未命名政策"
        policy = Policy(
            title=title,
            issuer=issuer or first_src.publisher,
            doc_no=doc_no,
            region_code=region_code or first_src.region_code,
            matter_code=matter_code or first_src.matter_code,
        )
        db.add(policy)
        await db.flush()

    max_rev = (
        await db.execute(select(func.max(Revision.rev_no)).where(Revision.policy_id == policy.id))
    ).scalar_one_or_none()
    next_rev_no = (max_rev or 0) + 1

    revision = Revision(
        policy_id=policy.id,
        rev_no=next_rev_no,
        previous_id=previous_id,
        state="draft",
        issued_on=issued_on,
        valid_from=valid_from,
        valid_until_exclusive=valid_until_exclusive,
        validity_verified=False,
        date_notes=date_notes,
        lock_version=1,
    )
    db.add(revision)
    await db.flush()

    for idx, sid in enumerate(dict.fromkeys(source_ids)):
        db.add(
            RevisionSource(
                revision_id=revision.id,
                source_id=sid,
                purpose="body" if idx == 0 else "attachment",
            )
        )
    await db.flush()

    revision.input_hash = await compute_revision_input_hash(db, revision.id)
    await db.commit()
    await db.refresh(revision)
    return revision


async def enqueue_analyze_revision(
    db: AsyncSession, *, revision_id: uuid.UUID
) -> tuple[Revision, Job]:
    rev_res = await db.execute(
        select(Revision)
        .options(selectinload(Revision.revision_sources).selectinload(RevisionSource.source))
        .where(Revision.id == revision_id)
        .with_for_update()
    )
    rev = rev_res.scalar_one_or_none()
    if rev is None:
        raise AppError(status_code=404, code="REVISION_NOT_FOUND", message="修订不存在。")
    if rev.state in ("published", "withdrawn"):
        raise AppError(status_code=409, code="REVISION_IMMUTABLE", message="已发布或撤回修订不可重新分析。")

    if not rev.revision_sources or any(
        rs.source.verification != "verified" for rs in rev.revision_sources
    ):
        raise AppError(
            status_code=409,
            code="SOURCE_NOT_VERIFIED",
            message="请先核验所有关联原文快照后再发起外部分析。",
        )

    input_hash = await compute_revision_input_hash(db, rev.id)
    rev.input_hash = input_hash

    # Deduplicate active analyze job for same revision + input_hash
    active_job = (
        await db.execute(
            select(Job).where(
                Job.type == "analyze_revision",
                Job.revision_id == rev.id,
                Job.input_hash == input_hash,
                Job.state.in_(("queued", "running")),
            )
        )
    ).scalars().first()
    if active_job is not None:
        return rev, active_job

    # Mark stale queued/running analyze jobs for this revision superseded
    stale_jobs = (
        await db.execute(
            select(Job).where(
                Job.type == "analyze_revision",
                Job.revision_id == rev.id,
                Job.state.in_(("queued", "running", "partial")),
                Job.input_hash != input_hash,
            )
        )
    ).scalars().all()
    for sj in stale_jobs:
        sj.state = "superseded"

    rev.state = "analyzing"
    job = Job(
        type="analyze_revision",
        revision_id=rev.id,
        input_hash=input_hash,
        state="queued",
        stage="extract",
        available_at=utc_now(),
    )
    db.add(job)
    await db.commit()
    await db.refresh(rev)
    await db.refresh(job)
    return rev, job


async def patch_revision(
    db: AsyncSession,
    *,
    revision_id: uuid.UUID,
    expected_lock_version: int,
    updates: dict[str, Any],
) -> tuple[Revision, dict[str, Any]]:
    rev_res = await db.execute(
        select(Revision)
        .options(
            selectinload(Revision.claims).selectinload(Claim.evidence_links),
            selectinload(Revision.rule_groups),
        )
        .where(Revision.id == revision_id)
        .with_for_update()
    )
    rev = rev_res.scalar_one_or_none()
    if rev is None:
        raise AppError(status_code=404, code="REVISION_NOT_FOUND", message="修订不存在。")
    if rev.lock_version != expected_lock_version:
        raise AppError(
            status_code=412,
            code="REVISION_CHANGED",
            message="修订已被修改，请先刷新获取最新锁版本。",
        )
    if rev.state in ("published", "withdrawn"):
        raise AppError(status_code=409, code="REVISION_IMMUTABLE", message="已发布或撤回的修订不可原地修改。")

    affected_claim_ids: list[str] = []
    requires_reanalyze = False
    requires_reindex = False

    # Only retire ready retrieval sets when index-affecting content changes;
    # toggling validity_verified or date metadata does NOT invalidate RetrievalUnits!
    for field in ("issued_on", "valid_from", "valid_until_exclusive", "validity_verified", "date_notes", "repealed_on"):
        if field in updates:
            setattr(rev, field, updates[field])
    if "summary" in updates:
        rev.summary = updates["summary"]
        requires_reindex = True

    if "coverage_gaps" in updates and updates["coverage_gaps"] is not None:
        rev.coverage_gaps = updates["coverage_gaps"]

    # Update individual claims -> invalidates their prior approval!
    claim_edits = updates.get("claims") or []
    claims_by_id = {str(c.id): c for c in rev.claims}
    for edit in claim_edits:
        cid = str(edit["claim_id"])
        claim = claims_by_id.get(cid)
        if claim is None:
            raise AppError(status_code=404, code="CLAIM_NOT_FOUND", message=f"未找到结论：{cid}")
        changed = False
        for f in ("text", "slot", "subject", "scope", "kind", "critical", "group_id", "inference_premise", "missing_info", "risk", "block_reasons"):
            if f in edit and edit[f] is not None:
                setattr(claim, f, edit[f])
                changed = True
        if changed:
            ev_ids = [str(link.evidence_id) for link in claim.evidence_links]
            claim.content_hash = compute_claim_content_hash(
                slot=claim.slot,
                subject=claim.subject,
                scope=claim.scope,
                text=claim.text,
                kind=claim.kind,
                critical=claim.critical,
                group_id=claim.group_id,
                evidence_ids=ev_ids,
            )
            # Invalidate approval on edit
            claim.decision = "pending"
            affected_claim_ids.append(cid)
            requires_reindex = True

    # Update rule_groups if provided -> invalidates affected group claims or index
    rg_edits = updates.get("rule_groups") or []
    rg_by_gid = {rg.group_id: rg for rg in rev.rule_groups}
    for rg_edit in rg_edits:
        gid = str(rg_edit["group_id"])
        req_cids = [str(x) for x in rg_edit.get("required_claim_ids", [])]
        req_eids = [str(x) for x in rg_edit.get("required_evidence_ids", [])]
        rkey = rg_edit.get("rule_key")
        rver = rg_edit.get("rule_version")
        rhash = compute_rule_group_hash(
            group_id=gid,
            required_claim_ids=req_cids,
            required_evidence_ids=req_eids,
            rule_key=rkey,
            rule_version=rver,
        )
        rg = rg_by_gid.get(gid)
        if rg is None:
            db.add(
                RuleGroup(
                    revision_id=rev.id,
                    group_id=gid,
                    required_claim_ids=req_cids,
                    required_evidence_ids=req_eids,
                    rule_key=rkey,
                    rule_version=rver,
                    reviewed_hash=rhash,
                )
            )
        else:
            rg.required_claim_ids = req_cids
            rg.required_evidence_ids = req_eids
            rg.rule_key = rkey
            rg.rule_version = rver
            rg.reviewed_hash = rhash
        requires_reindex = True

    # Adding sources forces full re-analysis
    if "source_ids" in updates and updates["source_ids"] is not None:
        new_src_ids = [uuid.UUID(str(s)) for s in updates["source_ids"]]
        existing_rs = (
            await db.execute(select(RevisionSource).where(RevisionSource.revision_id == rev.id))
        ).scalars().all()
        existing_ids = {rs.source_id for rs in existing_rs}
        if set(new_src_ids) != existing_ids:
            for rs in existing_rs:
                if rs.source_id not in new_src_ids:
                    await db.delete(rs)
            for sid in new_src_ids:
                if sid not in existing_ids:
                    db.add(RevisionSource(revision_id=rev.id, source_id=sid, purpose="attachment"))
            await db.flush()
            rev.input_hash = await compute_revision_input_hash(db, rev.id)
            for c in rev.claims:
                c.decision = "pending"
                affected_claim_ids.append(str(c.id))
            requires_reanalyze = True
            requires_reindex = True

    # Expire any ready retrieval sets if content changed
    if requires_reindex:
        ready_sets = (
            await db.execute(
                select(RetrievalSet).where(
                    RetrievalSet.revision_id == rev.id,
                    RetrievalSet.state == "ready",
                )
            )
        ).scalars().all()
        for rset in ready_sets:
            rset.state = "retired"

    rev.lock_version += 1
    await db.commit()
    await db.refresh(rev)
    return rev, {
        "affected_claim_ids": sorted(set(affected_claim_ids)),
        "requires_reanalyze": requires_reanalyze,
        "requires_reindex": requires_reindex,
    }


async def submit_decisions(
    db: AsyncSession,
    *,
    revision_id: uuid.UUID,
    expected_lock_version: int,
    reviewer_id: uuid.UUID,
    items: list[dict[str, Any]],
    is_batch: bool = False,
    rule_group_hashes: dict[str, str] | None = None,
) -> tuple[Revision, Job | None]:
    if not items:
        raise AppError(status_code=400, code="EMPTY_DECISIONS", message="决定列表不能为空。")

    rev_res = await db.execute(
        select(Revision)
        .options(
            selectinload(Revision.claims).selectinload(Claim.evidence_links),
            selectinload(Revision.rule_groups),
        )
        .where(Revision.id == revision_id)
        .with_for_update()
    )
    rev = rev_res.scalar_one_or_none()
    if rev is None:
        raise AppError(status_code=404, code="REVISION_NOT_FOUND", message="修订不存在。")
    if rev.lock_version != expected_lock_version:
        raise AppError(
            status_code=412,
            code="REVISION_CHANGED",
            message="修订已被修改，请刷新后重新提交决定。",
        )
    if rev.state in ("published", "withdrawn"):
        raise AppError(status_code=409, code="REVISION_IMMUTABLE", message="已发布或撤回修订不可修改决定。")

    # Validate rule_group hashes if provided
    if rule_group_hashes:
        rg_map = {rg.group_id: rg.reviewed_hash for rg in rev.rule_groups}
        for gid, expected_hash in rule_group_hashes.items():
            if rg_map.get(gid) != expected_hash:
                raise AppError(
                    status_code=409,
                    code="RULE_GROUP_HASH_MISMATCH",
                    message=f"规则组 {gid} 清单已变更，请刷新核对。",
                )

    findings_res = await db.execute(select(Finding).where(Finding.revision_id == rev.id))
    findings_by_claim: dict[uuid.UUID, list[Finding]] = {}
    for f in findings_res.scalars().all():
        if f.claim_id:
            findings_by_claim.setdefault(f.claim_id, []).append(f)

    claims_by_id = {str(c.id): c for c in rev.claims}
    effective_batch = is_batch or len(items) > 1

    # Validate ALL items first so any invalid item rolls back entire batch
    validated: list[tuple[Claim, dict[str, Any]]] = []
    for item in items:
        cid = str(item["claim_id"])
        action = str(item["action"])
        content_hash = str(item["content_hash"])
        reason = item.get("reason")
        claim = claims_by_id.get(cid)
        if claim is None:
            raise AppError(status_code=404, code="CLAIM_NOT_FOUND", message=f"结论不存在：{cid}")
        if claim.content_hash != content_hash:
            raise AppError(
                status_code=409,
                code="CONTENT_HASH_MISMATCH",
                message=f"结论 {cid} 内容已变动，请刷新后重新核验。",
            )
        if action not in ("approve", "reject", "resolve", "remove"):
            raise AppError(status_code=400, code="INVALID_ACTION", message=f"不支持的操作：{action}")

        can_batch, block_reasons = evaluate_claim_can_batch(
            claim, findings_by_claim.get(claim.id, [])
        )
        if effective_batch and action == "approve" and not can_batch:
            raise AppError(
                status_code=409,
                code="BATCH_NOT_ALLOWED",
                message=f"结论 {cid} 存在风险或缺少直接依据，不允许批量批准。",
                fields=[{"claim_id": cid, "reasons": block_reasons}],
            )
        if action == "approve" and claim.risk == "p1_block":
            raise AppError(
                status_code=409,
                code="P1_BLOCKED",
                message=f"结论 {cid} 属于缺证或冲突阻断项，不能批准，请补证、修改或移除。",
                fields=[{"claim_id": cid, "reasons": block_reasons}],
            )
        if action == "resolve":
            if not reason or not str(reason).strip():
                raise AppError(
                    status_code=400,
                    code="RESOLVE_REASON_REQUIRED",
                    message=f"裁决分歧结论 {cid} 必须填写裁决依据。",
                )
            if not claim.evidence_links:
                raise AppError(
                    status_code=409,
                    code="EVIDENCE_REQUIRED",
                    message=f"结论 {cid} 缺少有效原文依据，无法裁决通过。",
                )
        validated.append((claim, item))

    action_to_state = {
        "approve": "approved",
        "reject": "rejected",
        "resolve": "resolved",
        "remove": "removed",
    }

    now = utc_now()
    for claim, item in validated:
        action = str(item["action"])
        claim.decision = action_to_state[action]
        if action == "resolve" and claim.risk == "p2_conflict":
            claim.block_reasons = [r for r in claim.block_reasons if r != "branch_disagreement"]
        db.add(
            ReviewDecision(
                revision_id=rev.id,
                claim_id=claim.id,
                action=action,
                content_hash=claim.content_hash,
                reviewer_id=reviewer_id,
                reason=item.get("reason"),
                checked_items=item.get("checked_items") or [],
                decided_at=now,
            )
        )

    rev.lock_version += 1

    # Check if all claims are now decided and ready to build index
    all_decided = all(c.decision != "pending" for c in rev.claims)
    has_approved = any(c.decision in ("approved", "resolved") for c in rev.claims)
    has_p1_approved = any(
        c.decision in ("approved", "resolved") and c.risk == "p1_block" for c in rev.claims
    )

    build_job: Job | None = None
    if all_decided and has_approved and not has_p1_approved:
        # Update rule_groups to keep only approved/resolved claims
        approved_ids = {str(c.id) for c in rev.claims if c.decision in ("approved", "resolved")}
        for rg in rev.rule_groups:
            filtered_cids = [cid for cid in rg.required_claim_ids if cid in approved_ids]
            if filtered_cids != rg.required_claim_ids:
                rg.required_claim_ids = filtered_cids
                rg.reviewed_hash = compute_rule_group_hash(
                    group_id=rg.group_id,
                    required_claim_ids=rg.required_claim_ids,
                    required_evidence_ids=rg.required_evidence_ids,
                    rule_key=rg.rule_key,
                    rule_version=rg.rule_version,
                )

        build_hash = canonical_hash(
            {
                "revision_id": str(rev.id),
                "lock_version": rev.lock_version,
                "approved_claims": sorted(
                    [(str(c.id), c.content_hash) for c in rev.claims if c.decision in ("approved", "resolved")]
                ),
            }
        )
        build_job = Job(
            type="build_index",
            revision_id=rev.id,
            input_hash=build_hash,
            state="queued",
            stage="build_units",
            available_at=now,
        )
        db.add(build_job)

    await db.commit()
    await db.refresh(rev)
    if build_job is not None:
        await db.refresh(build_job)
    return rev, build_job


async def get_admin_revision_detail(
    db: AsyncSession, *, revision_id: uuid.UUID
) -> dict[str, Any]:
    res = await db.execute(
        select(Revision)
        .options(
            selectinload(Revision.policy),
            selectinload(Revision.revision_sources).selectinload(RevisionSource.source),
            selectinload(Revision.claims)
            .selectinload(Claim.evidence_links)
            .selectinload(ClaimEvidence.evidence)
            .selectinload(Evidence.segment),
            selectinload(Revision.rule_groups),
        )
        .where(Revision.id == revision_id)
    )
    rev = res.scalar_one_or_none()
    if rev is None:
        raise AppError(status_code=404, code="REVISION_NOT_FOUND", message="修订不存在。")

    findings_res = await db.execute(
        select(Finding)
        .where(Finding.revision_id == rev.id)
        .order_by(Finding.created_at.asc())
    )
    findings_by_claim: dict[uuid.UUID, list[Finding]] = {}
    for f in findings_res.scalars().all():
        if f.claim_id:
            findings_by_claim.setdefault(f.claim_id, []).append(f)

    # Latest retrieval set & build job
    rset = (
        await db.execute(
            select(RetrievalSet)
            .where(RetrievalSet.revision_id == rev.id)
            .order_by(RetrievalSet.created_at.desc())
        )
    ).scalars().first()
    build_job = (
        await db.execute(
            select(Job)
            .where(Job.revision_id == rev.id, Job.type == "build_index")
            .order_by(Job.created_at.desc())
        )
    ).scalars().first()
    analyze_job = (
        await db.execute(
            select(Job)
            .where(Job.revision_id == rev.id, Job.type == "analyze_revision")
            .order_by(Job.created_at.desc())
        )
    ).scalars().first()

    # Sort claims by risk priority (P1 -> P2 -> P3 -> P4)
    sorted_claims = sorted(
        rev.claims, key=lambda c: (RISK_PRIORITY.get(c.risk, 9), c.group_id, str(c.id))
    )
    claims_out: list[dict[str, Any]] = []
    for c in sorted_claims:
        c_findings = findings_by_claim.get(c.id, [])
        can_batch, block_reasons = evaluate_claim_can_batch(c, c_findings)
        claims_out.append(
            {
                "claim_id": str(c.id),
                "slot": c.slot,
                "subject": c.subject,
                "scope": c.scope,
                "text": c.text,
                "kind": c.kind,
                "critical": c.critical,
                "risk": c.risk,
                "content_hash": c.content_hash,
                "decision": c.decision,
                "group_id": c.group_id,
                "inference_premise": c.inference_premise,
                "missing_info": c.missing_info,
                "counterexample": c.counterexample,
                "can_batch": can_batch,
                "block_reasons": block_reasons,
                "evidence": [
                    {
                        "evidence_id": str(link.evidence.id),
                        "segment_id": str(link.evidence.segment.id),
                        "source_id": str(link.evidence.segment.source_id),
                        "page": link.evidence.segment.page,
                        "section": link.evidence.segment.section,
                        "paragraph": link.evidence.segment.paragraph,
                        "start_cp": link.evidence.start_cp,
                        "end_cp": link.evidence.end_cp,
                        "quote": link.evidence.quote,
                        "relation": link.relation,
                    }
                    for link in c.evidence_links
                ],
                "model_findings": [
                    {
                        "finding_id": str(f.id),
                        "branch": f.branch,
                        "stage": f.stage,
                        "verdict": f.verdict,
                        "reason_summary": f.reason_summary,
                        "evidence_ids": f.evidence_ids,
                        "missing_slots": f.missing_slots,
                    }
                    for f in c_findings
                ],
            }
        )

    missing_vectors = (
        max(0, rset.expected_count - rset.ready_count) if rset is not None else 0
    )

    return {
        "revision_id": str(rev.id),
        "policy_id": str(rev.policy_id),
        "rev_no": rev.rev_no,
        "previous_id": str(rev.previous_id) if rev.previous_id else None,
        "title": rev.policy.title,
        "issuer": rev.policy.issuer,
        "doc_no": rev.policy.doc_no,
        "region_code": rev.policy.region_code,
        "matter_code": rev.policy.matter_code,
        "state": rev.state,
        "effect": derive_business_effect(rev),
        "summary": rev.summary,
        "issued_on": rev.issued_on.isoformat() if rev.issued_on else None,
        "valid_from": rev.valid_from.isoformat() if rev.valid_from else None,
        "valid_until_exclusive": (
            rev.valid_until_exclusive.isoformat() if rev.valid_until_exclusive else None
        ),
        "repealed_on": rev.repealed_on.isoformat() if rev.repealed_on else None,
        "validity_verified": rev.validity_verified,
        "date_notes": rev.date_notes,
        "lock_version": rev.lock_version,
        "published_at": rev.published_at.isoformat() if rev.published_at else None,
        "withdrawn_at": rev.withdrawn_at.isoformat() if rev.withdrawn_at else None,
        "withdrawn_reason": rev.withdrawn_reason,
        "coverage_gaps": rev.coverage_gaps or [],
        "sources": [
            {
                "source_id": str(rs.source.id),
                "title": rs.source.title,
                "publisher": rs.source.publisher,
                "origin_url": rs.source.origin_url,
                "verification": rs.source.verification,
                "purpose": rs.purpose,
            }
            for rs in rev.revision_sources
        ],
        "claims": claims_out,
        "rule_groups": [
            {
                "group_id": rg.group_id,
                "required_claim_ids": rg.required_claim_ids,
                "required_evidence_ids": rg.required_evidence_ids,
                "rule_key": rg.rule_key,
                "rule_version": rg.rule_version,
                "reviewed_hash": rg.reviewed_hash,
            }
            for rg in rev.rule_groups
        ],
        "index_status": rset.state if rset else "none",
        "missing_vectors": missing_vectors,
        "build_job_id": str(build_job.id) if build_job else None,
        "analyze_job_id": str(analyze_job.id) if analyze_job else None,
        "checklist_items": [
            "scope_verified",
            "requirements_verified",
            "exceptions_verified",
            "validity_dates_verified",
        ],
    }
