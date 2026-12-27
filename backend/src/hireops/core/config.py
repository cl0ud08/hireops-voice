"""Application settings, read only from the environment (and a local `.env` file).

Connection URLs are required and have no defaults, so a missing value fails fast at startup
instead of silently falling back to credentials baked into the code.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, model_validator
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

    # LLM and embeddings (all calls go through hireops.core.llm). Anthropic primary, OpenAI
    # alternative; Gemini free tier for development with synthetic data only (refused when
    # ENVIRONMENT=production). Defaults here are the production choice; .env.example picks Gemini.
    llm_provider: Literal["anthropic", "openai", "gemini"] = "anthropic"
    llm_model: str = "claude-haiku-5-5"  # Anthropic model
    llm_effort: Literal["low", "medium", "high"] = "low"
    llm_timeout_seconds: float = Field(default=60.0, gt=0)
    openai_llm_model: str | None = None  # required only when LLM_PROVIDER=openai
    gemini_llm_model: str = "gemini-3.5-flash-lite"
    embedding_provider: Literal["openai", "gemini"] = "openai"
    embedding_model: str = "text-embedding-3-small"  # OpenAI embedding model
    gemini_embedding_model: str = "gemini-embedding-001"
    anthropic_api_key: SecretStr | None = None
    openai_api_key: SecretStr | None = None
    gemini_api_key: SecretStr | None = None

    # Resume storage: local filesystem in development (S3 in Phase 9). Relative to the repo root.
    storage_dir: Path = Path("data/uploads")
    max_upload_mb: int = Field(default=5, gt=0)

    # RabbitMQ. The prefix namespaces exchanges/queues (tests use a unique one per test).
    rabbitmq_prefix: str = ""
    # Delay before each retry of a failed resume.parse; total attempts = 1 + len(delays).
    # Delays before each retry of a failed background job (every job queue); attempts = 1 + len.
    worker_retry_delays_ms: list[int] = Field(default=[10_000, 60_000], min_length=1)
    # Messages the resume.parse worker processes concurrently (bounded for LLM rate limits).
    worker_prefetch: int = Field(default=4, gt=0)

    # Auth (Phase 4). The API refuses to start without JWT_SECRET (workers don't need it).
    # Generate one with: python -c "import secrets; print(secrets.token_urlsafe(48))"
    jwt_secret: SecretStr | None = None
    auth_token_ttl_minutes: int = Field(default=480, gt=0)  # 8 hours, no refresh tokens
    # Secure cookies are sent only over HTTPS; set false only for http://localhost development.
    auth_cookie_secure: bool = True

    # MCP ATS server (Phase 5): its own process, Streamable HTTP at MCP_RESOURCE_URL. Tokens
    # name that URL as their audience. MCP_AGENT_SECRET signs the agent's own tokens (at least
    # 32 characters, different from JWT_SECRET); required by the MCP server and the agent.
    mcp_host: str = "127.0.0.1"
    mcp_port: int = Field(default=8001, gt=0, lt=65536)
    mcp_resource_url: str = "http://127.0.0.1:8001/mcp"
    mcp_issuer_url: str = "http://127.0.0.1:8000"  # the API, which issues recruiter MCP tokens
    # Host headers the MCP server accepts (DNS-rebinding protection); `host:port` patterns.
    mcp_allowed_hosts: list[str] = ["127.0.0.1:8001", "localhost:8001"]
    mcp_allowed_origins: list[str] = []
    mcp_agent_secret: SecretStr | None = None
    mcp_user_token_ttl_minutes: int = Field(default=60, gt=0, le=480)
    mcp_agent_token_ttl_seconds: int = Field(default=300, gt=0, le=3600)

    # Slack approvals (Phase 3). Optional in development and tests (the shortlist endpoint and
    # the Slack callback answer 503 until configured); required when ENVIRONMENT=production.
    slack_bot_token: SecretStr | None = None  # xoxb-...
    slack_signing_secret: SecretStr | None = None
    slack_approvals_channel_id: str | None = None  # C0123456789
    # Who may approve: active users whose Slack member id is linked (users.slack_user_id).
    # Slack Web API base URL; tests point it at a local fake Slack server.
    slack_api_base_url: str = "https://slack.com/api/"

    @property
    def slack_configured(self) -> bool:
        return bool(
            self.slack_bot_token and self.slack_signing_secret and self.slack_approvals_channel_id
        )

    @model_validator(mode="after")
    def _jwt_secret_long_enough(self) -> "Settings":
        if self.jwt_secret is not None and len(self.jwt_secret.get_secret_value()) < 32:
            raise ValueError("JWT_SECRET must be at least 32 characters")
        return self

    @model_validator(mode="after")
    def _mcp_agent_secret_valid(self) -> "Settings":
        if self.mcp_agent_secret is not None:
            value = self.mcp_agent_secret.get_secret_value()
            if len(value) < 32:
                raise ValueError("MCP_AGENT_SECRET must be at least 32 characters")
            if self.jwt_secret is not None and value == self.jwt_secret.get_secret_value():
                raise ValueError("MCP_AGENT_SECRET must differ from JWT_SECRET")
        return self

    def require_mcp_agent_secret(self) -> str:
        if self.mcp_agent_secret is None:
            raise ValueError(
                "MCP_AGENT_SECRET is not set. Generate one with: "
                'python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        return self.mcp_agent_secret.get_secret_value()

    def require_jwt_secret(self) -> str:
        """The signing secret; the API calls this at startup so a missing one fails fast."""
        if self.jwt_secret is None:
            raise ValueError(
                "JWT_SECRET is not set. Generate one with: "
                'python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        return self.jwt_secret.get_secret_value()

    @model_validator(mode="after")
    def _required_in_production(self) -> "Settings":
        if self.environment == "production":
            missing = [
                name
                for name in (
                    "slack_bot_token",
                    "slack_signing_secret",
                    "slack_approvals_channel_id",
                    "jwt_secret",
                )
                if not getattr(self, name)
            ]
            if missing:
                raise ValueError(
                    "ENVIRONMENT=production requires " + ", ".join(m.upper() for m in missing)
                )
            if not self.auth_cookie_secure:
                raise ValueError("ENVIRONMENT=production requires AUTH_COOKIE_SECURE=true")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
