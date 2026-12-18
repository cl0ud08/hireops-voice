"""FastAPI application entry point (`fastapi dev backend/src/hireops/api/main.py`)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from redis.asyncio import Redis
from slack_bolt.adapter.fastapi.async_handler import AsyncSlackRequestHandler

from hireops.agent.pipeline import LazyPipeline
from hireops.api.applications import router as applications_router
from hireops.api.auth import router as auth_router
from hireops.api.health import CHECK_TIMEOUT_SECONDS
from hireops.api.health import router as health_router
from hireops.api.jobs import router as jobs_router
from hireops.api.shortlist import router as shortlist_router
from hireops.api.slack import create_bolt_app
from hireops.api.slack import router as slack_router
from hireops.api.users import router as users_router
from hireops.core.config import Settings, get_settings
from hireops.db.session import create_engine, create_sessionmaker
from hireops.integrations.slack import create_client as create_slack_client
from hireops.workers.broker import Broker, Topology


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    settings.require_jwt_secret()  # fail fast: the API can't sign or check sessions without it
    app.state.db_engine = create_engine(settings.database_url)
    app.state.sessionmaker = create_sessionmaker(app.state.db_engine)
    app.state.redis = Redis.from_url(
        settings.redis_url,
        socket_connect_timeout=CHECK_TIMEOUT_SECONDS,
        socket_timeout=CHECK_TIMEOUT_SECONDS,
    )
    # Connects lazily on first publish, so the API starts even when RabbitMQ is down.
    app.state.broker = Broker(settings.rabbitmq_url, Topology.from_settings(settings))
    # Slack approvals (Phase 3): None until configured (the endpoints then answer 503).
    app.state.slack = create_slack_client(settings)
    app.state.slack_handler = (
        None
        if app.state.slack is None
        else AsyncSlackRequestHandler(
            create_bolt_app(settings, app.state.slack, app.state.sessionmaker, app.state.broker)
        )
    )
    # The checkpointer opens on first use, so the API starts while Postgres is down.
    app.state.pipeline = LazyPipeline(settings.database_url, app.state.sessionmaker)
    try:
        yield
    finally:
        await app.state.pipeline.aclose()
        await app.state.broker.close()
        await app.state.redis.aclose()
        await app.state.db_engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app. Tests pass their own settings (e.g. a test database or a dead dependency)."""
    app = FastAPI(title="HireOps Voice", lifespan=lifespan)
    app.state.settings = settings or get_settings()
    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(jobs_router)
    app.include_router(applications_router)
    app.include_router(shortlist_router)
    app.include_router(slack_router)
    app.include_router(users_router)
    return app


app = create_app()
