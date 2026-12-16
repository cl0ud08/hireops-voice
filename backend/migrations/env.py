"""Alembic environment (async, based on Alembic's `async` template).

The database URL comes from `config.attributes["database_url"]` when a caller (e.g. a test)
provides one, otherwise from application settings (DATABASE_URL). It is never stored in
alembic.ini.
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from hireops.core.config import get_settings
from hireops.db import models  # noqa: F401  (registers tables on Base.metadata)
from hireops.db.base import Base

config = context.config

if config.config_file_name is not None:
    # Keep loggers configured by the host process (e.g. pytest) working.
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata


# Tables owned by langgraph-checkpoint-postgres (created by migration 0004, not ORM models).
CHECKPOINT_TABLES = {
    "checkpoints",
    "checkpoint_blobs",
    "checkpoint_writes",
    "checkpoint_migrations",
}


def include_object(obj, name, type_, reflected, compare_to) -> bool:
    """Autogenerate (`alembic check`) ignores the checkpointer's tables and their indexes."""
    table = obj.table.name if type_ == "index" else name
    return not (reflected and table in CHECKPOINT_TABLES)


def _database_url() -> str:
    return config.attributes.get("database_url") or get_settings().database_url


def run_migrations_offline() -> None:
    """Emit SQL to stdout without connecting (`alembic upgrade head --sql`)."""
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        include_object=include_object,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection, target_metadata=target_metadata, include_object=include_object
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = create_async_engine(_database_url(), poolclass=pool.NullPool)

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
