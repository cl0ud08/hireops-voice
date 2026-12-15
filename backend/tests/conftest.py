"""Shared fixtures. Tests run against real Postgres, Redis and RabbitMQ (docker compose locally,
service containers in CI). If a service is down, tests fail rather than skip.

Database safety: tests never touch the database named in DATABASE_URL. They use a sibling
database with a `_test` suffix (created if missing), because the migration test runs
`downgrade base`, which would wipe the development database.
"""

import asyncio
import re

import asyncpg
import pytest
from sqlalchemy.engine import URL, make_url

from hireops.core.config import Settings, get_settings

_SAFE_DB_NAME = re.compile(r"^[A-Za-z0-9_]+_test$")


def _asyncpg_dsn(url: URL, database: str) -> str:
    return url.set(drivername="postgresql", database=database).render_as_string(hide_password=False)


async def _ensure_database(url: URL, name: str) -> None:
    conn = await asyncpg.connect(_asyncpg_dsn(url, "postgres"))
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name)
        if not exists:
            # Identifiers cannot be bound as parameters; `name` is validated by _SAFE_DB_NAME.
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()


@pytest.fixture(scope="session")
def test_settings() -> Settings:
    """Settings whose database_url points at `<DATABASE_URL db>_test`."""
    settings = get_settings()
    url = make_url(settings.database_url)
    base_name = url.database or ""
    test_name = base_name if base_name.endswith("_test") else f"{base_name}_test"
    if not _SAFE_DB_NAME.fullmatch(test_name):
        raise RuntimeError(f"refusing to use unexpected test database name {test_name!r}")

    asyncio.run(_ensure_database(url, test_name))
    test_url = url.set(database=test_name).render_as_string(hide_password=False)
    return settings.model_copy(update={"database_url": test_url})
