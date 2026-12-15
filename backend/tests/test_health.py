"""GET /health against real services; failures are produced by pointing one dependency at a
closed port (no mocks)."""

import pytest
from fastapi.testclient import TestClient

from hireops.api.main import create_app
from hireops.core.config import Settings

DEPENDENCIES = ("postgres", "redis", "rabbitmq")
FAKE_PASSWORD = "s3cret-health-test-pw"

# Port 1 on loopback is closed, so connections are refused immediately.
UNREACHABLE = {
    "postgres": ("database_url", f"postgresql+asyncpg://u:{FAKE_PASSWORD}@127.0.0.1:1/x_test"),
    "redis": ("redis_url", f"redis://:{FAKE_PASSWORD}@127.0.0.1:1/0"),
    "rabbitmq": ("rabbitmq_url", f"amqp://u:{FAKE_PASSWORD}@127.0.0.1:1/"),
}


def _get_health(settings: Settings):
    # Using TestClient as a context manager runs the app lifespan (engine/redis setup).
    with TestClient(create_app(settings)) as client:
        return client.get("/health")


def test_health_all_up_returns_200(test_settings: Settings) -> None:
    response = _get_health(test_settings)

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "failed": [],
        "dependencies": dict.fromkeys(DEPENDENCIES, "ok"),
    }


@pytest.mark.parametrize("down", DEPENDENCIES)
def test_health_dependency_down_returns_503(test_settings: Settings, down: str) -> None:
    field, url = UNREACHABLE[down]
    settings = test_settings.model_copy(update={field: url})

    response = _get_health(settings)

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "error"
    assert body["failed"] == [down]
    assert body["dependencies"][down] == "unreachable"
    assert all(body["dependencies"][dep] == "ok" for dep in DEPENDENCIES if dep != down)
    # No connection details or credentials leak into the response.
    assert FAKE_PASSWORD not in response.text
    assert "127.0.0.1" not in response.text
