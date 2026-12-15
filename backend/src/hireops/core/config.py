"""Application settings, read only from the environment (and a local `.env` file).

Connection URLs are required and have no defaults, so a missing value fails fast at startup
instead of silently falling back to credentials baked into the code.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # Resolved against the current working directory: run commands from the repo root.
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,  # empty values in .env fall back to defaults
        extra="ignore",
    )

    environment: str = "development"

    # Infrastructure (required).
    database_url: str  # postgresql+asyncpg://user:password@host:port/dbname
    redis_url: str  # redis://host:port/db
    rabbitmq_url: str  # amqp://user:password@host:port/vhost

    # Langfuse Cloud tracing (optional until LLM calls exist).
    langfuse_public_key: str | None = None
    langfuse_secret_key: SecretStr | None = None
    langfuse_base_url: str = "https://cloud.langfuse.com"

    # LLM (all calls go through hireops.core.llm). Anthropic primary, OpenAI alternative.
    llm_provider: Literal["anthropic", "openai"] = "anthropic"
    llm_model: str = "claude-haiku-5-5"
    llm_effort: Literal["low", "medium", "high"] = "low"
    llm_timeout_seconds: float = Field(default=60.0, gt=0)
    openai_llm_model: str | None = None  # required only when LLM_PROVIDER=openai
    anthropic_api_key: SecretStr | None = None
    # Required by the parsing worker: embeddings always use OpenAI.
    openai_api_key: SecretStr | None = None
    embedding_model: str = "text-embedding-3-small"

    # Resume storage: local filesystem in development (S3 in Phase 9). Relative to the repo root.
    storage_dir: Path = Path("data/uploads")
    max_upload_mb: int = Field(default=5, gt=0)

    # RabbitMQ. The prefix namespaces exchanges/queues (tests use a unique one per test).
    rabbitmq_prefix: str = ""
    # Delay before each retry of a failed resume.parse; total attempts = 1 + len(delays).
    resume_parse_retry_delays_ms: list[int] = Field(default=[10_000, 60_000], min_length=1)
    # Messages the resume.parse worker processes concurrently (bounded for LLM rate limits).
    worker_prefetch: int = Field(default=4, gt=0)


@lru_cache
def get_settings() -> Settings:
    return Settings()
