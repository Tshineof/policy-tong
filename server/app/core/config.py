from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", "../.env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "demo"
    demo_mode: bool = True
    demo_banner_text: str = "模拟测试环境（仅使用公开或虚构样例，非主管部门最终认定）"
    fixed_clock_iso: str | None = "2030-01-10T02:00:00Z"

    database_url: str = "postgresql+psycopg://policy_tong:policy_tong_dev@127.0.0.1:5432/policy_tong"
    test_database_url: str = (
        "postgresql+psycopg://policy_tong:policy_tong_dev@127.0.0.1:5432/policy_tong_test"
    )

    session_secret: str = "dev-insecure-change-me-32-bytes-minimum"
    public_origin: str = "http://127.0.0.1:5173"
    cookie_secure: bool = False
    session_idle_minutes: int = 30

    blob_root: str = "./data/blobs"
    source_allowlist: str = "www.hainan.gov.cn,gjj.hainan.gov.cn,hnxwfbt.hinews.cn,127.0.0.1,localhost"
    source_max_bytes: int = 10 * 1024 * 1024
    source_max_pages: int = 100
    source_fetch_timeout_sec: float = 15.0
    allow_loopback_fetch: bool = False

    provider_mode: Literal["stub", "real"] = "stub"
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"

    dashscope_api_key: str = ""
    dashscope_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    dashscope_rerank_url: str = (
        "https://dashscope.aliyuncs.com/api/v1/services/rerank/text-rerank/text-rerank"
    )
    qwen_review_model: str = "qwen-plus"
    embedding_model: str = "text-embedding-v4"
    embedding_dim: int = 1024
    rerank_model: str = "qwen3-rerank"

    recall_k: int = 20
    rrf_k: int = 60
    fusion_top_n: int = 20
    rerank_group_k: int = 5

    upstream_connect_timeout_sec: float = 5.0
    review_model_timeout_sec: float = 90.0
    consult_total_timeout_sec: float = 60.0
    embedding_timeout_sec: float = 4.0
    rerank_timeout_sec: float = 4.0

    worker_concurrency: int = 2
    worker_lease_seconds: int = 120
    worker_renew_seconds: int = 30
    worker_poll_interval_sec: float = 0.5
    daily_spend_limit_cny: float = 50.0

    consult_rate_limit_per_min: int = Field(default=60, ge=1)
    login_fail_limit: int = Field(default=5, ge=1)
    login_fail_window_minutes: int = Field(default=15, ge=1)

    @property
    def allowlist_hosts(self) -> set[str]:
        return {h.strip().lower() for h in self.source_allowlist.split(",") if h.strip()}

    @property
    def effective_demo_mode(self) -> bool:
        """Production environment can never operate in demo mode."""
        return bool(self.demo_mode and self.app_env.lower() != "production")

    @property
    def blob_dir(self) -> Path:
        p = Path(self.blob_root).resolve()
        p.mkdir(parents=True, exist_ok=True)
        return p

    def validate_runtime_config(self) -> None:
        """Fail fast on dangerous production or provider misconfigurations."""
        insecure_secrets = {
            "dev-insecure-change-me-32-bytes-minimum",
            "replace-with-32-byte-random-secret",
            "",
        }
        if self.app_env.lower() == "production":
            if self.demo_mode:
                raise ValueError(
                    "Invalid production configuration: DEMO_MODE must be false when APP_ENV=production."
                )
            if self.fixed_clock_iso:
                raise ValueError(
                    "Invalid production configuration: FIXED_CLOCK_ISO must be unset when APP_ENV=production."
                )
            if self.session_secret.strip() in insecure_secrets or len(self.session_secret.strip()) < 32:
                raise ValueError(
                    "Invalid production configuration: SESSION_SECRET must be a random string of at least 32 characters."
                )
        if self.provider_mode == "real":
            missing = []
            if not self.deepseek_api_key.strip():
                missing.append("DEEPSEEK_API_KEY")
            if not self.dashscope_api_key.strip():
                missing.append("DASHSCOPE_API_KEY")
            if missing:
                raise ValueError(
                    f"Invalid provider configuration: PROVIDER_MODE=real requires {', '.join(missing)}."
                )


@lru_cache
def get_settings() -> Settings:
    return Settings()
