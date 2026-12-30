from __future__ import annotations

import time
import uuid
from collections import defaultdict
from collections.abc import AsyncGenerator
from typing import Any

from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    File,
    Form,
    Header,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import JSONResponse
from fastapi.sse import EventSourceResponse, format_sse_event
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.api.schemas import (
    ConsultationStreamRequest,
    CreateRevisionRequest,
    LoginRequest,
    PatchRevisionRequest,
    PublishRevisionRequest,
    SubmitDecisionsRequest,
    VerifySourceRequest,
    WithdrawRevisionRequest,
)
from app.auth.service import (
    SESSION_COOKIE_NAME,
    AdminContext,
    authenticate_admin,
    clear_session_cookie,
    get_optional_admin,
    require_admin,
    require_admin_write,
    revoke_session,
    set_session_cookie,
    verify_origin,
)
from app.consult.service import register_consultation_attempt, stream_consultation
from app.consult.templates import MATTER_LABELS, get_available_regions
from app.core.clock import shanghai_today, utc_now
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.idempotency import check_idempotency, save_idempotency
from app.core.observability import bind_request_context
from app.core.security import make_etag, parse_if_match
from app.db.models import Job, Policy, Revision, Source
from app.db.session import get_db
from app.ingest.service import create_source_from_upload_or_url
from app.publication.service import (
    derive_business_effect,
    get_public_evidence_detail,
    get_public_policy_latest,
    get_public_revision_detail,
    list_public_policies,
    publish_revision,
    withdraw_revision,
)
from app.review.service import (
    create_revision,
    enqueue_analyze_revision,
    get_admin_revision_detail,
    patch_revision,
    submit_decisions,
)

router = APIRouter(prefix="/api/v1")

# Lightweight per-client consultation rate limiter
_consult_hits: dict[str, list[float]] = defaultdict(list)


def reset_consult_rate_limits() -> None:
    _consult_hits.clear()


def _check_consult_rate_limit(client_ip: str) -> None:
    settings = get_settings()
    now = time.monotonic()
    hits = [t for t in _consult_hits[client_ip] if now - t < 60.0]
    _consult_hits[client_ip] = hits
    if len(hits) >= settings.consult_rate_limit_per_min:
        raise AppError(
            status_code=429,
            code="RATE_LIMITED",
            message="咨询请求过于频繁，请稍后再试。",
            retryable=True,
        )
    hits.append(now)


def _require_if_match(if_match: str | None) -> int:
    parsed = parse_if_match(if_match)
    if parsed is None:
        raise AppError(
            status_code=412,
            code="IF_MATCH_REQUIRED",
            message="修改已存在修订必须通过 If-Match 携带最新版本号。",
        )
    return parsed


# ==================== HEALTH & META ====================


@router.get("/health/live")
async def health_live() -> dict[str, Any]:
    return {"status": "ok", "time": utc_now().isoformat()}


@router.get("/health/ready")
async def health_ready(db: AsyncSession = Depends(get_db)) -> dict[str, Any]:
    settings = get_settings()
    # Verify PostgreSQL + pgvector extension + cosine distance operator + migration table
    await db.execute(text("SELECT 1"))
    ext = (
        await db.execute(text("SELECT extname FROM pg_extension WHERE extname = 'vector'"))
    ).scalar_one_or_none()
    if ext != "vector":
        raise AppError(
            status_code=503,
            code="PGVECTOR_MISSING",
            message="pgvector 扩展未就绪。",
            retryable=True,
        )
    vec_dist = (
        await db.execute(text("SELECT '[1,0,0]'::vector <=> '[1,0,0]'::vector"))
    ).scalar_one()
    alembic_ver = (
        await db.execute(text("SELECT version_num FROM alembic_version LIMIT 1"))
    ).scalar_one_or_none()
    return {
        "status": "ready",
        "database": "ok",
        "pgvector": True,
        "cosine_probe": float(vec_dist),
        "migration_version": alembic_ver,
        "provider_mode": settings.provider_mode,
        "provider_degraded": settings.provider_mode == "stub",
    }


@router.get("/meta")
async def get_meta() -> dict[str, Any]:
    settings = get_settings()
    demo_mode = settings.effective_demo_mode
    return {
        "demo_mode": demo_mode,
        "demo_banner_text": settings.demo_banner_text if demo_mode else "",
        "provider_mode": settings.provider_mode,
        "as_of_date": shanghai_today().isoformat(),
        "regions": get_available_regions(demo_mode=demo_mode),
        "matters": [{"code": k, "label": v} for k, v in MATTER_LABELS.items()],
    }


# ==================== SESSION AUTH ====================


@router.post("/session")
async def login_session(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    verify_origin(request)
    client_ip = request.client.host if request.client else "unknown"
    user, session, raw_token = await authenticate_admin(
        db, login=body.login, password=body.password, client_ip=client_ip
    )
    set_session_cookie(response, raw_token)
    return {
        "authenticated": True,
        "user": {"id": str(user.id), "login": user.login, "role": user.role},
        "csrf_token": session.csrf_token,
        "expires_at": session.expires_at.isoformat(),
    }


@router.get("/session")
async def get_session_info(
    ctx: AdminContext | None = Depends(get_optional_admin),
) -> dict[str, Any]:
    if ctx is None:
        return {"authenticated": False, "user": None, "csrf_token": None}
    return {
        "authenticated": True,
        "user": {"id": str(ctx.user.id), "login": ctx.user.login, "role": ctx.user.role},
        "csrf_token": ctx.session.csrf_token,
        "expires_at": ctx.session.expires_at.isoformat(),
    }


@router.delete("/session")
async def logout_session(
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> dict[str, Any]:
    verify_origin(request)
    await revoke_session(db, session_cookie)
    clear_session_cookie(response)
    return {"authenticated": False}


# ==================== ADMIN: SOURCES & JOBS ====================


@router.get("/admin/sources")
async def list_admin_sources(
    _ctx: AdminContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    limit: int = Query(default=20, ge=1, le=50),
) -> dict[str, Any]:
    rows = (
        await db.execute(select(Source).order_by(Source.created_at.desc()).limit(limit))
    ).scalars().all()
    return {
        "items": [
            {
                "source_id": str(s.id),
                "title": s.title,
                "publisher": s.publisher,
                "origin_url": s.origin_url,
                "media_type": s.media_type,
                "region_code": s.region_code,
                "matter_code": s.matter_code,
                "verification": s.verification,
                "parser_status": s.parser_status,
                "sha256": s.sha256,
                "notes": s.notes,
                "fetched_at": s.fetched_at.isoformat(),
            }
            for s in rows
        ],
        "next_cursor": None,
    }


@router.post("/admin/sources")
async def create_admin_source(
    ctx: AdminContext = Depends(require_admin_write),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    url: str | None = Form(default=None),
    origin_url: str | None = Form(default=None),
    region_code: str = Form(...),
    matter_code: str = Form(...),
    publisher: str | None = Form(default=None),
    title: str | None = Form(default=None),
    file: UploadFile | None = File(default=None),
) -> JSONResponse:
    if (url is None and file is None) or (url is not None and file is not None):
        raise AppError(
            status_code=400,
            code="INVALID_SOURCE_INPUT",
            message="url 与 file 必须二选一提交。",
        )

    file_bytes: bytes | None = None
    filename: str | None = None
    declared_mime: str | None = None
    if file is not None:
        settings = get_settings()
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await file.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > settings.source_max_bytes:
                raise AppError(
                    status_code=413,
                    code="PAYLOAD_TOO_LARGE",
                    message="上传文件超过大小上限（10 MiB）。",
                )
            chunks.append(chunk)
        file_bytes = b"".join(chunks)
        filename = file.filename
        declared_mime = file.content_type

    resolved_origin = (origin_url or url or f"upload://{filename or 'file'}").strip()

    idem_payload = {
        "url": url,
        "origin_url": resolved_origin,
        "region_code": region_code,
        "matter_code": matter_code,
        "file_len": len(file_bytes) if file_bytes is not None else 0,
        "filename": filename,
    }
    idem_rec, body_hash = await check_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint="POST:/admin/sources",
        key=idempotency_key,
        body_payload=idem_payload,
    )
    if idem_rec is not None and idem_rec.response_body is not None:
        return JSONResponse(status_code=idem_rec.status_code, content=idem_rec.response_body)

    source, job, is_dup = await create_source_from_upload_or_url(
        db,
        origin_url=resolved_origin,
        region_code=region_code,
        matter_code=matter_code,
        publisher=publisher,
        title=title,
        file_bytes=file_bytes,
        declared_mime=declared_mime,
        filename=filename,
        fetch_url=url,
    )
    status_code = 200 if is_dup else 202
    resp_body = {
        "source_id": str(source.id),
        "job_id": str(job.id) if job else None,
        "duplicate": is_dup,
        "verification": source.verification,
        "parser_status": source.parser_status,
        "sha256": source.sha256,
    }
    await save_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint="POST:/admin/sources",
        key=idempotency_key,
        body_hash=body_hash,
        resource_id=str(source.id),
        status_code=status_code,
        response_body=resp_body,
    )
    await db.commit()
    return JSONResponse(status_code=status_code, content=resp_body)


@router.get("/admin/sources/{source_id}")
async def get_admin_source(
    source_id: uuid.UUID,
    _ctx: AdminContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    res = await db.execute(
        select(Source).options(selectinload(Source.segments)).where(Source.id == source_id)
    )
    src = res.scalar_one_or_none()
    if src is None:
        raise AppError(status_code=404, code="SOURCE_NOT_FOUND", message="来源快照不存在。")

    return {
        "source_id": str(src.id),
        "title": src.title,
        "publisher": src.publisher,
        "origin_url": src.origin_url,
        "media_type": src.media_type,
        "sha256": src.sha256,
        "region_code": src.region_code,
        "matter_code": src.matter_code,
        "verification": src.verification,
        "verified_by": str(src.verified_by) if src.verified_by else None,
        "verified_at": src.verified_at.isoformat() if src.verified_at else None,
        "parser_status": src.parser_status,
        "notes": src.notes,
        "fetched_at": src.fetched_at.isoformat(),
        "segments": [
            {
                "segment_id": str(seg.id),
                "ordinal": seg.ordinal,
                "page": seg.page,
                "section": seg.section,
                "paragraph": seg.paragraph,
                "text": seg.text,
            }
            for seg in src.segments
        ],
    }


@router.post("/admin/sources/{source_id}/verify")
async def verify_admin_source(
    source_id: uuid.UUID,
    body: VerifySourceRequest,
    ctx: AdminContext = Depends(require_admin_write),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    idem_rec, body_hash = await check_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/sources/{source_id}/verify",
        key=idempotency_key,
        body_payload=body.model_dump(mode="json"),
    )
    if idem_rec is not None and idem_rec.response_body is not None:
        return idem_rec.response_body

    res = await db.execute(
        select(Source).options(selectinload(Source.segments)).where(Source.id == source_id)
    )
    src = res.scalar_one_or_none()
    if src is None:
        raise AppError(status_code=404, code="SOURCE_NOT_FOUND", message="来源快照不存在。")

    if body.verified and (src.parser_status != "parsed" or not src.segments):
        raise AppError(
            status_code=409,
            code="SOURCE_NOT_PARSED",
            message="原文尚未成功解析出可读段落，无法核验通过。",
        )

    if body.publisher is not None:
        src.publisher = body.publisher
    if body.title is not None:
        src.title = body.title
    if body.origin_url is not None:
        src.origin_url = body.origin_url
    if body.notes is not None:
        src.notes = body.notes

    src.verification = "verified" if body.verified else "rejected"
    src.verified_by = ctx.user_id
    src.verified_at = utc_now()

    resp_body = {
        "source_id": str(src.id),
        "verification": src.verification,
        "verified_by": str(src.verified_by),
        "verified_at": src.verified_at.isoformat(),
        "segment_count": len(src.segments),
    }
    await save_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/sources/{source_id}/verify",
        key=idempotency_key,
        body_hash=body_hash,
        resource_id=str(src.id),
        status_code=200,
        response_body=resp_body,
    )
    await db.commit()
    return resp_body


@router.get("/admin/jobs/{job_id}")
async def get_admin_job(
    job_id: uuid.UUID,
    _ctx: AdminContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    job = await db.get(Job, job_id)
    if job is None:
        raise AppError(status_code=404, code="JOB_NOT_FOUND", message="任务不存在。")
    return {
        "job_id": str(job.id),
        "type": job.type,
        "status": job.state,
        "stage": job.stage,
        "attempt": job.attempt,
        "failed_branches": job.failed_branches or [],
        "reason": job.last_error,
        "retryable": job.state in ("partial", "failed"),
        "source_id": str(job.source_id) if job.source_id else None,
        "revision_id": str(job.revision_id) if job.revision_id else None,
        "updated_at": job.updated_at.isoformat(),
    }


@router.post("/admin/jobs/{job_id}/retry")
async def retry_admin_job(
    job_id: uuid.UUID,
    ctx: AdminContext = Depends(require_admin_write),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    idem_rec, body_hash = await check_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/jobs/{job_id}/retry",
        key=idempotency_key,
        body_payload={"job_id": str(job_id)},
    )
    if idem_rec is not None and idem_rec.response_body is not None:
        return idem_rec.response_body

    job = await db.get(Job, job_id)
    if job is None:
        raise AppError(status_code=404, code="JOB_NOT_FOUND", message="任务不存在。")
    if job.state not in ("partial", "failed"):
        raise AppError(status_code=409, code="JOB_NOT_RETRYABLE", message="当前任务状态不支持重试。")

    job.state = "queued"
    job.stage = "retry_queued"
    job.available_at = utc_now()
    job.lease_until = None
    job.lease_token = None
    if job.type == "analyze_revision" and job.revision_id is not None:
        rev = await db.get(Revision, job.revision_id)
        if rev and rev.state == "analysis_failed":
            rev.state = "analyzing"

    resp_body = {
        "job_id": str(job.id),
        "status": job.state,
        "stage": job.stage,
        "failed_branches": job.failed_branches or [],
        "retryable": False,
        "source_id": str(job.source_id) if job.source_id else None,
        "revision_id": str(job.revision_id) if job.revision_id else None,
    }
    await save_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/jobs/{job_id}/retry",
        key=idempotency_key,
        body_hash=body_hash,
        resource_id=str(job.id),
        status_code=200,
        response_body=resp_body,
    )
    await db.commit()
    return resp_body


# ==================== ADMIN: REVISIONS & REVIEW ====================


@router.post("/admin/revisions", status_code=201)
async def create_admin_revision(
    body: CreateRevisionRequest,
    response: Response,
    ctx: AdminContext = Depends(require_admin_write),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> JSONResponse:
    idem_rec, body_hash = await check_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint="POST:/admin/revisions",
        key=idempotency_key,
        body_payload=body.model_dump(mode="json"),
    )
    if idem_rec is not None and idem_rec.response_body is not None:
        etag = make_etag(int(idem_rec.response_body.get("lock_version", 1)))
        return JSONResponse(
            status_code=idem_rec.status_code,
            content=idem_rec.response_body,
            headers={"ETag": etag},
        )

    rev = await create_revision(
        db,
        source_ids=body.source_ids,
        policy_id=body.policy_id,
        title=body.title,
        issuer=body.issuer,
        doc_no=body.doc_no,
        region_code=body.region_code,
        matter_code=body.matter_code,
        previous_id=body.previous_id,
        issued_on=body.issued_on,
        valid_from=body.valid_from,
        valid_until_exclusive=body.valid_until_exclusive,
        date_notes=body.date_notes,
    )
    resp_body = {
        "revision_id": str(rev.id),
        "policy_id": str(rev.policy_id),
        "rev_no": rev.rev_no,
        "state": rev.state,
        "lock_version": rev.lock_version,
    }
    await save_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint="POST:/admin/revisions",
        key=idempotency_key,
        body_hash=body_hash,
        resource_id=str(rev.id),
        status_code=201,
        response_body=resp_body,
    )
    await db.commit()
    return JSONResponse(
        status_code=201,
        content=resp_body,
        headers={"ETag": make_etag(rev.lock_version)},
    )


@router.get("/admin/revisions")
async def list_admin_revisions(
    _ctx: AdminContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
    state: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> dict[str, Any]:
    stmt = (
        select(Revision, Policy)
        .join(Policy, Revision.policy_id == Policy.id)
        .order_by(Revision.updated_at.desc())
        .limit(limit)
    )
    if state:
        stmt = stmt.where(Revision.state == state)
    rows = (await db.execute(stmt)).all()
    today = shanghai_today()
    return {
        "items": [
            {
                "revision_id": str(rev.id),
                "policy_id": str(pol.id),
                "rev_no": rev.rev_no,
                "title": pol.title,
                "region_code": pol.region_code,
                "matter_code": pol.matter_code,
                "state": rev.state,
                "effect": derive_business_effect(rev, today),
                "lock_version": rev.lock_version,
                "valid_from": rev.valid_from.isoformat() if rev.valid_from else None,
                "updated_at": rev.updated_at.isoformat(),
            }
            for rev, pol in rows
        ],
        "next_cursor": None,
    }


@router.get("/admin/revisions/{revision_id}")
async def get_admin_revision(
    revision_id: uuid.UUID,
    response: Response,
    _ctx: AdminContext = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    detail = await get_admin_revision_detail(db, revision_id=revision_id)
    response.headers["ETag"] = make_etag(int(detail["lock_version"]))
    return detail


@router.patch("/admin/revisions/{revision_id}")
async def patch_admin_revision(
    revision_id: uuid.UUID,
    body: PatchRevisionRequest,
    response: Response,
    ctx: AdminContext = Depends(require_admin_write),
    db: AsyncSession = Depends(get_db),
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    expected_lock = _require_if_match(if_match)
    payload_dict = body.model_dump(exclude_unset=True)

    idem_rec, body_hash = await check_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"PATCH:/admin/revisions/{revision_id}",
        key=idempotency_key,
        body_payload={"if_match": expected_lock, "body": body.model_dump(mode="json", exclude_unset=True)},
    )
    if idem_rec is not None and idem_rec.response_body is not None:
        response.headers["ETag"] = make_etag(int(idem_rec.response_body["lock_version"]))
        return idem_rec.response_body

    rev, impact = await patch_revision(
        db,
        revision_id=revision_id,
        expected_lock_version=expected_lock,
        updates=payload_dict,
    )
    resp_body = {
        "revision_id": str(rev.id),
        "state": rev.state,
        "lock_version": rev.lock_version,
        **impact,
    }
    await save_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"PATCH:/admin/revisions/{revision_id}",
        key=idempotency_key,
        body_hash=body_hash,
        resource_id=str(rev.id),
        status_code=200,
        response_body=resp_body,
    )
    await db.commit()
    response.headers["ETag"] = make_etag(rev.lock_version)
    return resp_body


@router.post("/admin/revisions/{revision_id}/analyze", status_code=202)
async def analyze_admin_revision(
    revision_id: uuid.UUID,
    ctx: AdminContext = Depends(require_admin_write),
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    idem_rec, body_hash = await check_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/revisions/{revision_id}/analyze",
        key=idempotency_key,
        body_payload={"revision_id": str(revision_id)},
    )
    if idem_rec is not None and idem_rec.response_body is not None:
        return idem_rec.response_body

    rev, job = await enqueue_analyze_revision(db, revision_id=revision_id)
    resp_body = {
        "revision_id": str(rev.id),
        "job_id": str(job.id),
        "state": rev.state,
        "job_status": job.state,
    }
    await save_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/revisions/{revision_id}/analyze",
        key=idempotency_key,
        body_hash=body_hash,
        resource_id=str(job.id),
        status_code=202,
        response_body=resp_body,
    )
    await db.commit()
    return resp_body


@router.post("/admin/revisions/{revision_id}/decisions")
async def decide_admin_revision(
    revision_id: uuid.UUID,
    body: SubmitDecisionsRequest,
    response: Response,
    ctx: AdminContext = Depends(require_admin_write),
    db: AsyncSession = Depends(get_db),
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    expected_lock = _require_if_match(if_match)
    idem_rec, body_hash = await check_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/revisions/{revision_id}/decisions",
        key=idempotency_key,
        body_payload={"if_match": expected_lock, "body": body.model_dump(mode="json")},
    )
    if idem_rec is not None and idem_rec.response_body is not None:
        response.headers["ETag"] = make_etag(int(idem_rec.response_body["lock_version"]))
        return idem_rec.response_body

    rev, build_job = await submit_decisions(
        db,
        revision_id=revision_id,
        expected_lock_version=expected_lock,
        reviewer_id=ctx.user_id,
        items=[it.model_dump() for it in body.items],
        is_batch=body.is_batch,
        rule_group_hashes=body.rule_group_hashes,
    )
    resp_body = {
        "revision_id": str(rev.id),
        "state": rev.state,
        "lock_version": rev.lock_version,
        "build_job_id": str(build_job.id) if build_job else None,
    }
    await save_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/revisions/{revision_id}/decisions",
        key=idempotency_key,
        body_hash=body_hash,
        resource_id=str(rev.id),
        status_code=200,
        response_body=resp_body,
    )
    await db.commit()
    response.headers["ETag"] = make_etag(rev.lock_version)
    return resp_body


@router.post("/admin/revisions/{revision_id}/publish")
async def publish_admin_revision(
    revision_id: uuid.UUID,
    body: PublishRevisionRequest,
    response: Response,
    ctx: AdminContext = Depends(require_admin_write),
    db: AsyncSession = Depends(get_db),
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    expected_lock = _require_if_match(if_match)
    idem_rec, body_hash = await check_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/revisions/{revision_id}/publish",
        key=idempotency_key,
        body_payload={"if_match": expected_lock, "body": body.model_dump(mode="json")},
    )
    if idem_rec is not None and idem_rec.response_body is not None:
        response.headers["ETag"] = make_etag(int(idem_rec.response_body["lock_version"]))
        return idem_rec.response_body

    rev, event = await publish_revision(
        db,
        revision_id=revision_id,
        expected_lock_version=expected_lock,
        operator_id=ctx.user_id,
        confirm=body.confirm,
        replace_previous_id=body.replace_previous_id,
        reason=body.reason,
    )
    resp_body = {
        "revision_id": str(rev.id),
        "state": rev.state,
        "effect": derive_business_effect(rev),
        "lock_version": rev.lock_version,
        "audit_id": str(event.id),
    }
    await save_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/revisions/{revision_id}/publish",
        key=idempotency_key,
        body_hash=body_hash,
        resource_id=str(rev.id),
        status_code=200,
        response_body=resp_body,
    )
    await db.commit()
    response.headers["ETag"] = make_etag(rev.lock_version)
    return resp_body


@router.post("/admin/revisions/{revision_id}/withdraw")
async def withdraw_admin_revision(
    revision_id: uuid.UUID,
    body: WithdrawRevisionRequest,
    response: Response,
    ctx: AdminContext = Depends(require_admin_write),
    db: AsyncSession = Depends(get_db),
    if_match: str | None = Header(default=None, alias="If-Match"),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
) -> dict[str, Any]:
    expected_lock = _require_if_match(if_match)
    idem_rec, body_hash = await check_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/revisions/{revision_id}/withdraw",
        key=idempotency_key,
        body_payload={"if_match": expected_lock, "body": body.model_dump(mode="json")},
    )
    if idem_rec is not None and idem_rec.response_body is not None:
        response.headers["ETag"] = make_etag(int(idem_rec.response_body["lock_version"]))
        return idem_rec.response_body

    rev, event = await withdraw_revision(
        db,
        revision_id=revision_id,
        expected_lock_version=expected_lock,
        operator_id=ctx.user_id,
        reason=body.reason,
    )
    resp_body = {
        "revision_id": str(rev.id),
        "state": rev.state,
        "effect": derive_business_effect(rev),
        "lock_version": rev.lock_version,
        "audit_id": str(event.id),
    }
    await save_idempotency(
        db,
        principal=str(ctx.user_id),
        endpoint=f"POST:/admin/revisions/{revision_id}/withdraw",
        key=idempotency_key,
        body_hash=body_hash,
        resource_id=str(rev.id),
        status_code=200,
        response_body=resp_body,
    )
    await db.commit()
    response.headers["ETag"] = make_etag(rev.lock_version)
    return resp_body


# ==================== PUBLIC: POLICIES & EVIDENCE ====================


@router.get("/policies")
async def get_policies_list(
    db: AsyncSession = Depends(get_db),
    q: str | None = Query(default=None, max_length=200),
    region: str | None = Query(default=None, max_length=64),
    matter: str | None = Query(default=None, max_length=64),
    effect: str | None = Query(default=None, max_length=32),
    cursor: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=50),
) -> dict[str, Any]:
    _ = cursor
    items = await list_public_policies(
        db, q=q, region=region, matter=matter, effect=effect, limit=limit
    )
    return {"items": items, "next_cursor": None}


@router.get("/policies/{policy_id}")
async def get_policy_by_id(
    policy_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await get_public_policy_latest(db, policy_id=policy_id)


@router.get("/publications/{revision_id}")
async def get_publication_by_revision(
    revision_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await get_public_revision_detail(db, revision_id=revision_id)


@router.get("/publications/{revision_id}/evidence/{evidence_id}")
async def get_publication_evidence(
    revision_id: uuid.UUID,
    evidence_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    return await get_public_evidence_detail(
        db, revision_id=revision_id, evidence_id=evidence_id
    )


# ==================== PUBLIC: CONSULTATION SSE ====================


@router.post("/consultations/stream")
async def consult_stream(
    body: ConsultationStreamRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> EventSourceResponse:
    client_ip = request.client.host if request.client else "unknown"
    _check_consult_rate_limit(client_ip)

    # Atomic server-side dedup registration before retrieval or model invocation (Section 7.2.1)
    try:
        await register_consultation_attempt(db, body.request_id)
    except AppError:
        raise
    except Exception as exc:
        raise AppError(
            status_code=503,
            code="DEDUP_UNAVAILABLE",
            message="咨询去重登记服务暂不可用，请稍后重试。",
            retryable=True,
        ) from exc

    async def event_generator() -> AsyncGenerator[bytes, None]:
        with bind_request_context(str(body.request_id), with_trace=True):
            raw_gen = stream_consultation(
                db,
                request_id=body.request_id,
                turn=body.turn,
                region=body.region,
                subject=body.subject,
                question=body.question,
                facts_in=body.facts,
                asked_slots_in=body.asked_slots,
                reply=body.reply.model_dump() if body.reply else None,
            )
            async for raw_frame in raw_gen:
                if await request.is_disconnected():
                    break
                ev_id: str | None = None
                ev_name: str | None = None
                ev_data_str: str | None = None
                for line in raw_frame.strip().splitlines():
                    if line.startswith("id: "):
                        ev_id = line[4:]
                    elif line.startswith("event: "):
                        ev_name = line[7:]
                    elif line.startswith("data: "):
                        ev_data_str = line[6:]
                yield format_sse_event(data_str=ev_data_str, event=ev_name, id=ev_id)

    return EventSourceResponse(
        event_generator(),
        headers={
            "Content-Type": "text/event-stream; charset=utf-8",
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "X-Request-ID": str(body.request_id),
        },
    )
