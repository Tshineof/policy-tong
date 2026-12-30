"""Lightweight structured observability, request_id tracing, cost tracking, and PII/secret redaction."""
from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

_request_id_var: contextvars.ContextVar[str] = contextvars.ContextVar("request_id", default="-")
_trace_var: contextvars.ContextVar[RequestTraceAccumulator | None] = contextvars.ContextVar(
    "request_trace", default=None
)

# Keys whose raw values must NEVER appear in logs (user text, credentials, tokens, cookies)
_REDACTED_KEYS = frozenset(
    {
        "question",
        "query",
        "reply",
        "reply_text",
        "user_text",
        "raw_text",
        "password",
        "password_hash",
        "secret",
        "session_secret",
        "api_key",
        "deepseek_api_key",
        "dashscope_api_key",
        "authorization",
        "cookie",
        "set-cookie",
        "csrf_token",
        "raw_token",
        "pt_session",
    }
)

_ID_NUMBER_RE = re.compile(
    r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx](?!\d)"
)
_BANK_CARD_RE = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_BEARER_RE = re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]{8,}")
_API_KEY_RE = re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b")

# Reference public unit prices in CNY per 1M tokens (used solely for local spend observability)
_MODEL_PRICING_CNY_PER_1M: dict[str, tuple[float, float]] = {
    "deepseek-chat": (2.0, 8.0),
    "qwen-plus": (0.8, 2.0),
    "text-embedding-v4": (0.5, 0.0),
    "qwen3-rerank": (0.5, 0.0),
}


def estimate_cost_cny(
    model_id: str,
    prompt_tokens: int,
    completion_tokens: int,
    *,
    is_stub: bool = False,
) -> float:
    if is_stub:
        return 0.0
    in_price, out_price = _MODEL_PRICING_CNY_PER_1M.get(model_id, (1.0, 2.0))
    cost = (max(0, prompt_tokens) * in_price + max(0, completion_tokens) * out_price) / 1_000_000.0
    return round(cost, 6)


def safe_text_fingerprint(text: str | None) -> dict[str, Any]:
    """Return length + short SHA-256 prefix so logs can correlate queries without storing plaintext."""
    if not text:
        return {"len": 0, "sha256_prefix": None}
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return {"len": len(text), "sha256_prefix": digest}


def redact_text(value: str) -> str:
    """Redact Chinese ID numbers, bank cards, phone numbers, emails, bearer tokens, and API keys."""
    out = _BEARER_RE.sub("Bearer [REDACTED_SECRET]", value)
    out = _API_KEY_RE.sub("[REDACTED_SECRET]", out)
    out = _ID_NUMBER_RE.sub("[REDACTED_ID]", out)
    out = _BANK_CARD_RE.sub("[REDACTED_CARD]", out)
    out = _PHONE_RE.sub("[REDACTED_PHONE]", out)
    out = _EMAIL_RE.sub("[REDACTED_EMAIL]", out)
    return out


def sanitize_log_value(key: str | None, value: Any) -> Any:
    if key is not None and key.lower() in _REDACTED_KEYS:
        return "[REDACTED]"
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, dict):
        return {str(k): sanitize_log_value(str(k), v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_log_value(None, v) for v in value]
    return value


def sanitize_log_payload(payload: dict[str, Any]) -> dict[str, Any]:
    return {str(k): sanitize_log_value(str(k), v) for k, v in payload.items()}


@dataclass
class ModelCallMetric:
    provider: str
    operation: str
    model_id: str
    latency_ms: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cost_cny: float = 0.0
    retries: int = 0
    breaker_state: str = "closed"
    status: str = "ok"
    degraded_reason: str | None = None


@dataclass
class RequestTraceAccumulator:
    request_id: str
    retrieval_stages: dict[str, Any] = field(default_factory=dict)
    model_calls: list[ModelCallMetric] = field(default_factory=list)
    degraded_reasons: list[str] = field(default_factory=list)

    def record_model_call(self, metric: ModelCallMetric) -> None:
        self.model_calls.append(metric)
        if metric.degraded_reason and metric.degraded_reason not in self.degraded_reasons:
            self.degraded_reasons.append(metric.degraded_reason)

    def record_retrieval(
        self,
        *,
        bm25_ms: int,
        dense_ms: int,
        rrf_ms: int,
        rerank_ms: int,
        expand_ms: int,
        degraded: list[str],
    ) -> None:
        self.retrieval_stages = {
            "bm25_ms": bm25_ms,
            "dense_ms": dense_ms,
            "rrf_ms": rrf_ms,
            "rerank_ms": rerank_ms,
            "expand_ms": expand_ms,
        }
        for reason in degraded:
            if reason not in self.degraded_reasons:
                self.degraded_reasons.append(reason)

    def summary(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "retrieval_stages": dict(self.retrieval_stages),
            "model_call_count": len(self.model_calls),
            "prompt_tokens": sum(c.prompt_tokens for c in self.model_calls),
            "completion_tokens": sum(c.completion_tokens for c in self.model_calls),
            "total_tokens": sum(c.total_tokens for c in self.model_calls),
            "estimated_cost_cny": round(sum(c.cost_cny for c in self.model_calls), 6),
            "total_retries": sum(c.retries for c in self.model_calls),
            "degraded_reasons": list(self.degraded_reasons),
        }


def get_current_request_id() -> str:
    return _request_id_var.get()


def get_current_trace() -> RequestTraceAccumulator | None:
    return _trace_var.get()


@contextmanager
def bind_request_context(request_id: str, *, with_trace: bool = False) -> Any:
    tok_id = _request_id_var.set(request_id)
    tok_tr = _trace_var.set(RequestTraceAccumulator(request_id=request_id) if with_trace else None)
    try:
        yield _trace_var.get()
    finally:
        _request_id_var.reset(tok_id)
        _trace_var.reset(tok_tr)


def log_event(
    logger: logging.Logger,
    event: str,
    *,
    level: int = logging.INFO,
    **fields: Any,
) -> dict[str, Any]:
    """Emit a single-line redacted JSON structured log carrying request_id."""
    record: dict[str, Any] = {
        "ts": datetime.now(UTC).isoformat(),
        "level": logging.getLevelName(level),
        "logger": logger.name,
        "request_id": get_current_request_id(),
        "event": event,
        **sanitize_log_payload(fields),
    }
    logger.log(level, json.dumps(record, ensure_ascii=False, separators=(",", ":")))
    return record
