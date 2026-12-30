from __future__ import annotations

import time
import uuid
from collections import defaultdict
from datetime import timedelta
from urllib.parse import urlparse

from fastapi import Cookie, Depends, Header, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.clock import utc_now
from app.core.config import get_settings
from app.core.errors import AppError
from app.core.security import (
    constant_time_equals,
    generate_token,
    hash_password,
    hash_token,
    verify_password,
)
from app.db.models import Session, User
from app.db.session import get_db

SESSION_COOKIE_NAME = "pt_session"

# In-memory login failure tracker (per client IP + login)
_login_failures: dict[str, list[float]] = defaultdict(list)


def reset_login_rate_limits() -> None:
    _login_failures.clear()


def _check_login_rate_limit(key: str) -> None:
    settings = get_settings()
    now_mono = time.monotonic()
    window = settings.login_fail_window_minutes * 60.0
    attempts = [ts for ts in _login_failures[key] if now_mono - ts < window]
    _login_failures[key] = attempts
    if len(attempts) >= settings.login_fail_limit:
        raise AppError(
            status_code=429,
            code="LOGIN_RATE_LIMITED",
            message="登录失败次数过多，请稍后再试。",
            retryable=True,
        )


def _record_login_failure(key: str) -> None:
    _login_failures[key].append(time.monotonic())


async def create_or_update_admin(db: AsyncSession, login: str, password: str) -> User:
    result = await db.execute(select(User).where(User.login == login))
    user = result.scalar_one_or_none()
    if user is None:
        user = User(login=login, role="admin", password_hash=hash_password(password))
        db.add(user)
    else:
        user.password_hash = hash_password(password)
        user.role = "admin"
    await db.commit()
    await db.refresh(user)
    return user


async def authenticate_admin(
    db: AsyncSession,
    *,
    login: str,
    password: str,
    client_ip: str,
) -> tuple[User, Session, str]:
    rate_key = f"{client_ip}:{login}"
    _check_login_rate_limit(rate_key)

    result = await db.execute(select(User).where(User.login == login))
    user = result.scalar_one_or_none()
    if user is None or not verify_password(user.password_hash, password):
        _record_login_failure(rate_key)
        raise AppError(
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="账号或密码错误。",
            retryable=False,
        )

    _login_failures.pop(rate_key, None)

    settings = get_settings()
    now = utc_now()
    raw_token = generate_token(32)
    csrf_token = generate_token(24)
    session = Session(
        token_hash=hash_token(raw_token),
        user_id=user.id,
        csrf_token=csrf_token,
        expires_at=now + timedelta(minutes=settings.session_idle_minutes),
        last_seen_at=now,
    )
    db.add(session)
    await db.commit()
    await db.refresh(session)
    return user, session, raw_token


def set_session_cookie(response: Response, raw_token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
        max_age=settings.session_idle_minutes * 60,
    )


def clear_session_cookie(response: Response) -> None:
    settings = get_settings()
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        httponly=True,
        secure=settings.cookie_secure,
        samesite="lax",
        path="/",
    )


async def revoke_session(db: AsyncSession, raw_token: str | None) -> None:
    if not raw_token:
        return
    token_hash = hash_token(raw_token)
    result = await db.execute(select(Session).where(Session.token_hash == token_hash))
    sess = result.scalar_one_or_none()
    if sess is not None and sess.revoked_at is None:
        sess.revoked_at = utc_now()
        await db.commit()


def verify_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    if not origin:
        return
    settings = get_settings()
    allowed_origins = {
        settings.public_origin.rstrip("/"),
        f"{request.url.scheme}://{request.headers.get('host', '')}".rstrip("/"),
    }
    parsed_origin = urlparse(origin)
    normalized = f"{parsed_origin.scheme}://{parsed_origin.netloc}"
    if normalized not in allowed_origins:
        raise AppError(
            status_code=403,
            code="ORIGIN_MISMATCH",
            message="请求来源不受信任。",
            retryable=False,
        )


class AdminContext:
    def __init__(self, user: User, session: Session) -> None:
        self.user = user
        self.session = session

    @property
    def user_id(self) -> uuid.UUID:
        return self.user.id


async def get_optional_admin(
    db: AsyncSession = Depends(get_db),
    session_cookie: str | None = Cookie(default=None, alias=SESSION_COOKIE_NAME),
) -> AdminContext | None:
    if not session_cookie:
        return None
    token_hash = hash_token(session_cookie)
    result = await db.execute(
        select(Session, User)
        .join(User, Session.user_id == User.id)
        .where(Session.token_hash == token_hash)
    )
    row = result.first()
    if row is None:
        return None
    sess, user = row
    now = utc_now()
    if sess.revoked_at is not None or sess.expires_at <= now:
        return None

    settings = get_settings()
    sess.last_seen_at = now
    sess.expires_at = now + timedelta(minutes=settings.session_idle_minutes)
    await db.commit()
    return AdminContext(user=user, session=sess)


async def require_admin(
    ctx: AdminContext | None = Depends(get_optional_admin),
) -> AdminContext:
    if ctx is None:
        raise AppError(
            status_code=401,
            code="UNAUTHORIZED",
            message="需要管理员登录。",
            retryable=False,
        )
    if ctx.user.role != "admin":
        raise AppError(
            status_code=403,
            code="FORBIDDEN",
            message="权限不足。",
            retryable=False,
        )
    return ctx


async def require_admin_write(
    request: Request,
    ctx: AdminContext = Depends(require_admin),
    x_csrf_token: str | None = Header(default=None, alias="X-CSRF-Token"),
) -> AdminContext:
    verify_origin(request)
    if not x_csrf_token or not constant_time_equals(x_csrf_token, ctx.session.csrf_token):
        raise AppError(
            status_code=403,
            code="CSRF_INVALID",
            message="CSRF 校验失败，请刷新会话后重试。",
            retryable=False,
        )
    return ctx
