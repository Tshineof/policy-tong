"""Concurrency, crash-recovery, transaction consistency, observability, and production-isolation tests."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import timedelta
from typing import Any

import httpx
import pytest
import respx
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from tests.fixtures.mock_corpus import seed_doc_through_pipeline

from app.core.clock import shanghai_today, utc_now
from app.core.config import get_settings
from app.core.observability import (
    bind_request_context,
    log_event,
    redact_text,
    sanitize_log_payload,
)
from app.db.models import Job, PublicationEvent, RetrievalSet, RetrievalUnit, Revision
from app.jobs.worker import claim_next_job
from app.providers.base import ProviderTransientError
from app.providers.real import OpenAICompatReviewProvider
from app.publication.service import publish_revision
from app.retrieval.service import build_retrieval_set_for_revision, execute_build_index_job
from tests.conftest import post_consult


@pytest.mark.asyncio
async def test_concurrent_worker_claim_skip_locked_no_double_claim(
    db: AsyncSession,
    db_session_factory: async_sessionmaker[AsyncSession],
    seeded_all: dict[str, Any],
) -> None:
    """10 concurrent workers competing for 6 queued jobs must claim each job exactly once."""
    s1_rev_id = seeded_all["docs"]["S1"]["revision_id"]
    await db.execute(delete(Job))
    await db.commit()
    now = utc_now()
    created_ids: set[uuid.UUID] = set()
    for i in range(6):
        j = Job(
            type="build_index",
            revision_id=s1_rev_id,
            input_hash=f"concurrent_claim_{i}",
            state="queued",
            stage="build_units",
            available_at=now,
        )
        db.add(j)
        await db.flush()
        created_ids.add(j.id)
    await db.commit()

    results = await asyncio.gather(*[claim_next_job(db_session_factory) for _ in range(10)])
    claimed = [r for r in results if r is not None]
    nones = [r for r in results if r is None]

    assert len(claimed) == 6
    assert len(nones) == 4
    claimed_ids = {j.id for j in claimed}
    assert claimed_ids == created_ids
    assert len({j.lease_token for j in claimed}) == 6
    assert all(j.state == "running" and j.attempt == 1 and j.lease_until is not None for j in claimed)


@pytest.mark.asyncio
async def test_expired_lease_recovery_and_stale_worker_fence(
    db: AsyncSession,
    db_session_factory: async_sessionmaker[AsyncSession],
    seeded_all: dict[str, Any],
) -> None:
    """Crashed worker's expired lease is reclaimed with bumped attempt/token; late stale worker cannot overwrite."""
    s1_rev_id = seeded_all["docs"]["S1"]["revision_id"]
    old_token = uuid.uuid4()
    expired_job = Job(
        type="build_index",
        revision_id=s1_rev_id,
        input_hash="expired_lease_test",
        state="running",
        stage="build_units",
        attempt=1,
        available_at=utc_now() - timedelta(minutes=5),
        lease_token=old_token,
        lease_until=utc_now() - timedelta(seconds=10),
    )
    db.add(expired_job)
    await db.commit()
    job_id = expired_job.id

    reclaimed = await claim_next_job(db_session_factory)
    assert reclaimed is not None
    assert reclaimed.id == job_id
    assert reclaimed.attempt == 2
    assert reclaimed.lease_token is not None
    assert reclaimed.lease_token != old_token

    # New worker finishes job cleanly
    async with db_session_factory() as s_new:
        j_new = await s_new.get(Job, job_id)
        assert j_new is not None
        await execute_build_index_job(s_new, j_new, expected_lease_token=reclaimed.lease_token)

    # Late stale worker attempts commit with old_token -> must be fenced off
    async with db_session_factory() as s_old:
        j_old = await s_old.get(Job, job_id)
        assert j_old is not None
        await execute_build_index_job(s_old, j_old, expected_lease_token=old_token)

    db.expire_all()
    final_job = await db.get(Job, job_id)
    assert final_job is not None
    assert final_job.state == "succeeded"
    assert final_job.attempt == 2
    assert final_job.lease_token is None


@pytest.mark.asyncio
async def test_failed_index_build_leaves_zero_partial_units_and_preserves_active_set(
    db: AsyncSession,
    seeded_all: dict[str, Any],
) -> None:
    """When embedding fails or returns invalid dimensions, failed RetrievalSet has 0 units and active set stays intact."""
    s1_rev_id = seeded_all["docs"]["S1"]["revision_id"]
    active_before = (
        await db.execute(
            select(RetrievalSet).where(
                RetrievalSet.revision_id == s1_rev_id, RetrievalSet.state == "active"
            )
        )
    ).scalar_one()
    units_before = (
        await db.execute(select(RetrievalUnit).where(RetrievalUnit.set_id == active_before.id))
    ).scalars().all()
    assert len(units_before) >= 4
    active_before_id = active_before.id
    units_before_count = len(units_before)

    class FailingEmbedding:
        model_id = "text-embedding-v4"
        version = "fail-v1"
        dimensions = 1024

        async def embed_texts(self, texts: list[str]) -> list[list[float]]:
            raise ProviderTransientError("UPSTREAM_503", "Simulated embedding outage")

    failed_set = await build_retrieval_set_for_revision(
        db, revision_id=s1_rev_id, embedding_provider=FailingEmbedding()
    )
    assert failed_set.state == "failed"
    failed_units = (
        await db.execute(select(RetrievalUnit).where(RetrievalUnit.set_id == failed_set.id))
    ).scalars().all()
    assert failed_units == []

    # Existing active retrieval set must remain untouched
    db.expire_all()
    active_after = await db.get(RetrievalSet, active_before_id)
    assert active_after is not None and active_after.state == "active"
    units_after = (
        await db.execute(select(RetrievalUnit).where(RetrievalUnit.set_id == active_before_id))
    ).scalars().all()
    assert len(units_after) == units_before_count


@pytest.mark.asyncio
async def test_concurrent_immediate_replacement_retires_old_set_once(
    db: AsyncSession,
    db_session_factory: async_sessionmaker[AsyncSession],
    seeded_all: dict[str, Any],
) -> None:
    """Two concurrent publish_revision calls replacing an active revision must serialize cleanly via FOR UPDATE."""
    admin_id = seeded_all["admin_id"]
    s1_policy_id = seeded_all["docs"]["S1"]["policy_id"]
    s1_rev_id = seeded_all["docs"]["S1"]["revision_id"]

    # Create & approve an unpublished replacement revision effective TODAY (immediate replacement)
    draft = await seed_doc_through_pipeline(
        db,
        db_session_factory,
        doc_key="S3",
        admin_id=admin_id,
        publish=False,
        policy_id=s1_policy_id,
        previous_id=s1_rev_id,
    )
    new_rev_id = draft["revision_id"]

    # Run analyze -> approve -> build_index without publishing yet
    from app.db.models import Claim
    from app.jobs.worker import run_pending_jobs_once
    from app.review.service import enqueue_analyze_revision, patch_revision, submit_decisions

    await enqueue_analyze_revision(db, revision_id=new_rev_id)
    await run_pending_jobs_once(db_session_factory)
    db.expire_all()
    rev_obj = await db.get(Revision, new_rev_id)
    assert rev_obj is not None
    # Set valid_from = today (2030-01-10) so replacement is immediate
    rev_obj, _ = await patch_revision(
        db,
        revision_id=new_rev_id,
        expected_lock_version=rev_obj.lock_version,
        updates={"validity_verified": True, "valid_from": shanghai_today()},
    )
    claims = (await db.execute(select(Claim).where(Claim.revision_id == new_rev_id))).scalars().all()
    rev_obj, _ = await submit_decisions(
        db,
        revision_id=new_rev_id,
        expected_lock_version=rev_obj.lock_version,
        reviewer_id=admin_id,
        items=[{"claim_id": c.id, "action": "approve", "content_hash": c.content_hash} for c in claims],
        is_batch=True,
    )
    await build_retrieval_set_for_revision(db, revision_id=new_rev_id)
    lock_ver = rev_obj.lock_version

    # Remove future S3 published revision first so date range [2030-01-10, inf) only replaces S1
    s3_rev_id = seeded_all["docs"]["S3"]["revision_id"]
    s3_obj = await db.get(Revision, s3_rev_id)
    if s3_obj is not None:
        s3_obj.state = "withdrawn"
        await db.commit()

    async def _try_publish() -> str:
        async with db_session_factory() as sess:
            try:
                await publish_revision(
                    sess,
                    revision_id=new_rev_id,
                    expected_lock_version=lock_ver,
                    operator_id=admin_id,
                    confirm=True,
                    replace_previous_id=s1_rev_id,
                )
                return "ok"
            except Exception as exc:
                return f"err:{getattr(exc, 'status_code', type(exc).__name__)}"

    outcomes = sorted(await asyncio.gather(_try_publish(), _try_publish()))
    assert outcomes[0].startswith("err:")
    assert outcomes[1] == "ok"

    # Exactly 1 replace event, S1's retrieval set retired, new_rev has exactly 1 active set
    db.expire_all()
    events = (
        await db.execute(
            select(PublicationEvent).where(PublicationEvent.revision_id == new_rev_id)
        )
    ).scalars().all()
    assert len(events) == 1 and events[0].action == "replace"

    s1_active = (
        await db.execute(
            select(RetrievalSet).where(
                RetrievalSet.revision_id == s1_rev_id, RetrievalSet.state == "active"
            )
        )
    ).scalars().all()
    assert s1_active == []

    new_active = (
        await db.execute(
            select(RetrievalSet).where(
                RetrievalSet.revision_id == new_rev_id, RetrievalSet.state == "active"
            )
        )
    ).scalars().all()
    assert len(new_active) == 1


@pytest.mark.asyncio
@respx.mock
async def test_observability_request_id_stage_timings_tokens_retries_and_redaction(
    client: AsyncClient,
    seeded_all: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify request_id end-to-end propagation, stage timings, retries/tokens/cost, and strict PII/secret redaction."""
    # 1. Direct redaction unit verification
    dirty = {
        "question": "我叫张三，手机号 13812345678，身份证 460102199001011234，银行卡 6222021234567890123",
        "authorization": "Bearer sk-supersecret1234567890",
        "api_key": "sk-anothersecret987654321",
        "nested": {"note": "联系 test@example.com 或 13900001111，密钥 sk-leakme123456"},
    }
    clean = sanitize_log_payload(dirty)
    assert clean["question"] == "[REDACTED]"
    assert clean["authorization"] == "[REDACTED]"
    assert clean["api_key"] == "[REDACTED]"
    assert "test@example.com" not in clean["nested"]["note"]
    assert "13900001111" not in clean["nested"]["note"]
    assert "sk-leakme123456" not in clean["nested"]["note"]
    assert "[REDACTED_ID]" in redact_text("证件460102199001011234")
    assert "[REDACTED_CARD]" in redact_text("卡号6222021234567890123")

    # 2. Provider retry + token + cost + X-Request-ID upstream header propagation
    base = "https://mock-obs-provider.local"
    seen_req_ids: list[str | None] = []

    def _side_effect(request: httpx.Request) -> httpx.Response:
        seen_req_ids.append(request.headers.get("X-Request-ID"))
        if len(seen_req_ids) == 1:
            return httpx.Response(503, text="Transient overload", headers={"Retry-After": "0.01"})
        return httpx.Response(
            200,
            json={
                "model": "deepseek-chat-2026",
                "usage": {"prompt_tokens": 150, "completion_tokens": 50, "total_tokens": 200},
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"summary": "ok", "claims": []})
                        }
                    }
                ],
            },
        )

    respx.post(f"{base}/chat/completions").mock(side_effect=_side_effect)
    provider = OpenAICompatReviewProvider(
        base_url=base, api_key="sk-secret-do-not-log-123456", model_id="deepseek-chat"
    )
    trace_rid = str(uuid.uuid4())
    with (
        caplog.at_level(logging.INFO, logger="policy_tong"),
        bind_request_context(trace_rid, with_trace=True) as trace_acc,
    ):
            _out, meta = await provider.extract_claims(
                region_code="460000", matter_code="property_fee", title="t", segments=[]
            )
            assert meta.retries == 1
            assert seen_req_ids == [trace_rid, trace_rid]
            assert trace_acc is not None
            summary = trace_acc.summary()
            assert summary["total_retries"] == 1
            assert summary["total_tokens"] == 200
            assert summary["estimated_cost_cny"] > 0.0

    # Ensure API key never appears in logs
    all_logs = "\n".join(rec.getMessage() for rec in caplog.records)
    assert "sk-secret-do-not-log-123456" not in all_logs
    assert trace_rid in all_logs

    # 3. End-to-end consultation request_id propagation & zero plaintext question logging
    caplog.clear()
    consult_rid = str(uuid.uuid4())
    secret_question = "甲区物业费提取主要讲什么？PRIVATE_MARKER_XYZ"
    with caplog.at_level(logging.INFO, logger="policy_tong"):
        st, _frames, res = await post_consult(
            client, question=secret_question, request_id=consult_rid
        )
    assert st == 200 and res is not None and res["kind"] == "answer"

    parsed_logs = []
    for rec in caplog.records:
        msg = rec.getMessage()
        assert "PRIVATE_MARKER_XYZ" not in msg  # Raw user question must NEVER be logged!
        try:
            parsed_logs.append(json.loads(msg))
        except json.JSONDecodeError:
            continue

    retrieval_logs = [
        d for d in parsed_logs if d.get("event") == "retrieval_completed" and d.get("request_id") == consult_rid
    ]
    consult_logs = [
        d for d in parsed_logs if d.get("event") == "consultation_completed" and d.get("request_id") == consult_rid
    ]
    assert len(retrieval_logs) >= 1
    for field_name in ("bm25_ms", "dense_ms", "rrf_ms", "rerank_ms", "expand_ms"):
        assert field_name in retrieval_logs[0]
    assert len(consult_logs) == 1
    assert consult_logs[0]["result_kind"] == "answer"
    assert consult_logs[0]["telemetry"]["request_id"] == consult_rid

    # Also test log_event directly strips sensitive keys
    emitted = log_event(logging.getLogger("policy_tong.test"), "redaction_probe", password="secret", query="raw")
    assert emitted["password"] == "[REDACTED]"
    assert emitted["query"] == "[REDACTED]"


@pytest.mark.asyncio
async def test_production_mode_never_loads_mock_regions_or_mock_rules(
    client: AsyncClient,
    seeded_all: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if mock S1-S4 rows exist in DB, APP_ENV=production + DEMO_MODE=false must never expose
    TEST_* regions or route production queries onto TEST_A synthetic rules.
    """
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("FIXED_CLOCK_ISO", "")
    monkeypatch.setenv("SESSION_SECRET", "prod-secret-key-at-least-32-characters-long-123456")
    monkeypatch.setenv("PROVIDER_MODE", "stub")
    get_settings.cache_clear()
    try:
        meta = (await client.get("/api/v1/meta")).json()
        assert meta["demo_mode"] is False
        assert meta["demo_banner_text"] == ""
        assert [r["code"] for r in meta["regions"]] == ["460000"]

        # Consulting under production region 460000 even mentioning "甲区" must NOT match TEST_A mock S1!
        st, _frames, res = await post_consult(
            client,
            question="甲区物业费提取主要讲什么？",
            region="460000",
        )
        assert st == 200 and res is not None
        assert res["kind"] == "insufficient"
        assert "演示入口 A" not in res["summary"]
    finally:
        for k in ("APP_ENV", "DEMO_MODE", "FIXED_CLOCK_ISO", "SESSION_SECRET", "PROVIDER_MODE"):
            monkeypatch.delenv(k, raising=False)
        get_settings.cache_clear()
