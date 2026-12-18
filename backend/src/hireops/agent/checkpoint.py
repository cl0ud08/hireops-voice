"""LangGraph's Postgres checkpointer: waiting runs survive restarts (SPEC §4, Phase 3).

The checkpoint tables are created by Alembic migration 0004, which applies the library's own
migrations. `open_checkpointer` refuses to start if the installed library has migrations the
database lacks (a library upgrade then needs a new Alembic migration).

langgraph-checkpoint-postgres uses psycopg 3 (the app's SQLAlchemy engine uses asyncpg), so
it gets its own small connection pool on the same database, with the connection settings
its docs require: autocommit, dict rows, and no prepared statements.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.checkpoint.postgres.base import BasePostgresSaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool
from sqlalchemy.engine import make_url

POOL_MAX_SIZE = 4
OPEN_TIMEOUT_SECONDS = 5.0


class CheckpointSchemaError(RuntimeError):
    """The checkpoint tables are missing or older than the installed library."""


def checkpoint_conninfo(database_url: str) -> str:
    """`postgresql+asyncpg://...` (SQLAlchemy) -> `postgresql://...` (psycopg)."""
    url = make_url(database_url).set(drivername="postgresql")
    return url.render_as_string(hide_password=False)


async def check_schema(pool: AsyncConnectionPool) -> None:
    expected = len(BasePostgresSaver.MIGRATIONS) - 1
    async with pool.connection() as conn:
        exists = await (
            await conn.execute("SELECT to_regclass('checkpoint_migrations')")
        ).fetchone()
        current = None
        if exists and exists["to_regclass"] is not None:
            row = await (
                await conn.execute("SELECT max(v) AS v FROM checkpoint_migrations")
            ).fetchone()
            current = row["v"] if row else None
    if current != expected:
        raise CheckpointSchemaError(
            f"checkpoint tables at version {current}, library expects {expected}: run "
            "`alembic upgrade head` (after a library upgrade, add a migration that calls "
            "apply_checkpoint_migrations())"
        )


@asynccontextmanager
async def open_checkpointer(database_url: str) -> AsyncIterator[AsyncPostgresSaver]:
    pool = AsyncConnectionPool(
        checkpoint_conninfo(database_url),
        min_size=1,
        max_size=POOL_MAX_SIZE,
        kwargs={"autocommit": True, "row_factory": dict_row, "prepare_threshold": 0},
        open=False,
    )
    await pool.open(wait=True, timeout=OPEN_TIMEOUT_SECONDS)
    try:
        await check_schema(pool)
        # Strict deserialization: checkpoints hold only plain JSON-like values (ids, strings).
        yield AsyncPostgresSaver(pool, serde=JsonPlusSerializer(allowed_msgpack_modules=None))
    finally:
        await pool.close()
