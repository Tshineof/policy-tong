from __future__ import annotations

from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utc_now
from app.core.errors import AppError
from app.core.security import canonical_hash
from app.db.models import IdempotencyRecord


async def check_idempotency(
    db: AsyncSession,
    *,
    principal: str,
    endpoint: str,
    key: str | None,
    body_payload: Any,
) -> tuple[IdempotencyRecord | None, str]:
    body_hash = canonical_hash(body_payload)
    if not key:
        return None, body_hash

    result = await db.execute(
        select(IdempotencyRecord).where(
            IdempotencyRecord.principal == principal,
            IdempotencyRecord.endpoint == endpoint,
            IdempotencyRecord.key == key,
        )
    )
    existing = result.scalar_one_or_none()
    if existing is None:
        return None, body_hash

    if existing.expires_at <= utc_now():
        await db.delete(existing)
        await db.flush()
        return None, body_hash

    if existing.body_hash != body_hash:
        raise AppError(
            status_code=409,
            code="IDEMPOTENCY_CONFLICT",
            message="相同幂等键提交了不同的请求内容。",
            retryable=False,
        )
    return existing, body_hash


async def save_idempotency(
    db: AsyncSession,
    *,
    principal: str,
    endpoint: str,
    key: str | None,
    body_hash: str,
    resource_id: str,
    status_code: int,
    response_body: dict[str, Any],
) -> None:
    if not key:
        return
    record = IdempotencyRecord(
        principal=principal,
        endpoint=endpoint,
        key=key,
        body_hash=body_hash,
        resource_id=resource_id,
        status_code=status_code,
        response_body=response_body,
        expires_at=utc_now() + timedelta(hours=24),
    )
    db.add(record)
