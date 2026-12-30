from __future__ import annotations

import hashlib
import logging
import math
import re
import time
from typing import Any

import jieba

from app.core.observability import ModelCallMetric, get_current_trace, log_event
from app.providers.base import (
    CrossReviewItemVerdict,
    CrossReviewOutput,
    ExtractedClaimDraft,
    ExtractionOutput,
    ProviderCallMeta,
    QuoteRef,
    RerankResultItem,
)

logger = logging.getLogger("policy_tong.providers.stub")


def _record_stub_call(
    *,
    operation: str,
    model_id: str,
    latency_ms: int,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> None:
    metric = ModelCallMetric(
        provider="stub",
        operation=operation,
        model_id=model_id,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        cost_cny=0.0,
        retries=0,
        breaker_state="closed",
        status="ok",
    )
    trace = get_current_trace()
    if trace is not None:
        trace.record_model_call(metric)
    log_event(
        logger,
        "model_call_completed",
        level=logging.DEBUG,
        provider="stub",
        operation=operation,
        model_id=model_id,
        latency_ms=latency_ms,
        total_tokens=prompt_tokens + completion_tokens,
        estimated_cost_cny=0.0,
        retries=0,
        breaker_state="closed",
        status="ok",
    )

# Domain concept clusters for deterministic local semantic embedding & rerank.
# Allows offline semantic recall tests (e.g., "爱人" <-> "配偶", "物管费" <-> "物业费")
# without hardcoding any question answers.
CONCEPT_CLUSTERS: list[tuple[str, tuple[str, ...]]] = [
    ("property_fee", ("物业费", "物管费", "物业管理费", "物业")),
    ("rent_extract", ("租房", "房租", "租金", "租赁", "月租金")),
    ("ownership", ("家庭", "名下", "自有", "自住", "住房", "房产", "房子", "权属", "产权")),
    ("spouse", ("配偶", "爱人", "妻子", "丈夫", "夫妻", "两口子", "另一半")),
    ("loan", ("专项贷款", "贷款", "未结清", "结清", "还贷", "房贷")),
    ("balance", ("余额", "三期", "3期", "两期", "2期", "偿还", "期数", "够还")),
    ("frequency", ("每年", "一次", "套数", "一套", "两套", "每户", "今年", "办过")),
    ("channel", ("入口", "办理", "渠道", "在哪办", "怎么", "演示入口", "网上")),
    ("region_a", ("甲区", "test_a")),
    ("region_b", ("乙区", "test_b")),
    ("region_c", ("丙区", "test_c")),
    ("hainan", ("海南", "海口", "三亚", "460000")),
    ("exception", ("也可", "除外", "不得", "仅限", "仅受理", "仅选择", "但是")),
]


def _normalize_vec(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0 or not math.isfinite(norm):
        vec[0] = 1.0
        return vec
    return [v / norm for v in vec]


def deterministic_embedding(text: str, dim: int = 1024) -> list[float]:
    """Deterministic 1024-dim semantic + lexical hashing vector for offline dev/tests."""
    vec = [0.0] * dim
    lowered = text.lower()

    # Reserve first 64 dims for domain concept clusters so genuine semantic paraphrases match
    for idx, (_name, terms) in enumerate(CONCEPT_CLUSTERS):
        hits = sum(1 for t in terms if t in lowered)
        if hits > 0:
            vec[idx] += 2.5 + 0.5 * min(hits, 4)

    # Distribute token & character bigram hashes across remaining dims
    tokens = [tok.strip() for tok in jieba.lcut(lowered) if tok.strip()]
    bigrams = [lowered[i : i + 2] for i in range(max(0, len(lowered) - 1))]
    features = tokens + bigrams
    span = dim - 64
    for feat in features:
        digest = hashlib.sha256(feat.encode("utf-8")).digest()
        bucket = 64 + (int.from_bytes(digest[:4], "big") % span)
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * 0.4

    return _normalize_vec(vec)


class StubEmbeddingProvider:
    def __init__(self, model_id: str = "text-embedding-v4", dimensions: int = 1024) -> None:
        self.model_id = model_id
        self.version = "stub-v1"
        self.dimensions = dimensions
        self.call_count = 0

    async def embed_texts(self, texts: list[str]) -> list[list[float]]:
        t0 = time.perf_counter()
        self.call_count += 1
        vecs = [deterministic_embedding(t, self.dimensions) for t in texts]
        _record_stub_call(
            operation="embed_texts",
            model_id=self.model_id,
            latency_ms=max(1, int((time.perf_counter() - t0) * 1000)),
            prompt_tokens=sum(max(1, len(t) // 2) for t in texts),
        )
        return vecs


class StubRerankProvider:
    def __init__(self, model_id: str = "qwen3-rerank") -> None:
        self.model_id = model_id
        self.call_count = 0

    async def rerank(
        self, query: str, documents: list[str], top_n: int | None = None
    ) -> list[RerankResultItem]:
        t0 = time.perf_counter()
        self.call_count += 1
        q_vec = deterministic_embedding(query, 1024)
        q_toks = {t.strip().lower() for t in jieba.lcut(query) if len(t.strip()) >= 2}
        scored: list[RerankResultItem] = []
        for idx, doc in enumerate(documents):
            d_vec = deterministic_embedding(doc, 1024)
            cosine = sum(a * b for a, b in zip(q_vec, d_vec, strict=True))
            if q_toks:
                d_toks = {t.strip().lower() for t in jieba.lcut(doc) if len(t.strip()) >= 2}
                lexical_cov = len(q_toks & d_toks) / len(q_toks)
            else:
                lexical_cov = 0.0
            blended = 0.72 * float(cosine) + 0.28 * lexical_cov
            scored.append(RerankResultItem(index=idx, score=round(blended, 6)))
        scored.sort(key=lambda item: (-item.score, item.index))
        _record_stub_call(
            operation="rerank",
            model_id=self.model_id,
            latency_ms=max(1, int((time.perf_counter() - t0) * 1000)),
            prompt_tokens=max(1, len(query) // 2) + sum(max(1, len(d) // 2) for d in documents),
        )
        if top_n is not None:
            return scored[:top_n]
        return scored


def _extract_claims_from_segments(
    *,
    region_code: str,
    matter_code: str,
    segments: list[dict[str, Any]],
) -> ExtractionOutput:
    """Rule-based deterministic extractor over verified segment text (no hardcoded answers)."""
    claims: list[ExtractedClaimDraft] = []
    summary_parts: list[str] = []

    for seg in segments:
        seg_id = str(seg["id"])
        text = str(seg["text"]).strip()
        if not text:
            continue

        # Split sentences by Chinese period while preserving exact quotes
        sentences = [s.strip() for s in re.split(r"(?<=。)", text) if s.strip()]
        if not sentences:
            sentences = [text]

        # Classify segment sentences into structured policy slots
        # Check loan before ownership because loan text may mention "家庭余额"
        if any(k in text for k in ("贷款", "结清", "余额", "偿还")):
            if len(sentences) >= 2 and any(k in sentences[1] for k in ("余额", "也可", "除外")):
                claims.append(
                    ExtractedClaimDraft(
                        slot="requirement",
                        subject="applicant_household",
                        scope=f"{region_code}:{matter_code}",
                        statement=sentences[0],
                        direct_or_inferred="direct",
                        quotes=[QuoteRef(segment_id=seg_id, quote=sentences[0])],
                        group_id="loan",
                        critical=True,
                    )
                )
                claims.append(
                    ExtractedClaimDraft(
                        slot="exception",
                        subject="applicant_household",
                        scope=f"{region_code}:{matter_code}",
                        statement=sentences[1],
                        direct_or_inferred="direct",
                        quotes=[QuoteRef(segment_id=seg_id, quote=sentences[1])],
                        group_id="loan",
                        critical=True,
                    )
                )
            else:
                claims.append(
                    ExtractedClaimDraft(
                        slot="requirement",
                        subject="applicant_household",
                        scope=f"{region_code}:{matter_code}",
                        statement=text,
                        direct_or_inferred="direct",
                        quotes=[QuoteRef(segment_id=seg_id, quote=text)],
                        group_id="loan",
                        critical=True,
                    )
                )
            summary_parts.append("涉及专项贷款及提取后余额限制")
        elif any(k in text for k in ("名下", "自有", "自住", "配偶", "仅受理")):
            claims.append(
                ExtractedClaimDraft(
                    slot="requirement",
                    subject="applicant_household",
                    scope=f"{region_code}:{matter_code}",
                    statement=text,
                    direct_or_inferred="direct",
                    quotes=[QuoteRef(segment_id=seg_id, quote=text)],
                    group_id="ownership",
                    critical=True,
                )
            )
            summary_parts.append("须为规定范围内的家庭名下自住住房")
        elif any(k in text for k in ("每年", "一次", "一套", "每户")):
            claims.append(
                ExtractedClaimDraft(
                    slot="limit",
                    subject="applicant_household",
                    scope=f"{region_code}:{matter_code}",
                    statement=text,
                    direct_or_inferred="direct",
                    quotes=[QuoteRef(segment_id=seg_id, quote=text)],
                    group_id="frequency",
                    critical=True,
                )
            )
            summary_parts.append("有频次与住房套数限制")
        elif any(k in text for k in ("入口", "办理", "渠道")):
            claims.append(
                ExtractedClaimDraft(
                    slot="channel",
                    subject="applicant",
                    scope=f"{region_code}:{matter_code}",
                    statement=text,
                    direct_or_inferred="direct",
                    quotes=[QuoteRef(segment_id=seg_id, quote=text)],
                    group_id="channel",
                    critical=True,
                )
            )
            summary_parts.append("明确了办理入口")
        elif any(k in text for k in ("租金", "租房", "房租")):
            claims.append(
                ExtractedClaimDraft(
                    slot="eligibility",
                    subject="applicant",
                    scope=f"{region_code}:{matter_code}",
                    statement=text,
                    direct_or_inferred="direct",
                    quotes=[QuoteRef(segment_id=seg_id, quote=text)],
                    group_id="rent_scope",
                    critical=True,
                )
            )
            summary_parts.append("按月租金申请且仅说明租金事项")
        else:
            claims.append(
                ExtractedClaimDraft(
                    slot="requirement",
                    subject="applicant",
                    scope=f"{region_code}:{matter_code}",
                    statement=text,
                    direct_or_inferred="direct",
                    quotes=[QuoteRef(segment_id=seg_id, quote=text)],
                    group_id=f"seg_{seg.get('ordinal', 0)}",
                    critical=True,
                )
            )

    summary = "；".join(dict.fromkeys(summary_parts)) + "。" if summary_parts else "已提取原文核心条款。"
    return ExtractionOutput(summary=summary, claims=claims)


class StubReviewModelProvider:
    def __init__(self, *, model_id: str, branch: str, prompt_version: str = "review-v1") -> None:
        self.model_id = model_id
        self.branch = branch
        self.prompt_version = prompt_version
        self.call_count = 0

    async def extract_claims(
        self,
        *,
        region_code: str,
        matter_code: str,
        title: str,
        segments: list[dict[str, Any]],
    ) -> tuple[ExtractionOutput, ProviderCallMeta]:
        t0 = time.perf_counter()
        self.call_count += 1
        out = _extract_claims_from_segments(
            region_code=region_code, matter_code=matter_code, segments=segments
        )
        meta = ProviderCallMeta(
            model_id=self.model_id,
            reported_version=f"{self.model_id}-stub",
            prompt_version=self.prompt_version,
            latency_ms=max(1, int((time.perf_counter() - t0) * 1000)),
            usage={"prompt_tokens": 200, "completion_tokens": 120},
        )
        _record_stub_call(
            operation="extract_claims",
            model_id=self.model_id,
            latency_ms=meta.latency_ms,
            prompt_tokens=200,
            completion_tokens=120,
        )
        return out, meta

    async def cross_review(
        self,
        *,
        region_code: str,
        matter_code: str,
        segments: list[dict[str, Any]],
        checklist: list[dict[str, Any]],
    ) -> tuple[CrossReviewOutput, ProviderCallMeta]:
        t0 = time.perf_counter()
        self.call_count += 1
        seg_texts = {str(s["id"]): str(s["text"]) for s in segments}
        full_text = "\n".join(seg_texts.values())

        verdicts: list[CrossReviewItemVerdict] = []
        for item in checklist:
            claim_key = str(item["claim_key"])
            stmt = str(item.get("statement", ""))
            quotes_raw = item.get("quotes", [])
            quotes = [QuoteRef(segment_id=str(q["segment_id"]), quote=str(q["quote"])) for q in quotes_raw]

            # Detect direct contradiction in source text
            if ("不得" in stmt and "可以" in full_text) or ("不允许" in stmt and "可以申请" in full_text):
                verdicts.append(
                    CrossReviewItemVerdict(
                        claim_key=claim_key,
                        verdict="contradicted",
                        reason_summary="原文中存在与该条款相反的表述，需人工核实冲突。",
                        quotes=quotes,
                    )
                )
            elif not quotes:
                verdicts.append(
                    CrossReviewItemVerdict(
                        claim_key=claim_key,
                        verdict="insufficient",
                        reason_summary="未提供可定位原文引文。",
                        quotes=[],
                        missing_slots=["evidence"],
                    )
                )
            else:
                verdicts.append(
                    CrossReviewItemVerdict(
                        claim_key=claim_key,
                        verdict="supported",
                        reason_summary="引文与原文段落一致，结论未超出引文边界。",
                        quotes=quotes,
                    )
                )
        meta = ProviderCallMeta(
            model_id=self.model_id,
            reported_version=f"{self.model_id}-stub",
            prompt_version=self.prompt_version,
            latency_ms=max(1, int((time.perf_counter() - t0) * 1000)),
            usage={"prompt_tokens": 260, "completion_tokens": 90},
        )
        return CrossReviewOutput(verdicts=verdicts), meta


class StubConsultModelProvider:
    def __init__(self, model_id: str = "deepseek-chat") -> None:
        self.model_id = model_id
        self.call_count = 0

    async def parse_intent_and_facts(
        self,
        *,
        question: str,
        reply_text: str | None,
        known_facts: dict[str, Any],
    ) -> dict[str, Any]:
        self.call_count += 1
        return {"intent_hint": None, "extracted_facts": {}}

    async def compose_summary(
        self,
        *,
        question: str,
        kind: str,
        facts: list[dict[str, Any]],
        missing: list[str],
        default_summary: str,
    ) -> str:
        t0 = time.perf_counter()
        self.call_count += 1
        _record_stub_call(
            operation="compose_summary",
            model_id=self.model_id,
            latency_ms=max(1, int((time.perf_counter() - t0) * 1000)),
            prompt_tokens=max(1, len(question) // 2),
            completion_tokens=max(1, len(default_summary) // 2),
        )
        return default_summary
