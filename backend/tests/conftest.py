"""Shared fixtures. Tests run against real Postgres, Redis and RabbitMQ (docker compose locally,
service containers in CI). If a service is down, tests fail rather than skip.

Database safety: tests never touch the database named in DATABASE_URL. They use a sibling
database with a `_test` suffix (created if missing), because the migration test runs
`downgrade base`, which would wipe the development database.
"""

import asyncio
import re
from pathlib import Path
from typing import Any

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import URL, make_url

from hireops.core.config import Settings, get_settings

_SAFE_DB_NAME = re.compile(r"^[A-Za-z0-9_]+_test$")
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"

# Domain tables emptied between tests. `agencies` keeps its migration-seeded row.
_DOMAIN_TABLES = "applications, candidates, jobs, audit_log"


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
        update={"database_url": test_url, "storage_dir": tmp_path_factory.mktemp("storage")}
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


@pytest.fixture
def anyio_backend() -> str:
    # The anyio pytest plugin (installed with FastAPI) runs async tests; asyncio only.
    return "asyncio"
