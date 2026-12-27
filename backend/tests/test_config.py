from pathlib import Path

import pytest
from conftest import TEST_JWT_SECRET, TEST_MCP_AGENT_SECRET
from pydantic import ValidationError

from hireops.core.config import Settings

REQUIRED = ("DATABASE_URL", "REDIS_URL", "RABBITMQ_URL")


def test_missing_required_settings_fail_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in REQUIRED:
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)

    missing = {error["loc"][0] for error in exc_info.value.errors()}
    assert missing == {name.lower() for name in REQUIRED}


def test_langfuse_secret_is_masked() -> None:
    settings = Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost/0",
        rabbitmq_url="amqp://localhost/",
        langfuse_secret_key="sk-lf-not-a-real-key",
    )

    assert "sk-lf-not-a-real-key" not in repr(settings)
    assert "sk-lf-not-a-real-key" not in str(settings)
    assert settings.langfuse_secret_key is not None
    assert settings.langfuse_secret_key.get_secret_value() == "sk-lf-not-a-real-key"


def _settings(**overrides) -> Settings:
    base = {
        "database_url": "postgresql+asyncpg://u:p@localhost/db",
        "redis_url": "redis://localhost/0",
        "rabbitmq_url": "amqp://localhost/",
    }
    return Settings(_env_file=None, **(base | overrides))


def test_phase1_defaults() -> None:
    settings = _settings()

    assert str(settings.storage_dir) == "data/uploads"
    assert settings.max_upload_mb == 5
    assert settings.rabbitmq_prefix == ""
    assert settings.worker_retry_delays_ms == [10_000, 60_000]


def test_retry_delays_parse_from_env_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WORKER_RETRY_DELAYS_MS", "[5, 50, 500]")

    assert _settings().worker_retry_delays_ms == [5, 50, 500]


def test_provider_defaults_are_the_paid_production_choice() -> None:
    """Code defaults never select the Gemini free tier; .env.example opts development into it."""
    settings = _settings()

    assert (settings.llm_provider, settings.llm_model) == ("anthropic", "claude-haiku-5-5")
    assert (settings.embedding_provider, settings.embedding_model) == (
        "openai",
        "text-embedding-3-small",
    )
    assert settings.gemini_llm_model == "gemini-3.5-flash-lite"
    assert settings.gemini_embedding_model == "gemini-embedding-001"
    assert settings.worker_prefetch == 4


def test_env_example_selects_gemini_for_development() -> None:
    example = Settings(
        _env_file=Path(__file__).resolve().parents[2] / ".env.example",
        database_url="postgresql+asyncpg://u:p@localhost/db",
    )

    assert (example.llm_provider, example.embedding_provider) == ("gemini", "gemini")
    assert example.environment == "development"
    assert example.worker_prefetch == 1


@pytest.mark.parametrize(
    "overrides",
    [
        {"worker_retry_delays_ms": []},
        {"max_upload_mb": 0},
        {"worker_prefetch": 0},
        {"llm_provider": "mistral"},
        {"embedding_provider": "anthropic"},
    ],
)
def test_invalid_phase1_settings_rejected(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        _settings(**overrides)


def test_slack_is_optional_outside_production() -> None:
    settings = _settings()

    assert not settings.slack_configured
    assert settings.slack_api_base_url == "https://slack.com/api/"


def test_slack_is_configured_with_token_secret_and_channel() -> None:
    settings = _settings(
        slack_bot_token="xoxb-not-real",
        slack_signing_secret="not-a-real-secret",
        slack_approvals_channel_id="C0TEST",
    )

    assert settings.slack_configured
    assert "xoxb-not-real" not in repr(settings)
    assert "not-a-real-secret" not in repr(settings)


def test_production_refuses_to_start_without_slack() -> None:
    with pytest.raises(ValidationError) as exc_info:
        _settings(environment="production", slack_bot_token="xoxb-not-real")

    message = str(exc_info.value)
    assert "SLACK_SIGNING_SECRET" in message
    assert "SLACK_APPROVALS_CHANNEL_ID" in message
    assert "JWT_SECRET" in message
    assert "SLACK_BOT_TOKEN" not in message


def test_production_starts_with_slack_configured() -> None:
    settings = _settings(
        environment="production",
        slack_bot_token="xoxb-not-real",
        slack_signing_secret="not-a-real-secret",
        slack_approvals_channel_id="C0TEST",
        jwt_secret="x" * 32,
    )

    assert settings.slack_configured


def test_approver_list_setting_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    """Phase 4: linked users approve; a leftover SLACK_APPROVER_USER_IDS is ignored."""
    monkeypatch.setenv("SLACK_APPROVER_USER_IDS", '["U01"]')

    assert not hasattr(_settings(), "slack_approver_user_ids")


def test_tests_never_use_real_credentials_from_dotenv(test_settings: Settings) -> None:
    """Values a developer keeps in .env (provider keys, Slack app) never reach a test."""
    assert test_settings.anthropic_api_key is None
    assert test_settings.openai_api_key is None
    assert test_settings.gemini_api_key is None
    assert test_settings.langfuse_secret_key is None
    assert not test_settings.slack_configured
    assert test_settings.slack_bot_token is None
    assert test_settings.slack_signing_secret is None
    assert test_settings.slack_api_base_url.startswith("http://127.0.0.1:")
    assert test_settings.require_jwt_secret() == TEST_JWT_SECRET


def test_auth_defaults() -> None:
    settings = _settings()

    assert settings.jwt_secret is None
    assert settings.auth_token_ttl_minutes == 480
    assert settings.auth_cookie_secure is True


def test_missing_jwt_secret_is_reported_when_required() -> None:
    with pytest.raises(ValueError, match="JWT_SECRET is not set"):
        _settings().require_jwt_secret()


def test_short_jwt_secret_rejected() -> None:
    with pytest.raises(ValidationError, match="at least 32 characters"):
        _settings(jwt_secret="x" * 31)


def test_jwt_secret_is_masked() -> None:
    secret = "a-jwt-secret-that-is-long-enough-1234"
    settings = _settings(jwt_secret=secret)

    assert secret not in repr(settings)
    assert settings.require_jwt_secret() == secret


def test_production_requires_secure_cookies() -> None:
    with pytest.raises(ValidationError, match="AUTH_COOKIE_SECURE=true"):
        _settings(
            environment="production",
            slack_bot_token="xoxb-not-real",
            slack_signing_secret="not-a-real-secret",
            slack_approvals_channel_id="C0TEST",
            jwt_secret="x" * 32,
            auth_cookie_secure=False,
        )


# --- MCP (Phase 5) ------------------------------------------------------------------------------


def test_mcp_defaults() -> None:
    settings = _settings()

    assert settings.mcp_agent_secret is None
    assert settings.mcp_resource_url == "http://127.0.0.1:8001/mcp"
    assert settings.mcp_allowed_hosts == ["127.0.0.1:8001", "localhost:8001"]
    assert settings.mcp_user_token_ttl_minutes == 60
    assert settings.mcp_agent_token_ttl_seconds == 300


def test_missing_mcp_agent_secret_is_reported_when_required() -> None:
    with pytest.raises(ValueError, match="MCP_AGENT_SECRET is not set"):
        _settings().require_mcp_agent_secret()


def test_short_mcp_agent_secret_rejected() -> None:
    with pytest.raises(ValidationError, match="MCP_AGENT_SECRET must be at least 32"):
        _settings(mcp_agent_secret="x" * 31)


def test_mcp_agent_secret_must_differ_from_jwt_secret() -> None:
    with pytest.raises(ValidationError, match="must differ from JWT_SECRET"):
        _settings(jwt_secret="s" * 40, mcp_agent_secret="s" * 40)


def test_tests_use_the_fixed_mcp_agent_secret(test_settings: Settings) -> None:
    assert test_settings.require_mcp_agent_secret() == TEST_MCP_AGENT_SECRET
