from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field


class QuoteRef(BaseModel):
    segment_id: str
    quote: str


class ExtractedClaimDraft(BaseModel):
    slot: Literal[
        "eligibility",
        "requirement",
        "exception",
        "exclusion",
        "window",
        "limit",
        "material",
        "channel",
        "step",
    ]
    subject: str = "applicant"
    scope: str = ""
    statement: str
    direct_or_inferred: Literal["direct", "inferred", "gap"] = "direct"
    quotes: list[QuoteRef] = Field(default_factory=list)
    missing: str | None = None
    counterexample: str | None = None
    inference_premise: str | None = None
    group_id: str = "general"
    critical: bool = True


class ExtractionOutput(BaseModel):
    summary: str
    claims: list[ExtractedClaimDraft] = Field(default_factory=list)


class CrossReviewItemVerdict(BaseModel):
    claim_key: str
    verdict: Literal["supported", "incomplete", "contradicted", "insufficient"]
    reason_summary: str
    quotes: list[QuoteRef] = Field(default_factory=list)
    missing_slots: list[str] = Field(default_factory=list)


class CrossReviewOutput(BaseModel):
    verdicts: list[CrossReviewItemVerdict] = Field(default_factory=list)


@dataclass
class ProviderCallMeta:
    model_id: str
    reported_version: str
    prompt_version: str
    latency_ms: int
    usage: dict[str, Any] = field(default_factory=dict)
    retries: int = 0


@dataclass
class RerankResultItem:
    index: int
    score: float


class ProviderTransientError(Exception):
    def __init__(self, code: str, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.retry_after = retry_after


class ProviderFatalError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class ReviewModelProvider(Protocol):
    model_id: str
    prompt_version: str

    async def extract_claims(
        self,
        *,
        region_code: str,
        matter_code: str,
        title: str,
        segments: list[dict[str, Any]],
    ) -> tuple[ExtractionOutput, ProviderCallMeta]: ...

    async def cross_review(
        self,
        *,
        region_code: str,
        matter_code: str,
        segments: list[dict[str, Any]],
        checklist: list[dict[str, Any]],
    ) -> tuple[CrossReviewOutput, ProviderCallMeta]: ...


class EmbeddingProvider(Protocol):
    model_id: str
    version: str
    dimensions: int

    async def embed_texts(self, texts: list[str]) -> list[list[float]]: ...


class RerankProvider(Protocol):
    model_id: str

    async def rerank(
        self, query: str, documents: list[str], top_n: int | None = None
    ) -> list[RerankResultItem]: ...


class ConsultModelProvider(Protocol):
    model_id: str

    async def parse_intent_and_facts(
        self,
        *,
        question: str,
        reply_text: str | None,
        known_facts: dict[str, Any],
    ) -> dict[str, Any]: ...

    async def compose_summary(
        self,
        *,
        question: str,
        kind: str,
        facts: list[dict[str, Any]],
        missing: list[str],
        default_summary: str,
    ) -> str: ...
