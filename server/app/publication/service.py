from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.clock import shanghai_today, utc_now
from app.core.errors import AppError
from app.core.security import canonical_hash
from app.db.models import (
    Claim,
    ClaimEvidence,
    Evidence,
    Finding,
    Policy,
    PublicationEvent,
    RetrievalSet,
    ReviewDecision,
    Revision,
    RevisionSource,
    RuleGroup,
    Segment,
    Source,
)
from app.ingest.service import slice_evidence_context

LIMITING_KEYWORDS = ("除外", "不得", "仅限", "仅受理", "仅选择", "或者", "期限", "余额", "每年", "一套")


def derive_business_effect(revision: Revision, as_of: date | None = None) -> str:
    """Derive business effect independently from review state.
    Returns one of: unverified | future | current | replaced | expired | repealed | withdrawn | draft
    """
    today = as_of or shanghai_today()
    if revision.state == "withdrawn":
        return "withdrawn"
    if revision.state != "published":
        return "draft"
    if not revision.validity_verified:
        return "unverified"
    if revision.repealed_on is not None and today >= revision.repealed_on:
        return "repealed"
    if revision.valid_from is not None and today < revision.valid_from:
        return "future"
    if revision.valid_until_exclusive is not None and today >= revision.valid_until_exclusive:
        if revision.superseded_by is not None:
            return "replaced"
        return "expired"
    if revision.superseded_by is not None and revision.valid_until_exclusive is None:
        return "replaced"
    return "current"


def is_revision_quotable_today(revision: Revision, as_of: date | None = None) -> bool:
    return revision.state == "published" and derive_business_effect(revision, as_of) == "current"


def compute_claim_content_hash(
    *,
    slot: str,
    subject: str,
    scope: str,
    text: str,
    kind: str,
    critical: bool,
    group_id: str,
    evidence_ids: list[str],
) -> str:
    return canonical_hash(
        {
            "slot": slot,
            "subject": subject,
            "scope": scope,
            "text": text,
            "kind": kind,
            "critical": critical,
            "group_id": group_id,
            "evidence_ids": sorted(evidence_ids),
        }
    )


def compute_rule_group_hash(
    *,
    group_id: str,
    required_claim_ids: list[str],
    required_evidence_ids: list[str],
    rule_key: str | None,
    rule_version: str | None,
) -> str:
    return canonical_hash(
        {
            "group_id": group_id,
            "required_claim_ids": sorted(required_claim_ids),
            "required_evidence_ids": sorted(required_evidence_ids),
            "rule_key": rule_key,
            "rule_version": rule_version,
        }
    )


def compute_manifest_hash(
    *,
    revision: Revision,
    claims: list[Claim],
    rule_groups: list[RuleGroup],
    index_recipe: dict[str, Any],
) -> str:
    active_claims = [c for c in claims if c.decision in ("approved", "resolved")]
    return canonical_hash(
        {
            "revision_id": str(revision.id),
            "policy_id": str(revision.policy_id),
            "claims": sorted(
                [
                    {
                        "id": str(c.id),
                        "content_hash": c.content_hash,
                        "group_id": c.group_id,
                    }
                    for c in active_claims
                ],
                key=lambda x: x["id"],
            ),
            "rule_groups": sorted(
                [
                    {
                        "group_id": rg.group_id,
                        "reviewed_hash": rg.reviewed_hash,
                        "required_claim_ids": sorted(rg.required_claim_ids),
                        "required_evidence_ids": sorted(rg.required_evidence_ids),
                    }
                    for rg in rule_groups
                ],
                key=lambda x: x["group_id"],
            ),
            "index_recipe": index_recipe,
        }
    )


def evaluate_claim_can_batch(claim: Claim, findings: list[Finding]) -> tuple[bool, list[str]]:
    reasons: list[str] = list(claim.block_reasons or [])
    if not claim.evidence_links and "missing_evidence" not in reasons:
        reasons.append("missing_evidence")
    if claim.kind == "gap" and "gap_claim" not in reasons:
        reasons.append("gap_claim")
    if claim.kind == "inferred" and "inferred_requires_individual_review" not in reasons:
        reasons.append("inferred_requires_individual_review")
    if claim.risk == "p1_block" and "p1_blocked" not in reasons:
        reasons.append("p1_blocked")
    if claim.risk == "p2_conflict" and "branch_disagreement" not in reasons:
        reasons.append("branch_disagreement")
    if (
        any(f.verdict in ("contradicted", "insufficient", "incomplete") for f in findings)
        and "finding_not_supported" not in reasons
    ):
        reasons.append("finding_not_supported")

    can_batch = (
        claim.kind == "direct"
        and claim.risk == "p4_direct"
        and len(claim.evidence_links) > 0
        and len(reasons) == 0
    )
    return can_batch, reasons


def _ranges_overlap(
    a_start: date | None,
    a_end: date | None,
    b_start: date | None,
    b_end: date | None,
) -> bool:
    """Half-open interval [start, end) overlap check where None means unbounded."""
    if a_end is not None and b_start is not None and a_end <= b_start:
        return False
    return not (b_end is not None and a_start is not None and b_end <= a_start)


async def publish_revision(
    db: AsyncSession,
    *,
    revision_id: uuid.UUID,
    expected_lock_version: int,
    operator_id: uuid.UUID,
    confirm: bool = True,
    replace_previous_id: uuid.UUID | None = None,
    reason: str | None = None,
) -> tuple[Revision, PublicationEvent]:
    if not confirm:
        raise AppError(
            status_code=400,
            code="CONFIRM_REQUIRED",
            message="发布操作需要明确确认。",
        )

    # First lock target revision to locate policy_id, then lock Policy row to serialize per-policy publishes
    rev_res = await db.execute(
        select(Revision).where(Revision.id == revision_id).with_for_update()
    )
    revision = rev_res.scalar_one_or_none()
    if revision is None:
        raise AppError(status_code=404, code="REVISION_NOT_FOUND", message="修订不存在。")

    await db.execute(select(Policy).where(Policy.id == revision.policy_id).with_for_update())

    if revision.lock_version != expected_lock_version:
        raise AppError(
            status_code=412,
            code="REVISION_CHANGED",
            message="修订已被其他操作更新，请刷新后核对再提交。",
            retryable=False,
        )

    if revision.state == "published":
        raise AppError(status_code=409, code="ALREADY_PUBLISHED", message="该修订已发布。")
    if revision.state == "withdrawn":
        raise AppError(status_code=409, code="REVISION_WITHDRAWN", message="已撤回修订不可直接发布，请新建修订。")

    # Load related sources, claims, findings, rule_groups, decisions
    rs_res = await db.execute(
        select(RevisionSource)
        .options(selectinload(RevisionSource.source))
        .where(RevisionSource.revision_id == revision.id)
    )
    rev_sources = rs_res.scalars().all()
    if not rev_sources or any(rs.source.verification != "verified" for rs in rev_sources):
        raise AppError(
            status_code=409,
            code="REVIEW_INCOMPLETE",
            message="存在未核验的原始材料，禁止发布。",
            fields=[{"claim_id": None, "reason": "unverified_source"}],
        )

    claims_res = await db.execute(
        select(Claim)
        .options(selectinload(Claim.evidence_links))
        .where(Claim.revision_id == revision.id)
    )
    claims = list(claims_res.scalars().all())
    if not claims:
        raise AppError(
            status_code=409,
            code="REVIEW_INCOMPLETE",
            message="修订尚无可发布结论。",
            fields=[{"claim_id": None, "reason": "no_claims"}],
        )

    decisions_res = await db.execute(
        select(ReviewDecision)
        .where(ReviewDecision.revision_id == revision.id)
        .order_by(ReviewDecision.decided_at.desc())
    )
    decisions_by_claim: dict[uuid.UUID, list[ReviewDecision]] = {}
    for dec in decisions_res.scalars().all():
        decisions_by_claim.setdefault(dec.claim_id, []).append(dec)

    blockers: list[dict[str, Any]] = []
    if not revision.validity_verified:
        blockers.append({"claim_id": None, "reason": "validity_not_verified"})

    if revision.coverage_gaps:
        unresolved_gaps = [g for g in revision.coverage_gaps if not g.get("resolved")]
        if unresolved_gaps:
            blockers.append({"claim_id": None, "reason": "unresolved_coverage_gaps"})

    approved_claims: list[Claim] = []
    for claim in claims:
        if claim.decision == "removed":
            continue
        if claim.decision not in ("approved", "resolved"):
            blockers.append({"claim_id": str(claim.id), "reason": f"claim_not_approved:{claim.decision}"})
            continue
        if claim.risk == "p1_block":
            blockers.append({"claim_id": str(claim.id), "reason": "p1_block_cannot_publish"})
            continue
        if not claim.evidence_links:
            blockers.append({"claim_id": str(claim.id), "reason": "missing_evidence"})
            continue
        claim_decs = decisions_by_claim.get(claim.id, [])
        has_matching_approval = any(
            d.content_hash == claim.content_hash and d.action in ("approve", "resolve")
            for d in claim_decs
        )
        if not has_matching_approval:
            blockers.append({"claim_id": str(claim.id), "reason": "decision_hash_mismatch"})
            continue
        approved_claims.append(claim)

    if not approved_claims:
        blockers.append({"claim_id": None, "reason": "no_approved_claims"})

    if blockers:
        raise AppError(
            status_code=409,
            code="REVIEW_INCOMPLETE",
            message="存在未通过或阻断的审核项，无法发布。",
            fields=blockers,
        )

    # Verify rule_groups and ready retrieval set matching current manifest hash
    rg_res = await db.execute(select(RuleGroup).where(RuleGroup.revision_id == revision.id))
    rule_groups = list(rg_res.scalars().all())
    if not rule_groups:
        raise AppError(
            status_code=409,
            code="REVIEW_INCOMPLETE",
            message="缺少已审核的规则组清单。",
            fields=[{"claim_id": None, "reason": "missing_rule_groups"}],
        )

    rset_res = await db.execute(
        select(RetrievalSet)
        .where(RetrievalSet.revision_id == revision.id, RetrievalSet.state == "ready")
        .order_by(RetrievalSet.created_at.desc())
        .with_for_update()
    )
    ready_set = rset_res.scalars().first()
    if ready_set is None:
        raise AppError(
            status_code=409,
            code="INDEX_NOT_READY",
            message="索引集合尚未构建就绪，请等待或重建索引后再发布。",
            fields=[{"claim_id": None, "reason": "index_not_ready"}],
        )

    expected_manifest = compute_manifest_hash(
        revision=revision,
        claims=claims,
        rule_groups=rule_groups,
        index_recipe=ready_set.index_recipe,
    )
    if (
        ready_set.manifest_hash != expected_manifest
        or ready_set.expected_count <= 0
        or ready_set.ready_count != ready_set.expected_count
    ):
        raise AppError(
            status_code=409,
            code="INDEX_STALE",
            message="索引清单与当前已审核内容不一致，请重新构建索引。",
            fields=[{"claim_id": None, "reason": "index_manifest_mismatch"}],
        )

    # Handle replacement & check date overlap with other published revisions of the same policy
    prev_target_id = replace_previous_id or revision.previous_id
    other_pub_res = await db.execute(
        select(Revision)
        .where(
            Revision.policy_id == revision.policy_id,
            Revision.id != revision.id,
            Revision.state == "published",
        )
        .with_for_update()
    )
    other_published = list(other_pub_res.scalars().all())

    today = shanghai_today()
    for other in other_published:
        if prev_target_id is not None and other.id == prev_target_id:
            # Replacing previous revision: if new rev has valid_from in the future,
            # cap previous revision's valid_until_exclusive = revision.valid_from so previous stays active until then!
            if revision.valid_from is not None:
                if other.valid_from is not None and revision.valid_from <= other.valid_from:
                    raise AppError(
                        status_code=409,
                        code="DATE_OVERLAP",
                        message="新修订生效日早于或等于被替换版本生效日。",
                    )
                other.valid_until_exclusive = revision.valid_from
                other.superseded_by = revision.id
                other.lock_version += 1
            else:
                other.superseded_by = revision.id
                other.valid_until_exclusive = today
                other.lock_version += 1
            # Retire previous revision's active retrieval set ONLY if it is no longer current today
            if derive_business_effect(other, today) != "current":
                prev_sets = (
                    await db.execute(
                        select(RetrievalSet).where(
                            RetrievalSet.revision_id == other.id,
                            RetrievalSet.state == "active",
                        )
                    )
                ).scalars().all()
                for pset in prev_sets:
                    pset.state = "retired"
        else:
            if _ranges_overlap(
                other.valid_from,
                other.valid_until_exclusive,
                revision.valid_from,
                revision.valid_until_exclusive,
            ):
                raise AppError(
                    status_code=409,
                    code="DATE_OVERLAP",
                    message="同一政策在同一日期区间存在重叠的已发布修订，请明确替换关系或生效区间。",
                )

    # Retire any older active retrieval sets on this revision (defensive)
    old_active_res = await db.execute(
        select(RetrievalSet).where(
            RetrievalSet.revision_id == revision.id,
            RetrievalSet.state == "active",
        )
    )
    for old_set in old_active_res.scalars().all():
        old_set.state = "retired"

    now = utc_now()
    ready_set.state = "active"
    ready_set.activated_at = now

    revision.state = "published"
    revision.published_at = now
    revision.verified_by = operator_id
    revision.lock_version += 1

    action_name = "replace" if prev_target_id is not None else "publish"
    event = PublicationEvent(
        revision_id=revision.id,
        action=action_name,
        operator_id=operator_id,
        lock_version=revision.lock_version,
        reason=reason,
        occurred_at=now,
    )
    db.add(event)
    await db.commit()
    await db.refresh(revision)
    await db.refresh(event)
    return revision, event


async def withdraw_revision(
    db: AsyncSession,
    *,
    revision_id: uuid.UUID,
    expected_lock_version: int,
    operator_id: uuid.UUID,
    reason: str,
) -> tuple[Revision, PublicationEvent]:
    if not reason or not reason.strip():
        raise AppError(
            status_code=400,
            code="WITHDRAW_REASON_REQUIRED",
            message="撤回操作必须填写撤回原因。",
        )

    rev_res = await db.execute(
        select(Revision).where(Revision.id == revision_id).with_for_update()
    )
    revision = rev_res.scalar_one_or_none()
    if revision is None:
        raise AppError(status_code=404, code="REVISION_NOT_FOUND", message="修订不存在。")

    if revision.lock_version != expected_lock_version:
        raise AppError(
            status_code=412,
            code="REVISION_CHANGED",
            message="修订已被其他操作更新，请刷新后重试。",
        )

    if revision.state != "published":
        raise AppError(
            status_code=409,
            code="NOT_PUBLISHED",
            message="仅已发布的修订可以撤回。",
        )

    # Retire active retrieval sets in the exact same transaction
    active_sets = (
        await db.execute(
            select(RetrievalSet)
            .where(RetrievalSet.revision_id == revision.id, RetrievalSet.state == "active")
            .with_for_update()
        )
    ).scalars().all()
    for rset in active_sets:
        rset.state = "retired"

    now = utc_now()
    revision.state = "withdrawn"
    revision.withdrawn_at = now
    revision.withdrawn_reason = reason.strip()
    revision.lock_version += 1

    event = PublicationEvent(
        revision_id=revision.id,
        action="withdraw",
        operator_id=operator_id,
        lock_version=revision.lock_version,
        reason=reason.strip(),
        occurred_at=now,
    )
    db.add(event)
    await db.commit()
    await db.refresh(revision)
    await db.refresh(event)
    return revision, event


async def list_public_policies(
    db: AsyncSession,
    *,
    q: str | None = None,
    region: str | None = None,
    matter: str | None = None,
    effect: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    stmt = (
        select(Revision, Policy)
        .join(Policy, Revision.policy_id == Policy.id)
        .where(Revision.state == "published")
        .order_by(Revision.published_at.desc(), Revision.rev_no.desc())
    )
    if region:
        stmt = stmt.where(Policy.region_code == region)
    if matter:
        stmt = stmt.where(Policy.matter_code == matter)
    if q:
        pattern = f"%{q.strip()}%"
        stmt = stmt.where(
            or_(
                Policy.title.ilike(pattern),
                Policy.doc_no.ilike(pattern),
                Revision.summary.ilike(pattern),
            )
        )

    rows = (await db.execute(stmt)).all()
    today = shanghai_today()
    items: list[dict[str, Any]] = []
    for rev, pol in rows:
        derived = derive_business_effect(rev, today)
        if effect and derived != effect:
            continue
        items.append(
            {
                "policy_id": str(pol.id),
                "revision_id": str(rev.id),
                "rev_no": rev.rev_no,
                "title": pol.title,
                "issuer": pol.issuer,
                "doc_no": pol.doc_no,
                "region_code": pol.region_code,
                "matter_code": pol.matter_code,
                "summary": rev.summary,
                "issued_on": rev.issued_on.isoformat() if rev.issued_on else None,
                "valid_from": rev.valid_from.isoformat() if rev.valid_from else None,
                "valid_until_exclusive": (
                    rev.valid_until_exclusive.isoformat() if rev.valid_until_exclusive else None
                ),
                "repealed_on": rev.repealed_on.isoformat() if rev.repealed_on else None,
                "state": rev.state,
                "effect": derived,
                "published_at": rev.published_at.isoformat() if rev.published_at else None,
            }
        )
        if len(items) >= limit:
            break
    return items


async def get_public_revision_detail(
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
        )
        .where(Revision.id == revision_id)
    )
    rev = res.scalar_one_or_none()
    if rev is None or rev.state not in ("published", "withdrawn"):
        raise AppError(status_code=404, code="PUBLICATION_NOT_FOUND", message="政策版本不存在或未公开。")

    if rev.state == "withdrawn":
        raise AppError(
            status_code=410,
            code="PUBLICATION_WITHDRAWN",
            message=f"该政策版本已撤回：{rev.withdrawn_reason or '本站已停止使用'}",
            fields={"revision_id": str(rev.id), "withdrawn_at": rev.withdrawn_at.isoformat() if rev.withdrawn_at else None},
        )

    pol = rev.policy
    effect = derive_business_effect(rev)
    claims_out: list[dict[str, Any]] = []
    for c in rev.claims:
        if c.decision not in ("approved", "resolved"):
            continue
        ev_list = []
        for link in c.evidence_links:
            ev = link.evidence
            seg = ev.segment
            ev_list.append(
                {
                    "evidence_id": str(ev.id),
                    "segment_id": str(seg.id),
                    "page": seg.page,
                    "section": seg.section,
                    "paragraph": seg.paragraph,
                    "quote": ev.quote,
                    "relation": link.relation,
                }
            )
        claims_out.append(
            {
                "claim_id": str(c.id),
                "slot": c.slot,
                "subject": c.subject,
                "scope": c.scope,
                "text": c.text,
                "kind": c.kind,
                "group_id": c.group_id,
                "inference_premise": c.inference_premise,
                "evidence": ev_list,
            }
        )

    sources_out = [
        {
            "source_id": str(rs.source.id),
            "title": rs.source.title,
            "publisher": rs.source.publisher,
            "origin_url": rs.source.origin_url,
            "purpose": rs.purpose,
            "fetched_at": rs.source.fetched_at.isoformat(),
        }
        for rs in rev.revision_sources
    ]

    return {
        "policy_id": str(pol.id),
        "revision_id": str(rev.id),
        "rev_no": rev.rev_no,
        "title": pol.title,
        "issuer": pol.issuer,
        "doc_no": pol.doc_no,
        "region_code": pol.region_code,
        "matter_code": pol.matter_code,
        "summary": rev.summary,
        "issued_on": rev.issued_on.isoformat() if rev.issued_on else None,
        "valid_from": rev.valid_from.isoformat() if rev.valid_from else None,
        "valid_until_exclusive": (
            rev.valid_until_exclusive.isoformat() if rev.valid_until_exclusive else None
        ),
        "repealed_on": rev.repealed_on.isoformat() if rev.repealed_on else None,
        "superseded_by": str(rev.superseded_by) if rev.superseded_by else None,
        "state": rev.state,
        "effect": effect,
        "published_at": rev.published_at.isoformat() if rev.published_at else None,
        "claims": claims_out,
        "sources": sources_out,
    }


async def get_public_policy_latest(db: AsyncSession, *, policy_id: uuid.UUID) -> dict[str, Any]:
    res = await db.execute(
        select(Revision)
        .where(Revision.policy_id == policy_id, Revision.state == "published")
        .order_by(Revision.rev_no.desc())
    )
    revs = list(res.scalars().all())
    if not revs:
        raise AppError(status_code=404, code="POLICY_NOT_FOUND", message="未找到公开政策。")

    today = shanghai_today()
    chosen = next((r for r in revs if derive_business_effect(r, today) == "current"), revs[0])
    detail = await get_public_revision_detail(db, revision_id=chosen.id)
    detail["revisions"] = [
        {
            "revision_id": str(r.id),
            "rev_no": r.rev_no,
            "effect": derive_business_effect(r, today),
            "valid_from": r.valid_from.isoformat() if r.valid_from else None,
            "valid_until_exclusive": (
                r.valid_until_exclusive.isoformat() if r.valid_until_exclusive else None
            ),
        }
        for r in revs
    ]
    return detail


async def get_public_evidence_detail(
    db: AsyncSession, *, revision_id: uuid.UUID, evidence_id: uuid.UUID
) -> dict[str, Any]:
    rev = await db.get(Revision, revision_id)
    if rev is None or rev.state not in ("published", "withdrawn"):
        raise AppError(status_code=404, code="EVIDENCE_NOT_FOUND", message="出处不存在或不可见。")

    if rev.state == "withdrawn":
        raise AppError(
            status_code=410,
            code="PUBLICATION_WITHDRAWN",
            message=f"该引用所属政策版本已撤回：{rev.withdrawn_reason or '本站已停止使用'}",
            fields={
                "revision_id": str(rev.id),
                "evidence_id": str(evidence_id),
                "effect": "withdrawn",
                "withdrawn_reason": rev.withdrawn_reason,
            },
        )

    # Verify evidence belongs to an approved/resolved claim of this exact revision
    q = (
        select(Evidence, Segment, Source)
        .join(ClaimEvidence, ClaimEvidence.evidence_id == Evidence.id)
        .join(Claim, Claim.id == ClaimEvidence.claim_id)
        .join(Segment, Segment.id == Evidence.segment_id)
        .join(Source, Source.id == Segment.source_id)
        .where(
            and_(
                Claim.revision_id == revision_id,
                Claim.decision.in_(("approved", "resolved")),
                Evidence.id == evidence_id,
            )
        )
    )
    row = (await db.execute(q)).first()
    if row is None:
        raise AppError(
            status_code=404,
            code="EVIDENCE_NOT_FOUND",
            message="该版本下不存在此核验出处。",
        )

    ev, seg, src = row
    before, match, after = slice_evidence_context(seg.text, ev.start_cp, ev.end_cp)
    if match != ev.quote:
        raise AppError(
            status_code=409,
            code="EVIDENCE_OFFSET_MISMATCH",
            message="原文坐标不可用，请联系管理员复核原文快照。",
        )

    return {
        "revision_id": str(rev.id),
        "evidence_id": str(ev.id),
        "source_title": src.title or "公开政策原文",
        "publisher": src.publisher,
        "origin_url": src.origin_url,
        "page": seg.page,
        "section": seg.section,
        "paragraph": seg.paragraph,
        "before": before,
        "match": match,
        "after": after,
        "effect": derive_business_effect(rev),
        "valid_from": rev.valid_from.isoformat() if rev.valid_from else None,
        "valid_until_exclusive": (
            rev.valid_until_exclusive.isoformat() if rev.valid_until_exclusive else None
        ),
    }
