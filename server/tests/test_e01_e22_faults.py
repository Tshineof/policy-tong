"""Fault, security, retrieval, multi-turn & LangGraph recovery tests:
E01-E05, E09-E11, E15-E16 (server), E18-E22, plus T11 repealed-without-replacement.
"""
from __future__ import annotations

import asyncio
import io
import uuid
from datetime import date
from typing import Any

import pytest
from httpx import AsyncClient
from reportlab.pdfgen import canvas
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.errors import AppError
from app.db.models import (
    Evidence,
    Job,
    PublicationEvent,
    RetrievalSet,
    RetrievalUnit,
    Revision,
)
from app.ingest.service import (
    locate_quote_in_segment,
    parse_pdf_bytes,
    validate_origin_url,
)
from app.jobs.worker import run_pending_jobs_once
from app.providers.base import (
    CrossReviewOutput,
    ExtractedClaimDraft,
    ExtractionOutput,
    ProviderCallMeta,
    ProviderTransientError,
    QuoteRef,
    RerankResultItem,
)
from app.providers.registry import ProviderBundle, get_provider_bundle, set_provider_bundle_override
from app.providers.stub import (
    StubConsultModelProvider,
    StubEmbeddingProvider,
    StubReviewModelProvider,
)
from app.retrieval.service import (
    RankedUnit,
    fuse_rrf,
    hybrid_retrieve,
)
from app.review.service import create_revision, enqueue_analyze_revision
from tests.conftest import login_admin_client, post_consult


def _make_text_pdf_bytes(lines: list[str]) -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    y = 750
    for ln in lines:
        c.drawString(50, y, ln)
        y -= 20
    c.save()
    return buf.getvalue()


def _make_blank_scan_pdf_bytes() -> bytes:
    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.rect(50, 50, 200, 200)  # image/vector only, zero text layer
    c.save()
    return buf.getvalue()


@pytest.mark.asyncio
async def test_e01_ingest_valid_duplicate_invalid_and_scanned_pdf(
    client: AsyncClient,
    db: AsyncSession,
    db_session_factory: async_sessionmaker[AsyncSession],
    seeded_all: dict[str, Any],
) -> None:
    csrf = await login_admin_client(client)
    hdrs = {"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1:5173"}

    # 1. Valid text PDF upload -> parsed
    pdf_bytes = _make_text_pdf_bytes(["Policy Tong Text PDF Rule Line 1", "Rule Line 2"])
    r1 = await client.post(
        "/api/v1/admin/sources",
        headers=hdrs,
        data={
            "origin_url": "https://gjj.hainan.gov.cn/doc/valid.pdf",
            "region_code": "TEST_A",
            "matter_code": "property_fee",
            "title": "文本型 PDF 测试",
        },
        files={"file": ("valid.pdf", pdf_bytes, "application/pdf")},
    )
    assert r1.status_code == 202
    j1 = r1.json()
    assert j1["duplicate"] is False
    await run_pending_jobs_once(db_session_factory)
    s1 = await client.get(f"/api/v1/admin/sources/{j1['source_id']}")
    assert s1.status_code == 200
    assert s1.json()["parser_status"] == "parsed"
    assert len(s1.json()["segments"]) >= 1

    # 2. Duplicate upload -> HTTP 200 returning existing source_id
    r_dup = await client.post(
        "/api/v1/admin/sources",
        headers=hdrs,
        data={
            "origin_url": "https://gjj.hainan.gov.cn/doc/valid-copy.pdf",
            "region_code": "TEST_A",
            "matter_code": "property_fee",
        },
        files={"file": ("valid_copy.pdf", pdf_bytes, "application/pdf")},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["duplicate"] is True
    assert r_dup.json()["source_id"] == j1["source_id"]

    # 3. Scanned/image-only PDF -> needs_source, cannot be verified
    scan_bytes = _make_blank_scan_pdf_bytes()
    assert parse_pdf_bytes(scan_bytes).ok is False
    r_scan = await client.post(
        "/api/v1/admin/sources",
        headers=hdrs,
        data={
            "origin_url": "https://gjj.hainan.gov.cn/doc/scan.pdf",
            "region_code": "TEST_A",
            "matter_code": "property_fee",
        },
        files={"file": ("scan.pdf", scan_bytes, "application/pdf")},
    )
    assert r_scan.status_code == 202
    await run_pending_jobs_once(db_session_factory)
    scan_id = r_scan.json()["source_id"]
    s_scan = await client.get(f"/api/v1/admin/sources/{scan_id}")
    assert s_scan.json()["verification"] == "needs_source"

    r_ver = await client.post(
        f"/api/v1/admin/sources/{scan_id}/verify",
        headers=hdrs,
        json={"verified": True},
    )
    assert r_ver.status_code == 409

    # 4. Illegal binary file -> 415
    r_bin = await client.post(
        "/api/v1/admin/sources",
        headers=hdrs,
        data={
            "origin_url": "https://gjj.hainan.gov.cn/doc/bad.exe",
            "region_code": "TEST_A",
            "matter_code": "property_fee",
        },
        files={"file": ("bad.exe", b"\x00\x01\x02\x03MZ\x90\x00", "application/octet-stream")},
    )
    assert r_bin.status_code == 415


@pytest.mark.asyncio
async def test_e02_both_models_narrow_family_to_self_blocked_from_batch(
    client: AsyncClient,
    db: AsyncSession,
    db_session_factory: async_sessionmaker[AsyncSession],
    seeded_all: dict[str, Any],
) -> None:
    seeded_all["admin_id"]
    s1_src_id = seeded_all["docs"]["S1"]["source_id"]

    class NarrowingStub(StubReviewModelProvider):
        async def extract_claims(self, *, region_code: str, matter_code: str, title: str, segments: list[dict[str, Any]]) -> tuple[ExtractionOutput, ProviderCallMeta]:
            seg0 = segments[0]
            out = ExtractionOutput(
                summary="仅限本人住房",
                claims=[
                    ExtractedClaimDraft(
                        slot="requirement",
                        subject="applicant",
                        scope=f"{region_code}:{matter_code}",
                        statement="甲区物业费事项仅限本人名下的自住住房。",
                        direct_or_inferred="direct",
                        quotes=[QuoteRef(segment_id=str(seg0["id"]), quote=str(seg0["text"]))],
                        group_id="ownership",
                        critical=True,
                    )
                ],
            )
            return out, ProviderCallMeta(self.model_id, "v1", "p1", 5, {})

    base_bundle = get_provider_bundle()
    set_provider_bundle_override(
        ProviderBundle(
            review_a=NarrowingStub(model_id="deepseek-chat", branch="a"),
            review_b=NarrowingStub(model_id="qwen-plus", branch="b"),
            embedding=base_bundle.embedding,
            rerank=base_bundle.rerank,
            consult=base_bundle.consult,
        )
    )

    rev = await create_revision(
        db, source_ids=[s1_src_id], title="E02 缩窄范围测试", region_code="TEST_A", matter_code="property_fee"
    )
    rev, job = await enqueue_analyze_revision(db, revision_id=rev.id)
    await run_pending_jobs_once(db_session_factory)

    csrf = await login_admin_client(client)
    detail_resp = await client.get(f"/api/v1/admin/revisions/{rev.id}")
    detail = detail_resp.json()
    etag = detail_resp.headers["etag"]

    # Machine detected scope narrowing (p1_block) + unlinked limiting segments in coverage_gaps!
    assert len(detail["coverage_gaps"]) >= 1
    claim = detail["claims"][0]
    assert claim["can_batch"] is False
    assert "scope_narrowed_from_quote" in claim["block_reasons"]

    # Attempting batch approve MUST be rejected with 409
    batch_resp = await client.post(
        f"/api/v1/admin/revisions/{rev.id}/decisions",
        headers={"X-CSRF-Token": csrf, "If-Match": etag, "Origin": "http://127.0.0.1:5173"},
        json={
            "items": [
                {"claim_id": claim["claim_id"], "action": "approve", "content_hash": claim["content_hash"]}
            ],
            "is_batch": True,
        },
    )
    assert batch_resp.status_code == 409


@pytest.mark.asyncio
async def test_e03_e22_langgraph_disagreement_partial_failure_and_branch_reuse(
    client: AsyncClient,
    db: AsyncSession,
    db_session_factory: async_sessionmaker[AsyncSession],
    seeded_all: dict[str, Any],
) -> None:
    s1_src_id = seeded_all["docs"]["S1"]["source_id"]

    class BranchAStub(StubReviewModelProvider):
        pass

    class FailingCrossBranchB(StubReviewModelProvider):
        def __init__(self) -> None:
            super().__init__(model_id="qwen-plus", branch="b")
            self.should_fail_cross = True
            self.extract_calls = 0
            self.cross_calls = 0

        async def extract_claims(self, *, region_code: str, matter_code: str, title: str, segments: list[dict[str, Any]]) -> tuple[ExtractionOutput, ProviderCallMeta]:
            self.extract_calls += 1
            out, meta = await super().extract_claims(
                region_code=region_code, matter_code=matter_code, title=title, segments=segments
            )
            # Introduce a genuine wording difference on claim 0 to trigger cross_review
            out.claims[0].statement = "甲区物业费仅受理家庭（含配偶）名下自住住房。"
            return out, meta

        async def cross_review(self, *, region_code: str, matter_code: str, segments: list[dict[str, Any]], checklist: list[dict[str, Any]]) -> tuple[CrossReviewOutput, ProviderCallMeta]:
            self.cross_calls += 1
            if self.should_fail_cross:
                raise ProviderTransientError("UPSTREAM_TIMEOUT", "Simulated B cross-review timeout")
            return await super().cross_review(
                region_code=region_code, matter_code=matter_code, segments=segments, checklist=checklist
            )

    pa = BranchAStub(model_id="deepseek-chat", branch="a")
    pb = FailingCrossBranchB()
    base_bundle = get_provider_bundle()
    set_provider_bundle_override(
        ProviderBundle(
            review_a=pa,
            review_b=pb,
            embedding=base_bundle.embedding,
            rerank=base_bundle.rerank,
            consult=base_bundle.consult,
        )
    )

    rev = await create_revision(
        db, source_ids=[s1_src_id], title="E22 恢复测试", region_code="TEST_A", matter_code="property_fee"
    )
    rev, job = await enqueue_analyze_revision(db, revision_id=rev.id)
    job_id = job.id
    rev_id = rev.id
    await run_pending_jobs_once(db_session_factory)

    # First run: extract A & B succeeded, cross_review A succeeded, cross_review B failed -> job partial!
    db.expire_all()
    job_after = await db.get(Job, job_id)
    rev_after = await db.get(Revision, rev_id)
    assert job_after is not None and job_after.state == "partial"
    assert "cross_review:b" in (job_after.failed_branches or [])
    assert rev_after is not None and rev_after.state == "analysis_failed"
    calls_a_before_retry = pa.call_count
    assert pb.extract_calls == 1 and pb.cross_calls == 1

    # Now fix B and retry via admin endpoint -> A extract & cross_review MUST be reused (call_count unchanged!)
    pb.should_fail_cross = False
    csrf = await login_admin_client(client)
    retry_resp = await client.post(
        f"/api/v1/admin/jobs/{job_id}/retry",
        headers={"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1:5173"},
    )
    assert retry_resp.status_code == 200

    await run_pending_jobs_once(db_session_factory)
    db.expire_all()
    job_final = await db.get(Job, job_id)
    rev_final = await db.get(Revision, rev_id)
    assert job_final is not None and job_final.state == "succeeded"
    assert rev_final is not None and rev_final.state == "in_review"
    # Branch A was NOT re-invoked on retry! Branch B extract was NOT re-invoked!
    assert pa.call_count == calls_a_before_retry
    assert pb.extract_calls == 1
    assert pb.cross_calls == 2


@pytest.mark.asyncio
async def test_e04_edit_invalidates_approval_concurrent_publish_412_and_idempotency(
    client: AsyncClient,
    db: AsyncSession,
    db_session_factory: async_sessionmaker[AsyncSession],
    seeded_all: dict[str, Any],
) -> None:
    s1_src_id = seeded_all["docs"]["S1"]["source_id"]
    csrf = await login_admin_client(client)
    hdrs = {"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1:5173"}

    # Create fresh draft revision on new policy
    cr = await client.post(
        "/api/v1/admin/revisions",
        headers={**hdrs, "Idempotency-Key": "idem-rev-create-1"},
        json={
            "source_ids": [str(s1_src_id)],
            "title": "E04 并发与幂等测试",
            "region_code": "TEST_A",
            "matter_code": "property_fee",
            "valid_from": "2030-01-01",
        },
    )
    assert cr.status_code == 201
    rev_id = cr.json()["revision_id"]

    # Same Idempotency-Key + same body -> returns exact same resource
    cr_replay = await client.post(
        "/api/v1/admin/revisions",
        headers={**hdrs, "Idempotency-Key": "idem-rev-create-1"},
        json={
            "source_ids": [str(s1_src_id)],
            "title": "E04 并发与幂等测试",
            "region_code": "TEST_A",
            "matter_code": "property_fee",
            "valid_from": "2030-01-01",
        },
    )
    assert cr_replay.json()["revision_id"] == rev_id

    # Same Idempotency-Key + DIFFERENT body -> 409 IDEMPOTENCY_CONFLICT
    cr_conflict = await client.post(
        "/api/v1/admin/revisions",
        headers={**hdrs, "Idempotency-Key": "idem-rev-create-1"},
        json={
            "source_ids": [str(s1_src_id)],
            "title": "篡改后的标题",
            "region_code": "TEST_A",
            "matter_code": "property_fee",
        },
    )
    assert cr_conflict.status_code == 409

    # Analyze & verify dates & approve claims
    await client.post(f"/api/v1/admin/revisions/{rev_id}/analyze", headers=hdrs)
    await run_pending_jobs_once(db_session_factory)

    det = await client.get(f"/api/v1/admin/revisions/{rev_id}")
    etag = det.headers["etag"]
    claims = det.json()["claims"]

    p_resp = await client.patch(
        f"/api/v1/admin/revisions/{rev_id}",
        headers={**hdrs, "If-Match": etag},
        json={"validity_verified": True},
    )
    assert p_resp.status_code == 200
    etag = p_resp.headers["etag"]

    d_resp = await client.post(
        f"/api/v1/admin/revisions/{rev_id}/decisions",
        headers={**hdrs, "If-Match": etag},
        json={
            "items": [
                {"claim_id": c["claim_id"], "action": "approve", "content_hash": c["content_hash"]}
                for c in claims
            ],
            "is_batch": True,
        },
    )
    assert d_resp.status_code == 200
    etag = d_resp.headers["etag"]
    await run_pending_jobs_once(db_session_factory)

    # Edit an already-approved claim -> invalidates approval & bumps ETag!
    edit_resp = await client.patch(
        f"/api/v1/admin/revisions/{rev_id}",
        headers={**hdrs, "If-Match": etag},
        json={"claims": [{"claim_id": claims[0]["claim_id"], "text": claims[0]["text"] + "（复核）"}]},
    )
    assert edit_resp.status_code == 200
    assert claims[0]["claim_id"] in edit_resp.json()["affected_claim_ids"]
    new_etag = edit_resp.headers["etag"]
    assert new_etag != etag

    # Using stale ETag returns 412 REVISION_CHANGED
    stale_pub = await client.post(
        f"/api/v1/admin/revisions/{rev_id}/publish",
        headers={**hdrs, "If-Match": etag},
        json={"confirm": True},
    )
    assert stale_pub.status_code == 412

    # Re-approve modified claim, rebuild index, then test dual-tab concurrent publish (1 succeeds, 1 fails 412/409)
    det2 = await client.get(f"/api/v1/admin/revisions/{rev_id}")
    c0_updated = next(c for c in det2.json()["claims"] if c["claim_id"] == claims[0]["claim_id"])
    assert c0_updated["decision"] == "pending"

    d2 = await client.post(
        f"/api/v1/admin/revisions/{rev_id}/decisions",
        headers={**hdrs, "If-Match": det2.headers["etag"]},
        json={
            "items": [
                {"claim_id": c0_updated["claim_id"], "action": "approve", "content_hash": c0_updated["content_hash"]}
            ],
            "is_batch": False,
        },
    )
    assert d2.status_code == 200
    pub_etag = d2.headers["etag"]
    await run_pending_jobs_once(db_session_factory)

    r_pub1, r_pub2 = await asyncio.gather(
        client.post(
            f"/api/v1/admin/revisions/{rev_id}/publish",
            headers={**hdrs, "If-Match": pub_etag},
            json={"confirm": True},
        ),
        client.post(
            f"/api/v1/admin/revisions/{rev_id}/publish",
            headers={**hdrs, "If-Match": pub_etag},
            json={"confirm": True},
        ),
    )
    codes = sorted([r_pub1.status_code, r_pub2.status_code])
    assert codes[0] == 200
    assert codes[1] in (409, 412)
    events = (
        await db.execute(select(PublicationEvent).where(PublicationEvent.revision_id == uuid.UUID(rev_id)))
    ).scalars().all()
    assert len(events) == 1


@pytest.mark.asyncio
async def test_e05_authz_draft_isolation_and_ssrf_guardrails(
    client: AsyncClient, db: AsyncSession, seeded_all: dict[str, Any]
) -> None:
    s1_src_id = seeded_all["docs"]["S1"]["source_id"]
    draft_rev = await create_revision(
        db, source_ids=[s1_src_id], title="未公开草稿", region_code="TEST_A", matter_code="property_fee"
    )

    # Unauthenticated read of admin endpoint -> 401
    r_adm = await client.get(f"/api/v1/admin/revisions/{draft_rev.id}")
    assert r_adm.status_code == 401

    # Public read of draft revision -> 404 (no leakage)
    r_pub = await client.get(f"/api/v1/publications/{draft_rev.id}")
    assert r_pub.status_code == 404

    # Public read with mismatched/random evidence ID -> 404
    s1_rev_id = seeded_all["docs"]["S1"]["revision_id"]
    r_ev = await client.get(f"/api/v1/publications/{s1_rev_id}/evidence/{uuid.uuid4()}")
    assert r_ev.status_code == 404

    # SSRF validation blocks private/loopback/cloud-metadata & non-allowlist URLs
    for bad_url in (
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/secret",
        "https://10.0.0.1/internal",
        "https://evil.example.com/policy.html",
        "https://gjj.hainan.gov.cn:8443/non-standard-port",
    ):
        with pytest.raises(AppError) as exc:
            validate_origin_url(bad_url)
        assert exc.value.status_code in (400, 403)
        assert exc.value.code in (
            "URL_SCHEME_FORBIDDEN",
            "SOURCE_HOST_NOT_ALLOWED",
            "URL_PORT_FORBIDDEN",
            "SSRF_BLOCKED",
        )

    # Ambiguous repeated quote in segment returns None (never guesses first occurrence - E06)
    assert locate_quote_in_segment("相同句子。相同句子。", "相同句子。") is None
    assert locate_quote_in_segment("前文😀目标句后文", "目标句") == (3, 6)


@pytest.mark.asyncio
async def test_e09_e10_e11_hybrid_retrieval_rrf_rerank_fallback_and_degradation(
    db: AsyncSession, seeded_all: dict[str, Any]
) -> None:
    # Pure RRF hand calculation check: rank 3 and rank 7 -> 1/63 + 1/67
    u_a = RankedUnit("r1", "s1", "u1", "g1", "c1", ["e1"], "text1", "property_fee", "TEST_A", 1.0, 3, "bm25")
    u_b = RankedUnit("r1", "s1", "u1", "g1", "c1", ["e1"], "text1", "property_fee", "TEST_A", 0.9, 7, "dense")
    fused = fuse_rrf([u_a], [u_b], rrf_k=60, top_n=20)
    assert len(fused) == 1
    assert abs(fused[0].rrf_score - (1.0 / 63.0 + 1.0 / 67.0)) < 1e-9

    # E09: Semantic paraphrase "这套房登记在爱人名下" (BM25 may miss "爱人", dense MUST still recall ownership!)
    trace = await hybrid_retrieve(db, query="这套房登记在爱人名下", region_code="TEST_A", matter_code="property_fee")
    assert len(trace.dense_hits) > 0
    assert any(g.group_id == "ownership" for g in trace.selected_groups)

    # E10: Bad rerank returning duplicate/out-of-bounds indices degrades cleanly to RRF order
    class BadReranker:
        model_id = "bad-rerank"

        async def rerank(self, query: str, documents: list[str], top_n: int | None = None) -> list[RerankResultItem]:
            return [RerankResultItem(index=999, score=1.0), RerankResultItem(index=0, score=0.5)]

    trace_bad = await hybrid_retrieve(
        db,
        query="甲区物业费权属要求",
        region_code="TEST_A",
        matter_code="property_fee",
        rerank_provider=BadReranker(),
    )
    assert "rerank_unavailable" in trace_bad.degraded
    assert len(trace_bad.selected_groups) > 0

    # E11: Sparse failure degrades cleanly to dense; dense failure degrades cleanly to sparse
    trace_no_bm25 = await hybrid_retrieve(
        db, query="甲区物业费权属要求", region_code="TEST_A", matter_code="property_fee", force_bm25_error=True
    )
    assert "sparse_unavailable" in trace_no_bm25.degraded
    assert len(trace_no_bm25.selected_groups) > 0

    trace_no_dense = await hybrid_retrieve(
        db, query="甲区物业费权属要求", region_code="TEST_A", matter_code="property_fee", force_dense_error=True
    )
    assert "dense_unavailable" in trace_no_dense.degraded
    assert len(trace_no_dense.selected_groups) > 0

    # Both failed -> both_failed=True
    trace_both = await hybrid_retrieve(
        db,
        query="甲区物业费权属要求",
        region_code="TEST_A",
        matter_code="property_fee",
        force_bm25_error=True,
        force_dense_error=True,
    )
    assert trace_both.both_failed is True


@pytest.mark.asyncio
async def test_e15_e16_server_consultation_dedup_409_and_concurrent_arrival(
    client: AsyncClient, seeded_all: dict[str, Any]
) -> None:
    bundle = get_provider_bundle()
    stub_consult = StubConsultModelProvider()
    set_provider_bundle_override(
        ProviderBundle(
            review_a=bundle.review_a,
            review_b=bundle.review_b,
            embedding=bundle.embedding,
            rerank=bundle.rerank,
            consult=stub_consult,
        )
    )

    same_rid = str(uuid.uuid4())
    r1, r2 = await asyncio.gather(
        post_consult(client, question="甲区物业费提取主要讲什么？", request_id=same_rid),
        post_consult(client, question="甲区物业费提取主要讲什么？", request_id=same_rid),
    )
    statuses = sorted([r1[0], r2[0]])
    assert statuses == [200, 409]
    conflict_body = r1[2] if r1[0] == 409 else r2[2]
    assert conflict_body is not None
    assert conflict_body["code"] == "CONSULTATION_ALREADY_ACCEPTED"
    # Model stub invoked AT MOST once!
    assert stub_consult.call_count == 1


@pytest.mark.asyncio
async def test_e18_e19_group_expansion_pulls_missed_exception_and_never_cross_fills_version(
    client: AsyncClient,
    db: AsyncSession,
    seeded_all: dict[str, Any],
) -> None:
    """TECH_SPEC 10.3 E18 & E19:
    - S1 para 2 has two fixed claims in group 'loan' (main rule + 3-period exception).
    - Inject 25 in-scope distractors so the exception unit is pushed outside top-20 recall.
    - Rerank stub ranks main rule in top-5 groups; real expand_groups MUST pull the exception unit!
    - Then E19 corrupts the exception evidence and puts a same-named exception in another revision ->
      zero fact frames, result.kind == 'insufficient', never cross-fills!
    """
    s1_rev_id = seeded_all["docs"]["S1"]["revision_id"]
    rset = (
        await db.execute(
            select(RetrievalSet).where(RetrievalSet.revision_id == s1_rev_id, RetrievalSet.state == "active")
        )
    ).scalar_one()
    loan_units = (
        await db.execute(
            select(RetrievalUnit)
            .where(RetrievalUnit.set_id == rset.id, RetrievalUnit.group_id == "loan")
            .order_by(RetrievalUnit.unit_id)
        )
    ).scalars().all()
    assert len(loan_units) == 2
    main_u = next(u for u in loan_units if "无未结清专项贷款可以申请" in u.canonical_text)
    exc_u = next(u for u in loan_units if "三期" in u.canonical_text)

    # Make exception unit orthogonal to query vector & remove its tokens so both BM25 & dense miss it (>20)
    exc_u.tokens = ["unrelated_placeholder_token"]
    exc_u.embedding = [0.0] * 1023 + [1.0]

    # Add 25 distractor units in same active set with high lexical/semantic similarity to "贷款 三期"
    emb = StubEmbeddingProvider()
    dist_vec = (await emb.embed_texts(["有贷款 提取后余额刚够还三期 专项贷款"]))[0]
    for i in range(25):
        db.add(
            RetrievalUnit(
                set_id=rset.id,
                unit_id=f"u_dist_{i:03d}",
                group_id=f"dist_{i:03d}",
                claim_id=main_u.claim_id,
                evidence_ids=[],
                canonical_text=f"干扰项 {i} 专项贷款 余额 三期 物业费",
                tokens=["干扰项", "专项贷款", "余额", "三期", "物业费"],
                text_hash=f"dh_{i}",
                embedding=dist_vec,
                embedding_model=emb.model_id,
                embedding_version=emb.version,
            )
        )
    await db.commit()

    # Reranker that puts main_u at index #1 while exc_u is NOT in candidates at all
    class E18Reranker:
        model_id = "e18-rerank"

        async def rerank(self, query: str, documents: list[str], top_n: int | None = None) -> list[RerankResultItem]:
            scored: list[RerankResultItem] = []
            for idx, doc in enumerate(documents):
                score = 0.99 if "无未结清专项贷款可以申请" in doc else 0.2 - idx * 0.001
                scored.append(RerankResultItem(index=idx, score=score))
            scored.sort(key=lambda x: -x.score)
            return scored

    # Ensure main_u enters fused candidates
    main_u.embedding = dist_vec
    await db.commit()

    trace = await hybrid_retrieve(
        db,
        query="有贷款，提取后余额刚够还三期，满足贷款要求吗？",
        region_code="TEST_A",
        matter_code="property_fee",
        rerank_provider=E18Reranker(),
    )
    # Before expansion: exception unit NOT in fused hits
    assert exc_u.unit_id not in [h["unit_id"] for h in trace.fused_hits]
    # After real expand_groups: loan group has BOTH main claim & exception claim!
    loan_grp = next(g for g in trace.selected_groups if g.group_id == "loan")
    assert exc_u.unit_id in loan_grp.added_unit_ids
    assert str(exc_u.claim_id) in [c["claim_id"] for c in loan_grp.claims]
    assert loan_grp.missing_claim_ids == []

    # E18 end-to-end consult with Q05 succeeds with exception citation included
    bundle = get_provider_bundle()
    set_provider_bundle_override(
        ProviderBundle(
            review_a=bundle.review_a,
            review_b=bundle.review_b,
            embedding=bundle.embedding,
            rerank=E18Reranker(),
            consult=bundle.consult,
        )
    )
    st, frames, res = await post_consult(
        client, question="有贷款，提取后余额刚够还三期，满足贷款要求吗？"
    )
    assert st == 200 and res is not None
    assert res["kind"] == "answer"
    assert "符合" in res["summary"]
    assert any("三期" in f["data"]["excerpt"] for f in frames if f["event"] == "evidence")

    # E19: Corrupt exception evidence quote (making it unreadable) while S3 still has a same-named loan group!
    exc_ev = await db.get(Evidence, uuid.UUID(exc_u.evidence_ids[0]))
    assert exc_ev is not None
    exc_ev.quote = "CORRUPTED_NON_MATCHING_QUOTE"
    await db.commit()

    st19, frames19, res19 = await post_consult(
        client, question="有贷款，提取后余额刚够还三期，满足贷款要求吗？"
    )
    assert st19 == 200 and res19 is not None
    assert res19["kind"] == "insufficient"
    assert len([f for f in frames19 if f["event"] == "fact"]) == 0  # Zero unsupported fact frames!


@pytest.mark.asyncio
async def test_e20_e21_multiturn_loan_dependency_correction_and_contradiction(
    client: AsyncClient, seeded_all: dict[str, Any]
) -> None:
    # E20-a: Unspecified loan -> asks has_loan -> True -> asks balance_periods -> 2 -> fails loan ->
    # correction "我说错了，贷款已经结清" -> clears balance_periods & asked_slot -> satisfies loan!
    st1, _, r1 = await post_consult(client, question="甲区物业费贷款条件怎么算？")
    assert st1 == 200 and r1 is not None and r1["kind"] == "clarify"
    assert r1["question"]["slot"] == "has_loan"

    c1 = r1["next_context"]
    st2, _, r2 = await post_consult(
        client,
        question="甲区物业费贷款条件怎么算？",
        turn=2,
        facts=c1["facts"],
        asked_slots=c1["asked_slots"],
        reply={"slot": "has_loan", "value": True},
    )
    assert st2 == 200 and r2 is not None and r2["kind"] == "clarify"
    assert r2["question"]["slot"] == "balance_periods"

    c2 = r2["next_context"]
    st3, _, r3 = await post_consult(
        client,
        question="甲区物业费贷款条件怎么算？",
        turn=3,
        facts=c2["facts"],
        asked_slots=c2["asked_slots"],
        reply={"slot": "balance_periods", "value": 2},
    )
    assert st3 == 200 and r3 is not None and r3["kind"] == "answer"
    assert "不符" in r3["summary"]

    # Correction: "我说错了，贷款已经结清" -> must clear old balance_periods!
    c3 = r3["next_context"]
    st4, _, r4 = await post_consult(
        client,
        question="甲区物业费贷款条件怎么算？",
        turn=4,
        facts=c3["facts"],
        asked_slots=c3["asked_slots"],
        reply={"slot": None, "text": "我说错了，贷款已经结清"},
    )
    assert st4 == 200 and r4 is not None and r4["kind"] == "answer"
    assert r4["next_context"]["facts"].get("has_loan") is False
    assert "balance_periods" not in r4["next_context"]["facts"]
    assert "balance_periods" not in r4["next_context"]["asked_slots"]
    assert "满足" in r4["summary"]

    # E20-b: Directly answering no loan on turn 1 never asks balance_periods
    st_no, _, r_no = await post_consult(client, question="我没有未结清专项贷款，满足贷款条件吗？")
    assert st_no == 200 and r_no is not None and r_no["kind"] == "answer"
    assert r_no.get("question") is None

    # E21-a: unknown -> then proactively supply 3 periods -> recalculates to pass
    st_u1, _, ru1 = await post_consult(
        client, question="甲区这套房还有专项贷款，肯定不能申请吗？"
    )
    assert st_u1 == 200 and ru1 is not None and ru1["kind"] == "clarify"
    st_u2, _, ru2 = await post_consult(
        client,
        question="甲区这套房还有专项贷款，肯定不能申请吗？",
        turn=2,
        facts=ru1["next_context"]["facts"],
        asked_slots=ru1["next_context"]["asked_slots"],
        reply={"slot": "balance_periods", "value": "unknown"},
    )
    assert st_u2 == 200 and ru2 is not None and ru2["kind"] == "answer"
    st_u3, _, ru3 = await post_consult(
        client,
        question="甲区这套房还有专项贷款，肯定不能申请吗？",
        turn=3,
        facts=ru2["next_context"]["facts"],
        asked_slots=ru2["next_context"]["asked_slots"],
        reply={"slot": None, "text": "我查好了，提取后余额刚够三期"},
    )
    assert st_u3 == 200 and ru3 is not None and ru3["kind"] == "answer"
    assert "符合" in ru3["summary"]

    # E21-b: Contradictory balance in one utterance -> clarify, no deterministic judgement
    st_c, _, rc = await post_consult(
        client, question="有专项贷款，余额够三期又好像只够两期，能办吗？"
    )
    assert st_c == 200 and rc is not None and rc["kind"] == "clarify"
    assert "冲突" in rc["summary"]


@pytest.mark.asyncio
async def test_t11_repealed_policy_without_replacement_not_used_as_current(
    client: AsyncClient, db: AsyncSession, seeded_all: dict[str, Any]
) -> None:
    s4_rev_id = seeded_all["docs"]["S4"]["revision_id"]
    rev4 = await db.get(Revision, s4_rev_id)
    assert rev4 is not None
    rev4.repealed_on = date(2030, 1, 5)
    await db.commit()

    # Public detail still accessible for historical inspection, clearly labeled 'repealed'
    pub = await client.get(f"/api/v1/publications/{s4_rev_id}")
    assert pub.status_code == 200
    assert pub.json()["effect"] == "repealed"

    # Consultation for region B MUST NOT quote repealed S4 as current rule
    st, _, res = await post_consult(client, question="乙区物业费在哪办？", region="TEST_B")
    assert st == 200 and res is not None
    assert res["kind"] == "insufficient"
    assert "演示入口 C" not in res["summary"]
