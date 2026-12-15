"""Application settings, read only from the environment (and a local `.env` file).

Connection URLs are required and have no defaults, so a missing value fails fast at startup
instead of silently falling back to credentials baked into the code.
"""

from functools import lru_cache

from pydantic import SecretStr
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


@lru_cache
def get_settings() -> Settings:
    return Settings()
