"""FastAPI application entry point (`fastapi dev backend/src/hireops/api/main.py`)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import create_async_engine

from hireops.api.health import CHECK_TIMEOUT_SECONDS
from hireops.api.health import router as health_router
from hireops.core.config import Settings, get_settings


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    app.state.db_engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    app.state.redis = Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=CHECK_TIMEOUT_SECONDS,
        socket_timeout=CHECK_TIMEOUT_SECONDS,
    )
    try:
        yield
    finally:
        await app.state.redis.aclose()
        await app.state.db_engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Tests pass their own settings (e.g. a test database or a dead dependency)."""
    app = FastAPI(title="HireOps Voice", lifespan=lifespan)
    app.state.settings = settings or get_settings()
    app.include_router(health_router)
    return app


app = create_app()
