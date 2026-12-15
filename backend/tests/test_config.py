import pytest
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
    assert settings.resume_parse_retry_delays_ms == [10_000, 60_000]


def test_retry_delays_parse_from_env_json(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RESUME_PARSE_RETRY_DELAYS_MS", "[5, 50, 500]")

    assert _settings().resume_parse_retry_delays_ms == [5, 50, 500]


@pytest.mark.parametrize(
    "overrides",
    [{"resume_parse_retry_delays_ms": []}, {"max_upload_mb": 0}],
)
def test_invalid_phase1_settings_rejected(overrides: dict) -> None:
    with pytest.raises(ValidationError):
        _settings(**overrides)
