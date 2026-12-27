"""Who can reach the MCP ATS server: bearer tokens for this server only (Phase 5, D3).

Raw HTTP against a real server, so status codes are checked as clients see them.
"""

import asyncio
import base64
import json
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta

import httpx2
import jwt
import pytest
from conftest import TEST_JWT_SECRET, TEST_MCP_AGENT_SECRET, Db, create_user
from mcp import Client
from mcp_helpers import McpServer, running_mcp_server

from hireops.core.config import Settings
from hireops.core.security import create_mcp_token, create_session_token
from hireops.db.session import create_engine
from hireops.mcp_ats.server import build_server

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def mcp_server(test_settings: Settings) -> Iterator[McpServer]:
    with running_mcp_server(test_settings) as server:
        yield server


def post(server: McpServer, token: str | None, **headers: str) -> httpx2.Response:
    all_headers = HEADERS | headers
    if token is not None:
        all_headers["Authorization"] = f"Bearer {token}"
    return httpx2.post(server.url, json=INITIALIZE, headers=all_headers, timeout=10)


def _token(server: McpServer, **overrides) -> str:  # noqa: ANN003
    """A hand-built token; defaults are those of a valid agent token."""
    now = datetime.now(UTC)
    secret = overrides.pop("secret", TEST_MCP_AGENT_SECRET)
    algorithm = overrides.pop("algorithm", "HS256")
    claims = {
        "sub": "agent:screening_pipeline",
        "aud": server.url,
        "iat": now,
        "exp": now + timedelta(minutes=5),
        "jti": "j",
        "scope": "ats",
    } | overrides
    return jwt.encode({k: v for k, v in claims.items() if v is not None}, secret, algorithm)


def _alg_none(server: McpServer) -> str:
    def b64(data: dict) -> str:
        return (
            base64.urlsafe_b64encode(json.dumps(data, default=str).encode()).rstrip(b"=").decode()
        )

    payload = jwt.decode(_token(server), options={"verify_signature": False})
    return f"{b64({'alg': 'none', 'typ': 'JWT'})}.{b64(payload)}."


def _tampered(server: McpServer) -> str:
    header, payload, signature = _token(server).split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=="))
    claims["sub"] = "agent:someone_else"
    forged = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"{header}.{forged}.{signature}"


BAD_TOKENS: dict[str, Callable[[McpServer, Db], str]] = {
    "garbage": lambda s, db: "not-a-jwt",
    "phase 4 session token": lambda s, db: create_session_token(
        uuid.UUID(create_user(db)), secret=TEST_JWT_SECRET, ttl=timedelta(hours=1)
    )[0],
    "other audience": lambda s, db: _token(s, aud="http://127.0.0.1:1/mcp"),
    "no audience": lambda s, db: _token(s, aud=None),
    "expired": lambda s, db: _token(
        s, iat=datetime.now(UTC) - timedelta(hours=2), exp=datetime.now(UTC) - timedelta(hours=1)
    ),
    "unknown key": lambda s, db: _token(s, secret="another-secret-0123456789abcdefghijkl"),
    "alg none": lambda s, db: _alg_none(s),
    "tampered": lambda s, db: _tampered(s),
    "no jti": lambda s, db: _token(s, jti=None),
    "agent key, user subject": lambda s, db: _token(s, sub=create_user(db)),
    "agent key, bad agent name": lambda s, db: _token(s, sub="agent:Robert'); DROP"),
    "user key, agent subject": lambda s, db: _token(s, secret=TEST_JWT_SECRET),
    "deleted user": lambda s, db: s.user_token(str(uuid.uuid4())),
    "deactivated user": lambda s, db: s.user_token(create_user(db, is_active=False)),
}


def test_no_token_gets_401_with_resource_metadata(mcp_server: McpServer, db: Db) -> None:
    response = post(mcp_server, None)

    assert response.status_code == 401
    challenge = response.headers["WWW-Authenticate"]
    assert challenge.startswith("Bearer") and "oauth-protected-resource" in challenge


@pytest.mark.parametrize("case", list(BAD_TOKENS))
def test_bad_tokens_get_401(mcp_server: McpServer, db: Db, case: str) -> None:
    response = post(mcp_server, BAD_TOKENS[case](mcp_server, db))

    assert response.status_code == 401, response.text


def test_token_without_the_ats_scope_gets_403(mcp_server: McpServer, db: Db) -> None:
    response = post(mcp_server, _token(mcp_server, scope="calendar"))

    assert response.status_code == 403
    assert "insufficient_scope" in response.headers["WWW-Authenticate"]


@pytest.mark.parametrize("kind", ["user", "agent"])
def test_valid_tokens_are_accepted(mcp_server: McpServer, db: Db, kind: str) -> None:
    token = (
        mcp_server.user_token(create_user(db, role="recruiter"))
        if kind == "user"
        else mcp_server.agent_token()
    )

    response = post(mcp_server, token)

    assert response.status_code == 200, response.text


def test_mcp_token_is_not_a_session_cookie(mcp_server: McpServer, db: Db) -> None:
    """The reverse direction: an MCP token (it has `aud`) is refused by the API's decoder."""
    from hireops.core.security import InvalidTokenError, decode_session_token

    token = mcp_server.user_token(create_user(db))

    with pytest.raises(InvalidTokenError):
        decode_session_token(token, secret=TEST_JWT_SECRET)


def test_deactivation_cuts_access_at_once(mcp_server: McpServer, db: Db) -> None:
    user_id = create_user(db)
    token = mcp_server.user_token(user_id)
    assert post(mcp_server, token).status_code == 200

    db.execute("UPDATE users SET is_active = false WHERE id = $1", user_id)

    assert post(mcp_server, token).status_code == 401


def test_unknown_host_header_is_refused(mcp_server: McpServer, db: Db) -> None:
    response = post(mcp_server, mcp_server.agent_token(), Host="attacker.example:8001")

    assert response.status_code == 421


def test_protected_resource_metadata_names_this_server(mcp_server: McpServer) -> None:
    base = mcp_server.url.removesuffix("/mcp")

    response = httpx2.get(f"{base}/.well-known/oauth-protected-resource/mcp", timeout=10)

    assert response.status_code == 200
    body = response.json()
    assert body["resource"].rstrip("/") == mcp_server.url
    assert "ats" in body["scopes_supported"]


def test_tools_refuse_to_run_without_a_verified_caller(test_settings: Settings) -> None:
    """In-memory and stdio transports carry no token: every tool fails closed."""

    async def go():  # noqa: ANN202
        engine = create_engine(test_settings.database_url)
        server = build_server(test_settings, engine)
        async with Client(server) as client:
            return await client.call_tool("list_jobs", {})

    result = asyncio.run(go())

    assert result.is_error
    assert "unauthenticated" in " ".join(getattr(c, "text", "") for c in result.content)


def test_minted_token_carries_the_expected_claims(mcp_server: McpServer) -> None:
    token, claims = create_mcp_token(
        "agent:screening_pipeline",
        secret=TEST_MCP_AGENT_SECRET,
        audience=mcp_server.url,
        ttl=timedelta(minutes=5),
    )

    payload = jwt.decode(token, TEST_MCP_AGENT_SECRET, ["HS256"], audience=mcp_server.url)
    assert payload["scope"] == "ats" and payload["sub"] == "agent:screening_pipeline"
    assert claims.expires_at - datetime.now(UTC) <= timedelta(minutes=5)


def test_agent_tokens_are_short_lived_and_name_an_agent(mcp_server: McpServer) -> None:
    from hireops.mcp_ats.auth import mint_agent_token

    token = mint_agent_token(mcp_server.settings, "agent:screening_pipeline")
    claims = jwt.decode(token, TEST_MCP_AGENT_SECRET, ["HS256"], audience=mcp_server.url)

    assert claims["exp"] - claims["iat"] == 300
    with pytest.raises(ValueError, match="not an agent name"):
        mint_agent_token(mcp_server.settings, "user:123")
