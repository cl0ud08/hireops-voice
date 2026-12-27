"""Shared fixtures. Tests run against real Postgres, Redis and RabbitMQ (docker compose locally,
service containers in CI). If a service is down, tests fail rather than skip.

Database safety: tests never touch the database named in DATABASE_URL. They use a sibling
database with a `_test` suffix (created if missing), because the migration test runs
`downgrade base`, which would wipe the development database.
"""

import asyncio
import json
import re
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aio_pika
import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from pydantic import SecretStr
from sqlalchemy.engine import URL, make_url

from hireops.core.config import Settings, get_settings
from hireops.workers.broker import RESUME_PARSE, Topology, declare

# Signs test sessions; never the developer's JWT_SECRET from .env.
TEST_JWT_SECRET = "test-jwt-secret-not-real-0123456789abcdef"
# Signs test agent MCP tokens; never the developer's MCP_AGENT_SECRET from .env.
TEST_MCP_AGENT_SECRET = "test-mcp-agent-secret-not-real-0123456789"
TEST_REDIS_DB = 15
TEST_PASSWORD = "test-password-not-real"

_SAFE_DB_NAME = re.compile(r"^[A-Za-z0-9_]+_test$")
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"

# Tables emptied between tests. `agencies` keeps its migration-seeded row; LangGraph's
# checkpoint tables are emptied too (their `checkpoint_migrations` versions are kept).
_DOMAIN_TABLES = (
    "notes, scorecards, approvals, applications, candidates, jobs, audit_log, users,"
    " checkpoints, checkpoint_blobs, checkpoint_writes"
)


def _asyncpg_dsn(url: URL | str, database: str | None = None) -> str:
    url = make_url(url)
    if database is not None:
        url = url.set(database=database)
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


async def _ensure_database(url: URL, name: str) -> None:
    conn = await asyncpg.connect(_asyncpg_dsn(url, "postgres"))
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if not exists:
            # Identifiers cannot be bound as parameters; `name` is validated by _SAFE_DB_NAME.
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


def alembic_config(database_url: str) -> Config:
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["database_url"] = database_url
    return cfg


@pytest.fixture(scope="session")
def test_settings(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    """Settings for tests: database `<DATABASE_URL db>_test` migrated to head, and a temporary
    storage directory (never the real data/ folder)."""
    settings = get_settings()
    url = make_url(settings.database_url)
    base_name = url.database or ""
    test_name = base_name if base_name.endswith("_test") else f"{base_name}_test"
    if not _SAFE_DB_NAME.fullmatch(test_name):
        raise RuntimeError(f"refusing to use unexpected test database name {test_name!r}")

    asyncio.run(_ensure_database(url, test_name))
    test_url = url.set(database=test_name).render_as_string(hide_password=False)
    command.upgrade(alembic_config(test_url), "head")
    return settings.model_copy(
        update={
            "database_url": test_url,
            # Redis database 15, flushed before every API test (login counters, deny-list,
            # locks); the developer's database 0 is never touched.
            "redis_url": urlsplit(settings.redis_url)._replace(path=f"/{TEST_REDIS_DB}").geturl(),
            "storage_dir": tmp_path_factory.mktemp("storage"),
            # Never use real provider or Langfuse credentials from .env in tests.
            "anthropic_api_key": None,
            "openai_api_key": None,
            "gemini_api_key": None,
            "langfuse_public_key": None,
            "langfuse_secret_key": None,
            # Nor the real Slack workspace: tests that need Slack use the fake server
            # (`slack_api` fixture); everything else runs with Slack unconfigured.
            "slack_bot_token": None,
            "slack_signing_secret": None,
            "slack_approvals_channel_id": None,
            "slack_api_base_url": "http://127.0.0.1:9/api/",
            # A fixed test signing secret, never the developer's JWT_SECRET.
            "jwt_secret": SecretStr(TEST_JWT_SECRET),
            "auth_cookie_secure": False,  # the test client talks plain http
            # MCP: a fixed agent secret; URLs are set per test server (mcp_helpers.py).
            "mcp_agent_secret": SecretStr(TEST_MCP_AGENT_SECRET),
            "mcp_allowed_origins": [],
        }
    )


class Db:
    """Minimal synchronous access to the test database for arranging and asserting.

    Each call opens its own connection via asyncio.run(), so use it only from sync tests.
    """

    def __init__(self, database_url: str) -> None:
        self._dsn = _asyncpg_dsn(database_url)

    def _run(self, method: str, query: str, *args: Any) -> Any:
        async def run() -> Any:
            conn = await asyncpg.connect(self._dsn)
            try:
                return await getattr(conn, method)(query, *args)
            finally:
                await conn.close()

        return asyncio.run(run())

    def execute(self, query: str, *args: Any) -> str:
        return self._run("execute", query, *args)

    def fetch(self, query: str, *args: Any) -> list[asyncpg.Record]:
        return self._run("fetch", query, *args)

    def fetchrow(self, query: str, *args: Any) -> asyncpg.Record | None:
        return self._run("fetchrow", query, *args)

    def fetchval(self, query: str, *args: Any) -> Any:
        return self._run("fetchval", query, *args)


@pytest.fixture
def db(test_settings: Settings) -> Db:
    """The test database with all domain tables emptied (the seeded agency is kept)."""
    database = Db(test_settings.database_url)
    database.execute(f"TRUNCATE {_DOMAIN_TABLES} RESTART IDENTITY CASCADE")
    return database


# A closed local port: any provider request a test forgot to mock fails instead of going out.
UNREACHABLE_API = "http://127.0.0.1:9"


@pytest.fixture(autouse=True)
def _no_real_llm_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point every SDK at a closed port and drop provider credentials from the environment.

    The anthropic, openai and google-genai SDKs use httpx2, so httpx mocking libraries cannot
    intercept them; tests inject an httpx2 MockTransport instead, and this guard catches
    anything unmocked.
    """
    monkeypatch.setenv("ANTHROPIC_BASE_URL", UNREACHABLE_API)
    monkeypatch.setenv("OPENAI_BASE_URL", UNREACHABLE_API)
    # google-genai reads no base-URL variable, so core.llm has a module-level override.
    monkeypatch.setattr("hireops.core.llm.GEMINI_BASE_URL", UNREACHABLE_API)
    for name in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def anyio_backend() -> str:
    # The anyio pytest plugin (installed with FastAPI) runs async tests; asyncio only.
    return "asyncio"


# --- RabbitMQ ------------------------------------------------------------------------------------

# Short retry delays so retry/dead-letter tests run in milliseconds.
TEST_RETRY_DELAYS_MS = [50, 100]


def unique_topology() -> Topology:
    """A topology no other test (or locally running worker) shares."""
    return Topology(f"test-{uuid.uuid4().hex[:8]}.", tuple(TEST_RETRY_DELAYS_MS))


def _queue_names(topology: Topology) -> list[str]:
    return [topology.queue(key) for key in topology.routing_keys()]


async def delete_topology(url: str, topology: Topology) -> None:
    connection = await aio_pika.connect(url)
    async with connection:
        channel = await connection.channel()
        for name in _queue_names(topology):
            await channel.queue_delete(name)
        await channel.exchange_delete(topology.exchange)


async def get_all(
    url: str, queue_name: str, declare_topology: Topology | None = None
) -> list[aio_pika.abc.AbstractIncomingMessage]:
    """Consume (and acknowledge) every message currently in a queue.

    With `declare_topology`, the queues are declared first, so a test can assert "no messages"
    even when nothing was ever published (declaring is idempotent).
    """
    connection = await aio_pika.connect(url)
    async with connection:
        channel = await connection.channel()
        if declare_topology is not None:
            await declare(channel, declare_topology)
        queue = await channel.get_queue(queue_name, ensure=False)
        messages = []
        while (message := await queue.get(no_ack=True, fail=False)) is not None:
            messages.append(message)
        return messages


class Rabbit:
    """Synchronous access to an isolated RabbitMQ topology, for sync (TestClient) tests."""

    def __init__(self, settings: Settings, topology: Topology) -> None:
        self.settings = settings
        self.topology = topology

    def messages(self, routing_key: str = RESUME_PARSE) -> list[dict[str, Any]]:
        received = asyncio.run(
            get_all(self.settings.rabbitmq_url, self.topology.queue(routing_key), self.topology)
        )
        return [
            {
                "body": json.loads(m.body),
                "headers": dict(m.headers),
                "message_id": m.message_id,
                "content_type": m.content_type,
                "delivery_mode": m.delivery_mode,
            }
            for m in received
        ]


@pytest.fixture
def rabbit(test_settings: Settings) -> Iterator[Rabbit]:
    """Settings with a unique RabbitMQ prefix and short retry delays; queues deleted afterwards."""
    topology = unique_topology()
    settings = test_settings.model_copy(
        update={
            "rabbitmq_prefix": topology.prefix,
            "worker_retry_delays_ms": list(topology.retry_delays_ms),
        }
    )
    yield Rabbit(settings, topology)
    asyncio.run(delete_topology(settings.rabbitmq_url, topology))


# --- API ---------------------------------------------------------------------------------------


def flush_test_redis(settings: Settings) -> None:
    import redis

    assert settings.redis_url.endswith(f"/{TEST_REDIS_DB}"), settings.redis_url
    client = redis.Redis.from_url(settings.redis_url)
    try:
        client.flushdb()
    finally:
        client.close()


def create_user(
    db: Db,
    email: str = "recruiter@example.com",
    *,
    role: str = "recruiter",
    password: str = TEST_PASSWORD,
    slack_user_id: str | None = None,
    is_active: bool = True,
) -> str:
    """Insert a user with a real Argon2 hash; returns its id."""
    from hireops.core.security import hash_password
    from hireops.db.models import DEFAULT_AGENCY_ID

    return str(
        db.fetchval(
            "INSERT INTO users (agency_id, email, password_hash, role, slack_user_id, is_active)"
            " VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
            DEFAULT_AGENCY_ID,
            email,
            hash_password(password),
            role,
            slack_user_id,
            is_active,
        )
    )


class Api:
    """A running app (lifespan entered) wired to isolated test infrastructure."""

    def __init__(self, client, settings: Settings, rabbit: Rabbit, db: Db) -> None:
        self.user_id: str | None = None
        self.client = client
        self.settings = settings
        self.rabbit = rabbit
        self.db = db

    def login(self, email: str, password: str = TEST_PASSWORD):  # noqa: ANN201
        """Log in; on success later requests carry the session cookie and the CSRF header."""
        self.client.headers.pop("X-CSRF-Token", None)
        response = self.client.post("/auth/login", json={"email": email, "password": password})
        if response.status_code == 200:
            self.client.headers["X-CSRF-Token"] = self.client.cookies["hireops_csrf"]
        return response

    def login_as(self, role: str = "recruiter", **user: Any) -> str:
        """Create a user with this role and log in as them; returns the user id."""
        email = user.pop("email", f"{role}@example.com")
        user_id = create_user(self.db, email, role=role, **user)
        response = self.login(email)
        assert response.status_code == 200, response.text
        return user_id

    def logout_client(self) -> None:
        """Forget the session locally (no request): the next call is unauthenticated."""
        self.client.cookies.clear()
        self.client.headers.pop("X-CSRF-Token", None)

    def create_job(self, **overrides: Any) -> str:
        body = {
            "title": "Backend Engineer (Python)",
            "jd_text": "Build APIs in Python and PostgreSQL.",
            "must_haves": ["Python", "PostgreSQL"],
        } | overrides
        response = self.client.post("/jobs", json=body)
        assert response.status_code == 201, response.text
        return response.json()["id"]


FIXTURE_RECRUITER = "fixture-recruiter@example.com"


@pytest.fixture
def anon_api(rabbit: Rabbit, db: Db, tmp_path: Path) -> Iterator[Api]:
    """The app with nobody logged in."""
    from fastapi.testclient import TestClient

    from hireops.api.main import create_app

    settings = rabbit.settings.model_copy(update={"storage_dir": tmp_path / "storage"})
    flush_test_redis(settings)
    with TestClient(create_app(settings)) as client:
        yield Api(client, settings, rabbit, db)


@pytest.fixture
def api(anon_api: Api) -> Api:
    """The app with a recruiter logged in (`api.user_id`)."""
    anon_api.user_id = anon_api.login_as("recruiter", email=FIXTURE_RECRUITER)
    return anon_api


# --- Slack (Phase 3) ---------------------------------------------------------------------------

SLACK_SIGNING_SECRET = "test-signing-secret-not-real"
SLACK_CHANNEL = "C0APPROVALS"
SLACK_APPROVER = "U0APPROVER"


@pytest.fixture
def fake_slack() -> Iterator["FakeSlack"]:  # noqa: F821
    from fake_slack import running_fake_slack

    with running_fake_slack() as fake:
        yield fake


def slack_settings(settings: Settings, fake_slack_base_url: str) -> Settings:
    return settings.model_copy(
        update={
            "slack_bot_token": SecretStr("xoxb-test-not-real"),
            "slack_signing_secret": SecretStr(SLACK_SIGNING_SECRET),
            "slack_approvals_channel_id": SLACK_CHANNEL,
            "slack_api_base_url": fake_slack_base_url,
        }
    )


@pytest.fixture
def slack_api(rabbit: Rabbit, db: Db, tmp_path: Path, fake_slack) -> Iterator[Api]:  # noqa: ANN001
    """The app with Slack configured against the fake Slack server."""
    from fastapi.testclient import TestClient

    from hireops.api.main import create_app

    settings = slack_settings(
        rabbit.settings.model_copy(update={"storage_dir": tmp_path / "storage"}),
        fake_slack.base_url,
    )
    flush_test_redis(settings)
    with TestClient(create_app(settings)) as client:
        api = Api(client, settings, rabbit, db)
        api.slack = fake_slack
        # The logged-in recruiter is also the linked Slack approver.
        api.user_id = api.login_as(
            "recruiter", email=FIXTURE_RECRUITER, slack_user_id=SLACK_APPROVER
        )
        yield api
