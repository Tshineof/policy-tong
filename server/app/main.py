from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api.router import router as api_router
from app.core.config import get_settings
from app.core.errors import AppError, error_response, get_request_id
from app.core.observability import bind_request_context, log_event

logger = logging.getLogger("policy_tong.api")


def create_app() -> FastAPI:
    settings = get_settings()
    if settings.app_env.lower() == "production":
        settings.validate_runtime_config()
    app = FastAPI(
        title="政策通 API",
        version="0.1.0",
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.public_origin, "http://127.0.0.1:5173", "http://localhost:5173"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["ETag", "X-Request-ID"],
    )

    @app.middleware("http")
    async def request_id_middleware(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        req_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())
        request.state.request_id = req_id
        t0 = time.perf_counter()
        with bind_request_context(req_id, with_trace=True):
            response = await call_next(request)
            if "X-Request-ID" not in response.headers:
                response.headers["X-Request-ID"] = req_id
            log_event(
                logger,
                "http_request_completed",
                method=request.method,
                path=request.url.path,
                status_code=response.status_code,
                latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            )
            return response

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        return error_response(
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            request_id=get_request_id(request),
            retryable=exc.retryable,
            fields=exc.fields,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return error_response(
            status_code=422,
            code="VALIDATION_ERROR",
            message="请求参数校验失败。",
            request_id=get_request_id(request),
            retryable=False,
            fields={"errors": exc.errors()},
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request, exc: StarletteHTTPException
    ) -> JSONResponse:
        return error_response(
            status_code=exc.status_code,
            code=f"HTTP_{exc.status_code}",
            message=str(exc.detail),
            request_id=get_request_id(request),
            retryable=exc.status_code >= 500,
        )

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error request_id=%s: %s", get_request_id(request), exc)
        return error_response(
            status_code=500,
            code="INTERNAL_ERROR",
            message="服务端发生未知错误，请稍后重试。",
            request_id=get_request_id(request),
            retryable=True,
        )

    app.include_router(api_router)
    return app


app = create_app()
