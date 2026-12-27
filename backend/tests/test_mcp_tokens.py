"""POST /auth/mcp-token: a logged-in recruiter or admin gets a bearer token for the MCP server.

401 without a session and 403 without CSRF are covered for this route by test_access.py.
"""

import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt
import pytest
from conftest import TEST_JWT_SECRET, Api, Db, Rabbit, flush_test_redis
from mcp_helpers import McpServer, running_mcp_server

from hireops.core.config import Settings


@pytest.fixture(scope="module")
def mcp_server(test_settings: Settings) -> Iterator[McpServer]:
    with running_mcp_server(test_settings) as server:
        yield server


@pytest.fixture
def api(rabbit: Rabbit, db: Db, tmp_path: Path, mcp_server: McpServer) -> Iterator[Api]:
    """The API, issuing tokens for the running test MCP server."""
    from fastapi.testclient import TestClient

    from hireops.api.main import create_app

    settings = rabbit.settings.model_copy(
        update={"storage_dir": tmp_path / "storage", "mcp_resource_url": mcp_server.url}
    )
    flush_test_redis(settings)
    with TestClient(create_app(settings)) as client:
        yield Api(client, settings, rabbit, db)


@pytest.mark.parametrize("role", ["recruiter", "admin"])
def test_logged_in_user_gets_a_working_mcp_token(
    api: Api, mcp_server: McpServer, role: str
) -> None:
    user_id = api.login_as(role)

    response = api.client.post("/auth/mcp-token")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    body = response.json()
    assert body["token_type"] == "Bearer" and body["scope"] == "ats"
    assert body["resource"] == mcp_server.url
    claims = jwt.decode(body["access_token"], TEST_JWT_SECRET, ["HS256"], audience=mcp_server.url)
    assert claims["sub"] == user_id
    lifetime = datetime.fromtimestamp(claims["exp"], UTC) - datetime.fromtimestamp(
        claims["iat"], UTC
    )
    assert lifetime == timedelta(minutes=60)

    result = mcp_server.call(body["access_token"], "list_jobs", {})
    assert not result.is_error, result.content


def test_issue_is_audited_without_the_token(api: Api, mcp_server: McpServer) -> None:
    user_id = api.login_as("recruiter")

    token = api.client.post("/auth/mcp-token").json()["access_token"]

    row = api.db.fetchrow(
        "SELECT actor, payload FROM audit_log WHERE action = 'auth.mcp_token_issued'"
    )
    payload = json.loads(row["payload"])
    assert row["actor"] == f"user:{user_id}"
    assert payload["jti"] == jwt.decode(token, options={"verify_signature": False})["jti"]
    assert payload["audience"] == mcp_server.url
    assert token not in json.dumps(payload)


def test_mcp_token_does_not_work_as_a_session(api: Api) -> None:
    api.login_as("recruiter")
    token = api.client.post("/auth/mcp-token").json()["access_token"]
    api.logout_client()

    api.client.cookies.set("hireops_session", token)

    assert api.client.get("/auth/me").status_code == 401


def test_writes_with_an_issued_token_still_need_approval(api: Api, mcp_server: McpServer) -> None:
    api.login_as("recruiter")
    token = api.client.post("/auth/mcp-token").json()["access_token"]

    result = mcp_server.call(
        token,
        "add_note",
        {"application_id": str(uuid.uuid4()), "body": "hi", "approval_id": str(uuid.uuid4())},
    )

    assert result.is_error
    assert "approval_not_found" in " ".join(getattr(c, "text", "") for c in result.content)
