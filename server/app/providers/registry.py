from __future__ import annotations

from dataclasses import dataclass

from app.core.config import get_settings
from app.providers.base import (
    ConsultModelProvider,
    EmbeddingProvider,
    RerankProvider,
    ReviewModelProvider,
)
from app.providers.real import (
    DashScopeEmbeddingProvider,
    DashScopeRerankProvider,
    OpenAICompatReviewProvider,
    RealConsultModelProvider,
)
from app.providers.stub import (
    StubConsultModelProvider,
    StubEmbeddingProvider,
    StubRerankProvider,
    StubReviewModelProvider,
)


@dataclass
class ProviderBundle:
    review_a: ReviewModelProvider
    review_b: ReviewModelProvider
    embedding: EmbeddingProvider
    rerank: RerankProvider
    consult: ConsultModelProvider


_override_bundle: ProviderBundle | None = None


def set_provider_bundle_override(bundle: ProviderBundle | None) -> None:
    global _override_bundle
    _override_bundle = bundle


def get_provider_bundle() -> ProviderBundle:
    if _override_bundle is not None:
        return _override_bundle

    settings = get_settings()
    if (
        settings.provider_mode == "real"
        and settings.deepseek_api_key
        and settings.dashscope_api_key
    ):
        assert settings.deepseek_model != settings.qwen_review_model, (
            "Dual-review branches must use distinct model_id values"
        )
        return ProviderBundle(
            review_a=OpenAICompatReviewProvider(
                base_url=settings.deepseek_base_url,
                api_key=settings.deepseek_api_key,
                model_id=settings.deepseek_model,
            ),
            review_b=OpenAICompatReviewProvider(
                base_url=settings.dashscope_base_url,
                api_key=settings.dashscope_api_key,
                model_id=settings.qwen_review_model,
            ),
            embedding=DashScopeEmbeddingProvider(
                base_url=settings.dashscope_base_url,
                api_key=settings.dashscope_api_key,
                model_id=settings.embedding_model,
                dimensions=settings.embedding_dim,
            ),
            rerank=DashScopeRerankProvider(
                rerank_url=settings.dashscope_rerank_url,
                api_key=settings.dashscope_api_key,
                model_id=settings.rerank_model,
            ),
            consult=RealConsultModelProvider(
                base_url=settings.deepseek_base_url,
                api_key=settings.deepseek_api_key,
                model_id=settings.deepseek_model,
            ),
        )

    return ProviderBundle(
        review_a=StubReviewModelProvider(model_id=settings.deepseek_model, branch="a"),
        review_b=StubReviewModelProvider(model_id=settings.qwen_review_model, branch="b"),
        embedding=StubEmbeddingProvider(
            model_id=settings.embedding_model, dimensions=settings.embedding_dim
        ),
        rerank=StubRerankProvider(model_id=settings.rerank_model),
        consult=StubConsultModelProvider(model_id=settings.deepseek_model),
    )
