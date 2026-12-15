"""Alembic: upgrade head -> downgrade base -> upgrade head, checking real database state.

Kept synchronous on purpose: migrations/env.py calls asyncio.run(), which cannot run inside
an already-running event loop.
"""

import asyncio
from pathlib import Path

import asyncpg
from alembic import command
from alembic.config import Config
from sqlalchemy.engine import make_url

from hireops.core.config import Settings

ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"


def _fetchval(database_url: str, query: str):
    dsn = make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)

    async def run():
        conn = await asyncpg.connect(dsn)
        try:
            return await conn.fetchval(query)
        finally:
            await conn.close()

    return asyncio.run(run())


def _vector_installed(database_url: str) -> bool:
    return bool(_fetchval(database_url, "SELECT 1 FROM pg_extension WHERE extname = 'vector'"))


def _current_revision(database_url: str) -> str | None:
    exists = _fetchval(database_url, "SELECT to_regclass('public.alembic_version') IS NOT NULL")
    if not exists:
        return None
    return _fetchval(database_url, "SELECT version_num FROM alembic_version")


def test_upgrade_head_then_downgrade_base(test_settings: Settings) -> None:
    url = test_settings.database_url
    cfg = Config(str(ALEMBIC_INI))
    cfg.attributes["database_url"] = url

    command.downgrade(cfg, "base")  # start clean regardless of earlier runs
    assert not _vector_installed(url)

    command.upgrade(cfg, "head")
    assert _vector_installed(url)
    assert _current_revision(url) == "0001"

    command.downgrade(cfg, "base")
    assert not _vector_installed(url)
    assert _current_revision(url) is None

    # Round trip: the migration can be re-applied after a downgrade.
    command.upgrade(cfg, "head")
    assert _vector_installed(url)
