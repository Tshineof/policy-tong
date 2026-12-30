"""Isolated synthetic mock fixtures S1-S4 per TECH_SPEC Section 10.2.
Fictional rules solely for deterministic automated verification; NOT real Hainan policy.
"""
from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.service import create_or_update_admin
from app.core.clock import utc_now
from app.core.security import sha256_bytes
from app.db.models import (
    Claim,
    ClaimEvidence,
    ConsultationAttempt,
    Evidence,
    Finding,
    IdempotencyRecord,
    Job,
    ModelRun,
    Policy,
    PublicationEvent,
    RetrievalSet,
    RetrievalUnit,
    ReviewDecision,
    Revision,
    RevisionSource,
    RuleGroup,
    Segment,
    Source,
)
from app.ingest.service import execute_ingest_job, store_blob
from app.publication.service import publish_revision
from app.retrieval.service import build_retrieval_set_for_revision
from app.review.graph import build_review_graph
from app.review.service import (
    create_revision,
    enqueue_analyze_revision,
    patch_revision,
    submit_decisions,
)

# Exact fixed texts from TECH_SPEC Section 10.2
S1_PARAGRAPHS = [
    "甲区物业费事项仅受理家庭名下的甲区自住住房，家庭包括本人及配偶。",
    "无未结清专项贷款可以申请。有未结清专项贷款时，提取后家庭余额足够偿还三期也可申请。",
    "每户每年可办理一次，仅选择一套住房。",
    "甲区物业费事项通过演示入口 A 办理。",
]

S2_PARAGRAPHS = [
    "甲区租房提取事项按月租金申请。该文件仅说明租金，不说明物业费。",
]

S3_PARAGRAPHS = [
    S1_PARAGRAPHS[0],
    S1_PARAGRAPHS[1],
    S1_PARAGRAPHS[2],
    "自 2030-01-11 起甲区物业费改用演示入口 B。原有申请条件保持不变。",
]

S4_PARAGRAPHS = [
    "乙区物业费事项通过演示入口 C 办理。",
]

MOCK_DOCS: dict[str, dict[str, Any]] = {
    "S1": {
        "title": "【模拟测试】甲区物业费提取规定（演示版 V1）",
        "publisher": "模拟甲区住房公积金管理中心",
        "origin_url": "https://gjj.hainan.gov.cn/mock/s1-property-fee-v1.txt",
        "region_code": "TEST_A",
        "matter_code": "property_fee",
        "issued_on": date(2029, 12, 1),
        "valid_from": date(2030, 1, 1),
        "valid_until_exclusive": None,
        "paragraphs": S1_PARAGRAPHS,
    },
    "S2": {
        "title": "【模拟测试】甲区租房提取规定（演示版）",
        "publisher": "模拟甲区住房公积金管理中心",
        "origin_url": "https://gjj.hainan.gov.cn/mock/s2-rent-extract.txt",
        "region_code": "TEST_A",
        "matter_code": "rent_extract",
        "issued_on": date(2029, 12, 1),
        "valid_from": date(2030, 1, 1),
        "valid_until_exclusive": None,
        "paragraphs": S2_PARAGRAPHS,
    },
    "S3": {
        "title": "【模拟测试】甲区物业费提取规定（2030-01-11 入口 B 合并版）",
        "publisher": "模拟甲区住房公积金管理中心",
        "origin_url": "https://gjj.hainan.gov.cn/mock/s3-property-fee-v2.txt",
        "region_code": "TEST_A",
        "matter_code": "property_fee",
        "issued_on": date(2030, 1, 8),
        "valid_from": date(2030, 1, 11),
        "valid_until_exclusive": None,
        "paragraphs": S3_PARAGRAPHS,
    },
    "S4": {
        "title": "【模拟测试】乙区物业费提取规定（演示版）",
        "publisher": "模拟乙区住房公积金管理中心",
        "origin_url": "https://gjj.hainan.gov.cn/mock/s4-region-b-property-fee.txt",
        "region_code": "TEST_B",
        "matter_code": "property_fee",
        "issued_on": date(2029, 12, 1),
        "valid_from": date(2030, 1, 1),
        "valid_until_exclusive": None,
        "paragraphs": S4_PARAGRAPHS,
    },
}


async def wipe_policy_data(db: AsyncSession) -> None:
    """Clear all policy/review/retrieval tables in isolated test/demo DB (never use on prod)."""
    for model in (
        RetrievalUnit,
        RetrievalSet,
        PublicationEvent,
        ReviewDecision,
        Finding,
        ModelRun,
        ClaimEvidence,
        Evidence,
        RuleGroup,
        Claim,
        RevisionSource,
        Job,
        Revision,
        Policy,
        Segment,
        Source,
        ConsultationAttempt,
        IdempotencyRecord,
    ):
        await db.execute(delete(model))
    await db.commit()


async def seed_doc_through_pipeline(
    db: AsyncSession,
    session_factory: Any,
    *,
    doc_key: str,
    admin_id: uuid.UUID,
    publish: bool = True,
    policy_id: uuid.UUID | None = None,
    previous_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Create a mock document via the REAL ingest -> verify -> analyze -> approve -> index -> (optional) publish pipeline."""
    spec = MOCK_DOCS[doc_key]
    raw_bytes = "\n".join(spec["paragraphs"]).encode("utf-8")
    digest = sha256_bytes(raw_bytes)
    blob_key = store_blob(raw_bytes, digest)

    src = Source(
        origin_url=spec["origin_url"],
        publisher=spec["publisher"],
        title=spec["title"],
        fetched_at=utc_now(),
        sha256=digest,
        media_type="text/plain",
        blob_key=blob_key,
        region_code=spec["region_code"],
        matter_code=spec["matter_code"],
        verification="pending",
        parser_status="queued",
    )
    db.add(src)
    await db.flush()

    ingest_job = Job(
        type="ingest_source",
        source_id=src.id,
        input_hash=digest,
        state="queued",
        stage="parse",
        available_at=utc_now(),
        payload={"mode": "upload"},
    )
    db.add(ingest_job)
    await db.commit()

    await execute_ingest_job(db, ingest_job)

    # Admin verifies source
    await db.refresh(src)
    src.verification = "verified"
    src.verified_by = admin_id
    src.verified_at = utc_now()
    await db.commit()

    # Create revision
    rev = await create_revision(
        db,
        source_ids=[src.id],
        policy_id=policy_id,
        title=spec["title"],
        issuer=spec["publisher"],
        region_code=spec["region_code"],
        matter_code=spec["matter_code"],
        previous_id=previous_id,
        issued_on=spec["issued_on"],
        valid_from=spec["valid_from"],
        valid_until_exclusive=spec["valid_until_exclusive"],
    )

    if not publish:
        return {
            "doc_key": doc_key,
            "source_id": src.id,
            "policy_id": rev.policy_id,
            "revision_id": rev.id,
            "published": False,
        }

    # Enqueue & run real LangGraph review graph
    rev, analyze_job = await enqueue_analyze_revision(db, revision_id=rev.id)
    lease_token = uuid.uuid4()
    analyze_job.state = "running"
    analyze_job.lease_token = lease_token
    await db.commit()

    graph = build_review_graph(session_factory)
    await graph.ainvoke(
        {
            "job_id": str(analyze_job.id),
            "revision_id": str(rev.id),
            "input_hash": analyze_job.input_hash,
            "lease_token": str(lease_token),
        }
    )

    # Mark validity verified
    rev_id = rev.id
    db.expire_all()
    rev = await db.get(Revision, rev_id)  # type: ignore[assignment]
    assert rev is not None
    rev, _ = await patch_revision(
        db,
        revision_id=rev.id,
        expected_lock_version=rev.lock_version,
        updates={"validity_verified": True},
    )

    # Approve all extracted claims
    from sqlalchemy import select as sa_select

    claims = (
        await db.execute(sa_select(Claim).where(Claim.revision_id == rev.id))
    ).scalars().all()
    decision_items = [
        {
            "claim_id": c.id,
            "action": "approve",
            "content_hash": c.content_hash,
            "checked_items": [
                "scope_verified",
                "requirements_verified",
                "exceptions_verified",
                "validity_dates_verified",
            ],
        }
        for c in claims
    ]
    rev, _build_job = await submit_decisions(
        db,
        revision_id=rev.id,
        expected_lock_version=rev.lock_version,
        reviewer_id=admin_id,
        items=decision_items,
        is_batch=True,
    )

    # Build retrieval set
    await build_retrieval_set_for_revision(db, revision_id=rev.id)

    # Publish revision
    rev, pub_event = await publish_revision(
        db,
        revision_id=rev.id,
        expected_lock_version=rev.lock_version,
        operator_id=admin_id,
        confirm=True,
        replace_previous_id=previous_id,
    )
    return {
        "doc_key": doc_key,
        "source_id": src.id,
        "policy_id": rev.policy_id,
        "revision_id": rev.id,
        "published": True,
        "audit_id": pub_event.id,
    }


async def seed_mock_environment(
    db: AsyncSession,
    session_factory: Any,
    *,
    mode: str = "published_all",
    admin_login: str = "admin",
    admin_password: str = "Admin123456!",
) -> dict[str, Any]:
    """Seed isolated test/demo database.
    mode:
      - 'unpublished_s1': creates admin only (for Section 0 three-consultation demo starting from empty/unpublished)
      - 's2_only': publishes only S2 (for Q11)
      - 'published_all': publishes S1, S2, S3 (future replacement of S1), S4 (for Q01-Q20)
    """
    await wipe_policy_data(db)
    admin = await create_or_update_admin(db, login=admin_login, password=admin_password)
    admin_id = admin.id
    result: dict[str, Any] = {"admin_id": admin_id, "docs": {}}

    if mode == "unpublished_s1":
        return result

    if mode == "s2_only":
        result["docs"]["S2"] = await seed_doc_through_pipeline(
            db, session_factory, doc_key="S2", admin_id=admin_id, publish=True
        )
        return result

    # published_all: S1 -> S2 -> S3 (replaces S1 on 2030-01-11) -> S4
    s1 = await seed_doc_through_pipeline(
        db, session_factory, doc_key="S1", admin_id=admin_id, publish=True
    )
    s2 = await seed_doc_through_pipeline(
        db, session_factory, doc_key="S2", admin_id=admin_id, publish=True
    )
    s3 = await seed_doc_through_pipeline(
        db,
        session_factory,
        doc_key="S3",
        admin_id=admin_id,
        publish=True,
        policy_id=s1["policy_id"],
        previous_id=s1["revision_id"],
    )
    s4 = await seed_doc_through_pipeline(
        db, session_factory, doc_key="S4", admin_id=admin_id, publish=True
    )
    result["docs"] = {"S1": s1, "S2": s2, "S3": s3, "S4": s4}
    return result
