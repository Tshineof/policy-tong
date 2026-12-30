"""Failing-first reproduction tests for defects identified during independent I1 Code Review.

Covers:
1. RealConsultModelProvider calling real HTTP API + OpenAICompatReviewProvider 1-time schema repair
   + CircuitBreaker open/cooldown/probe + retry/fatal semantics (via respx, zero live calls).
2. DEMO_MODE=false region isolation (TEST_A/B/C must not leak into /api/v1/meta or region parsing).
3. Unmapped RuleGroup (rule_key=None) must NOT apply hardcoded S1 3-period loan threshold.
4. Result verifier strips/falls back on fabricated hotline numbers or approval guarantees & ungrounded items.
5. Dynamic follow-up max-3-clarifications cap & dynamic conflict slot handling.
6. Lease-loss guard in execute_ingest_job and execute_build_index_job.
7. patch_revision updating validity_verified must NOT retire an already-ready RetrievalSet.
"""
from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.consult.service import verify_result_payload
from app.core.clock import utc_now
from app.core.config import get_settings
from app.db.models import Job, RetrievalSet, RuleGroup
from app.ingest.service import execute_ingest_job
from app.jobs.worker import run_pending_jobs_once
from app.providers.base import ProviderFatalError, ProviderTransientError
from app.providers.real import (
    CircuitBreaker,
    DashScopeEmbeddingProvider,
    DashScopeRerankProvider,
    OpenAICompatReviewProvider,
    RealConsultModelProvider,
)
from app.retrieval.service import (
    ExpandedGroup,
    check_evidence,
    execute_build_index_job,
)
from app.review.service import create_revision, enqueue_analyze_revision
from tests.conftest import login_admin_client, post_consult


@pytest.mark.asyncio
@respx.mock
async def test_defect1_real_consult_provider_and_review_schema_repair_and_circuit_breaker() -> None:
    # 1a. RealConsultModelProvider must actually call /chat/completions for parse_intent_and_facts & compose_summary
    base = "https://mock-deepseek.local"
    route = respx.post(f"{base}/chat/completions").mock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "model": "deepseek-chat-2026",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "intent_hint": "property_fee",
                                        "extracted_facts": {"has_loan": True},
                                    }
                                )
                            }
                        }
                    ],
                },
            ),
            httpx.Response(
                200,
                json={
                    "model": "deepseek-chat-2026",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"summary": "基于已核验条款，有专项贷款需核对提取后余额。"}
                                )
                            }
                        }
                    ],
                },
            ),
        ]
    )

    consult_provider = RealConsultModelProvider(
        base_url=base, api_key="test-key", model_id="deepseek-chat"
    )
    parsed = await consult_provider.parse_intent_and_facts(
        question="有专项贷款怎么算？", reply_text=None, known_facts={}
    )
    assert route.call_count == 1
    assert parsed["intent_hint"] == "property_fee"
    assert parsed["extracted_facts"]["has_loan"] is True

    summary = await consult_provider.compose_summary(
        question="有专项贷款怎么算？",
        kind="answer",
        facts=[{"text": "有未结清专项贷款时，提取后家庭余额足够偿还三期也可申请。"}],
        missing=[],
        default_summary="默认摘要",
    )
    assert route.call_count == 2
    assert "已核验条款" in summary

    # 1b. OpenAICompatReviewProvider retries ONCE on malformed JSON/schema error before failing
    review_base = "https://mock-qwen.local"
    review_route = respx.post(f"{review_base}/chat/completions").mock(
        side_effect=[
            # Attempt 1: invalid schema (missing required fields)
            httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"bad_field": 123}'}}]},
            ),
            # Attempt 2: repaired valid ExtractionOutput JSON
            httpx.Response(
                200,
                json={
                    "model": "qwen-plus-latest",
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "summary": "修复后的摘要",
                                        "claims": [
                                            {
                                                "slot": "requirement",
                                                "subject": "applicant",
                                                "scope": "460000:property_fee",
                                                "statement": "须为家庭名下自住住房。",
                                                "direct_or_inferred": "direct",
                                                "quotes": [
                                                    {"segment_id": "seg-1", "quote": "家庭名下自住住房"}
                                                ],
                                                "group_id": "ownership",
                                                "critical": True,
                                            }
                                        ],
                                    }
                                )
                            }
                        }
                    ],
                },
            ),
        ]
    )
    rev_provider = OpenAICompatReviewProvider(
        base_url=review_base, api_key="test-key", model_id="qwen-plus"
    )
    out, meta = await rev_provider.extract_claims(
        region_code="460000",
        matter_code="property_fee",
        title="测试",
        segments=[{"id": "seg-1", "text": "家庭名下自住住房"}],
    )
    assert review_route.call_count == 2
    assert out.summary == "修复后的摘要"
    assert len(out.claims) == 1
    assert meta.reported_version == "qwen-plus-latest"

    # 1c. 401 auth error fails immediately without retry
    auth_base = "https://mock-authfail.local"
    auth_route = respx.post(f"{auth_base}/embeddings").mock(
        return_value=httpx.Response(401, text="Unauthorized")
    )
    emb_provider = DashScopeEmbeddingProvider(
        base_url=auth_base, api_key="bad-key", model_id="text-embedding-v4", dimensions=4
    )
    with pytest.raises(ProviderFatalError):
        await emb_provider.embed_texts(["hello"])
    assert auth_route.call_count == 1

    # 1d. CircuitBreaker opens after 5 transient failures and rejects 6th without hitting network
    cb_base = "https://mock-cb.local"
    cb_route = respx.post(f"{cb_base}/rerank").mock(
        return_value=httpx.Response(503, text="Service Unavailable")
    )
    breaker = CircuitBreaker(failure_threshold=5, cooldown_sec=60.0)
    rr_provider = DashScopeRerankProvider(
        rerank_url=f"{cb_base}/rerank", api_key="k", model_id="qwen3-rerank", breaker=breaker
    )
    for _ in range(5):
        with pytest.raises(ProviderTransientError):
            await rr_provider.rerank("q", ["doc1"])
    assert cb_route.call_count == 5

    # 6th call must raise CIRCUIT_OPEN without incrementing cb_route.call_count
    with pytest.raises(ProviderTransientError) as exc_cb:
        await rr_provider.rerank("q", ["doc1"])
    assert exc_cb.value.code == "CIRCUIT_OPEN"
    assert cb_route.call_count == 5


@pytest.mark.asyncio
async def test_defect2_demo_mode_false_isolates_mock_regions(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DEMO_MODE", "false")
    get_settings.cache_clear()
    try:
        resp = await client.get("/api/v1/meta")
        assert resp.status_code == 200
        data = resp.json()
        assert data["demo_mode"] is False
        region_codes = {r["code"] for r in data["regions"]}
        assert "460000" in region_codes
        assert "TEST_A" not in region_codes
        assert "TEST_B" not in region_codes
        assert "TEST_C" not in region_codes
    finally:
        monkeypatch.delenv("DEMO_MODE", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_defect3_unmapped_rule_group_does_not_apply_hardcoded_s1_threshold(
    client: AsyncClient,
    db: AsyncSession,
    seeded_all: dict[str, Any],
) -> None:
    """TECH_SPEC 6.4: When a revision's RuleGroup lacks an audited rule_key mapping,
    consult must fall back to plain verified rule display + missing items rather than applying S1's 3-period rule.
    """
    s1_rev_id = seeded_all["docs"]["S1"]["revision_id"]
    rg = (
        await db.execute(
            select(RuleGroup).where(RuleGroup.revision_id == s1_rev_id, RuleGroup.group_id == "loan")
        )
    ).scalar_one()
    rg.rule_key = None
    rg.rule_version = None
    await db.commit()

    st, _frames, res = await post_consult(
        client, question="有贷款，提取后只够两期，贷款这一项呢？"
    )
    assert st == 200 and res is not None
    # Without audited template mapping, system must NOT claim "专项贷款项不符" using hardcoded S1 template
    assert res["kind"] == "answer"
    assert not any(it["id"] == "cond_loan_fail" for it in res["items"])
    assert len(res["citations"]) >= 1
    assert len(res["missing"]) >= 1


@pytest.mark.asyncio
async def test_defect4_result_verifier_drops_ungrounded_items_and_blocks_fabricated_hotlines() -> None:
    fake_group = ExpandedGroup(
        revision_id="rev-1",
        set_id="set-1",
        group_id="ownership",
        matter_code="property_fee",
        region_code="TEST_A",
        rule_key="property_fee_ownership",
        rule_version="v1",
        required_claim_ids=["cl-1"],
        required_evidence_ids=["ev-1"],
        units=[],
        claims=[
            {
                "claim_id": "cl-1",
                "slot": "requirement",
                "subject": "applicant",
                "scope": "TEST_A:property_fee",
                "text": "甲区物业费事项仅受理家庭名下的甲区自住住房。",
                "kind": "direct",
                "group_id": "ownership",
                "evidence_ids": ["ev-1"],
            }
        ],
        evidences=[
            {
                "evidence_id": "ev-1",
                "revision_id": "rev-1",
                "segment_id": "seg-1",
                "page": 1,
                "section": "正文",
                "paragraph": 1,
                "quote": "甲区物业费事项仅受理家庭名下的甲区自住住房。",
            }
        ],
    )

    dirty_payload = {
        "kind": "answer",
        "summary": "保证您100%能批下来！请拨打热线 0898-12329 办理。",
        "items": [
            {
                "id": "valid_1",
                "kind": "reviewed_fact",
                "text": "甲区物业费事项仅受理家庭名下的甲区自住住房。",
                "claim_ids": ["cl-1"],
                "citation_ids": ["c1"],
            },
            {
                "id": "hallucinated_item",
                "kind": "condition_status",
                "text": "凭空捏造的无据断言",
                "claim_ids": ["nonexistent-claim"],
                "citation_ids": ["c999"],
            },
        ],
        "missing": [],
        "next_step": "拨打 400-888-9999 立即包过。",
        "citations": [
            {"id": "c1", "revision_id": "rev-1", "evidence_id": "ev-1", "label": "第1段"},
            {"id": "c_bad", "revision_id": "rev-other", "evidence_id": "ev-bad", "label": "伪造"},
        ],
        "degraded": [],
        "next_context": {"facts": {}, "asked_slots": []},
    }

    verified = verify_result_payload(
        dirty_payload,
        focused_groups=[fake_group],
        fallback_summary="安全兜底摘要。",
    )
    # Fabricated phone numbers & approval promises must be stripped/replaced
    assert "0898-12329" not in verified["summary"]
    assert "保证" not in verified["summary"]
    assert "400-888-9999" not in verified["next_step"]
    # Invalid citations & ungrounded items must be removed
    assert [c["id"] for c in verified["citations"]] == ["c1"]
    assert [it["id"] for it in verified["items"]] == ["valid_1"]


@pytest.mark.asyncio
async def test_defect5_max_three_clarifications_cap_and_check_evidence_api(
    client: AsyncClient,
    db: AsyncSession,
    seeded_all: dict[str, Any],
) -> None:
    # Already asked 3 slots -> must NOT emit a 4th clarify; must summarize known + pending
    st, _frames, res = await post_consult(
        client,
        question="甲区物业费贷款条件怎么算？",
        turn=4,
        facts={},
        asked_slots=["matter", "housing", "ownership"],
    )
    assert st == 200 and res is not None
    assert res["kind"] == "answer"
    assert res.get("question") is None
    assert len(res["missing"]) >= 1

    # Verify standalone check_evidence function exists and validates groups cleanly
    s1_rev_id = str(seeded_all["docs"]["S1"]["revision_id"])
    rset = (
        await db.execute(
            select(RetrievalSet).where(
                RetrievalSet.revision_id == uuid.UUID(s1_rev_id), RetrievalSet.state == "active"
            )
        )
    ).scalar_one()
    ok, reason = await check_evidence(
        db,
        groups=[],
        revision_ids=[s1_rev_id],
        set_ids=[str(rset.id)],
    )
    assert ok is False
    assert reason == "no_groups"


@pytest.mark.asyncio
async def test_defect6_lease_loss_blocks_stale_ingest_and_build_index_commit(
    db: AsyncSession,
    seeded_all: dict[str, Any],
) -> None:
    s1_src_id = seeded_all["docs"]["S1"]["source_id"]
    s1_rev_id = seeded_all["docs"]["S1"]["revision_id"]

    # Create a running build_index job whose lease_token in DB has been replaced by another worker
    real_token = uuid.uuid4()
    stale_token = uuid.uuid4()
    job = Job(
        type="build_index",
        revision_id=s1_rev_id,
        input_hash="hash_lease_test",
        state="running",
        stage="build_units",
        available_at=utc_now(),
        lease_token=real_token,
    )
    db.add(job)
    await db.commit()
    job_id = job.id

    # Stale worker attempts to execute with stale_token -> must NOT mark job succeeded!
    await execute_build_index_job(db, job, expected_lease_token=stale_token)
    db.expire_all()
    fresh = await db.get(Job, job_id)
    assert fresh is not None
    assert fresh.state == "running"
    assert fresh.lease_token == real_token

    # Same for ingest_source
    ing_job = Job(
        type="ingest_source",
        source_id=s1_src_id,
        input_hash="hash_ing_lease",
        state="running",
        stage="parse",
        available_at=utc_now(),
        lease_token=real_token,
        payload={"mode": "upload"},
    )
    db.add(ing_job)
    await db.commit()
    ing_id = ing_job.id

    await execute_ingest_job(db, ing_job, expected_lease_token=stale_token)
    db.expire_all()
    fresh_ing = await db.get(Job, ing_id)
    assert fresh_ing is not None
    assert fresh_ing.state == "running"
    assert fresh_ing.lease_token == real_token


@pytest.mark.asyncio
async def test_defect7_patch_validity_verified_preserves_ready_index(
    client: AsyncClient,
    db: AsyncSession,
    db_session_factory: async_sessionmaker[AsyncSession],
    seeded_all: dict[str, Any],
) -> None:
    s1_src_id = seeded_all["docs"]["S1"]["source_id"]
    csrf = await login_admin_client(client)
    hdrs = {"X-CSRF-Token": csrf, "Origin": "http://127.0.0.1:5173"}

    rev = await create_revision(
        db,
        source_ids=[s1_src_id],
        title="Defect 7 效力核验顺序测试",
        region_code="TEST_A",
        matter_code="property_fee",
    )
    await enqueue_analyze_revision(db, revision_id=rev.id)
    await run_pending_jobs_once(db_session_factory)

    # Admin approves claims FIRST -> index builds and becomes ready
    det = await client.get(f"/api/v1/admin/revisions/{rev.id}")
    claims = det.json()["claims"]
    d_resp = await client.post(
        f"/api/v1/admin/revisions/{rev.id}/decisions",
        headers={**hdrs, "If-Match": det.headers["etag"]},
        json={
            "items": [
                {"claim_id": c["claim_id"], "action": "approve", "content_hash": c["content_hash"]}
                for c in claims
            ],
            "is_batch": True,
        },
    )
    assert d_resp.status_code == 200
    await run_pending_jobs_once(db_session_factory)

    det_ready = await client.get(f"/api/v1/admin/revisions/{rev.id}")
    assert det_ready.json()["index_status"] == "ready"

    # Now admin checks validity_verified=True -> ready index MUST remain ready, and publish succeeds!
    p_resp = await client.patch(
        f"/api/v1/admin/revisions/{rev.id}",
        headers={**hdrs, "If-Match": det_ready.headers["etag"]},
        json={"validity_verified": True, "valid_from": "2030-01-01"},
    )
    assert p_resp.status_code == 200

    pub_resp = await client.post(
        f"/api/v1/admin/revisions/{rev.id}/publish",
        headers={**hdrs, "If-Match": p_resp.headers["etag"]},
        json={"confirm": True},
    )
    assert pub_resp.status_code == 200, pub_resp.text


@pytest.mark.asyncio
async def test_defect8_real_provider_mode_without_keys_refuses_silent_stub_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When PROVIDER_MODE=real and API keys are missing, registry MUST raise loudly
    instead of silently falling back to stub providers.
    """
    from app.providers.registry import get_provider_bundle, set_provider_bundle_override

    set_provider_bundle_override(None)
    monkeypatch.setenv("PROVIDER_MODE", "real")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "")
    get_settings.cache_clear()
    try:
        with pytest.raises(RuntimeError, match="PROVIDER_MODE=real"):
            get_provider_bundle()
    finally:
        monkeypatch.delenv("PROVIDER_MODE", raising=False)
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_defect9_production_guards_block_seeds_and_demo_mode_and_weak_secret(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Production environment must refuse synthetic seeding, reject weak default secrets,
    never expose demo regions, and never apply synthetic rules.
    """
    from app.seeds import assert_seeding_allowed

    # 1. DEMO_MODE=false even outside production must refuse synthetic seeding
    monkeypatch.setenv("APP_ENV", "staging")
    monkeypatch.setenv("DEMO_MODE", "false")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="synthetic"):
        assert_seeding_allowed(get_settings())

    # 2. APP_ENV=production even with DEMO_MODE=true must refuse synthetic seeding & fail runtime validation
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEMO_MODE", "true")
    monkeypatch.setenv("FIXED_CLOCK_ISO", "")
    monkeypatch.setenv("SESSION_SECRET", "dev-insecure-change-me-32-bytes-minimum")
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="synthetic"):
        assert_seeding_allowed(get_settings())
    with pytest.raises(ValueError, match="DEMO_MODE"):
        get_settings().validate_runtime_config()

    # 3. APP_ENV=production + DEMO_MODE=false + weak secret -> rejected by validate_runtime_config
    monkeypatch.setenv("DEMO_MODE", "false")
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="SESSION_SECRET"):
        get_settings().validate_runtime_config()

    # 4. APP_ENV=production + DEMO_MODE=false + strong secret -> /api/v1/meta hides demo regions
    monkeypatch.setenv("SESSION_SECRET", "a-strong-random-production-secret-at-least-32-chars")
    monkeypatch.setenv("PROVIDER_MODE", "stub")
    get_settings.cache_clear()
    try:
        get_settings().validate_runtime_config()
        meta = (await client.get("/api/v1/meta")).json()
        assert meta["demo_mode"] is False
        assert meta["demo_banner_text"] == ""
        region_codes = {r["code"] for r in meta["regions"]}
        assert region_codes == {"460000"}
    finally:
        for k in ("APP_ENV", "DEMO_MODE", "FIXED_CLOCK_ISO", "SESSION_SECRET", "PROVIDER_MODE"):
            monkeypatch.delenv(k, raising=False)
        get_settings.cache_clear()
