"""FastAPI application entry point (`fastapi dev backend/src/hireops/api/main.py`)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis

from hireops.api.applications import router as applications_router
from hireops.api.health import CHECK_TIMEOUT_SECONDS
from hireops.api.health import router as health_router
from hireops.api.jobs import router as jobs_router
from hireops.core.config import Settings, get_settings
from hireops.db.session import create_engine, create_sessionmaker
from hireops.workers.broker import Broker, Topology


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    app.state.db_engine = create_engine(settings.database_url)
    app.state.sessionmaker = create_sessionmaker(app.state.db_engine)
    app.state.redis = Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=CHECK_TIMEOUT_SECONDS,
        socket_timeout=CHECK_TIMEOUT_SECONDS,
    )
    # Connects lazily on first publish, so the API starts even when RabbitMQ is down.
    app.state.broker = Broker(settings.rabbitmq_url, Topology.from_settings(settings))
    try:
        yield
    finally:
        await app.state.broker.close()
        await app.state.redis.aclose()
        await app.state.db_engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Tests pass their own settings (e.g. a test database or a dead dependency)."""
    app = FastAPI(title="HireOps Voice", lifespan=lifespan)
    app.state.settings = settings or get_settings()
    app.include_router(health_router)
    app.include_router(jobs_router)
    app.include_router(applications_router)
    return app


app = create_app()
