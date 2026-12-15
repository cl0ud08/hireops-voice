"""`GET /health`: reachability of Postgres, Redis and RabbitMQ.

Each check runs concurrently with a hard timeout. Responses carry only fixed status strings,
never exception text, because driver errors can include connection URLs and credentials.
"""

import asyncio
import logging
from collections.abc import Awaitable
from typing import Literal

import aio_pika
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger(__name__)

CHECK_TIMEOUT_SECONDS = 2.0

DependencyStatus = Literal["ok", "unreachable"]


class HealthResponse(BaseModel):
    status: Literal["ok", "error"]
    failed: list[str]
    dependencies: dict[str, DependencyStatus]


async def check_postgres(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        await conn.execute(text("SELECT 1"))


async def check_redis(client: Redis) -> None:
    await client.ping()


async def check_rabbitmq(url: str) -> None:
    # Plain `connect` (not `connect_robust`, which would keep reconnecting forever).
    connection = await aio_pika.connect(url, timeout=CHECK_TIMEOUT_SECONDS)
    await connection.close()


async def _probe(name: str, check: Awaitable[None]) -> DependencyStatus:
    try:
        await asyncio.wait_for(check, timeout=CHECK_TIMEOUT_SECONDS)
    except Exception as exc:
        # Log the exception type only: messages may embed connection URLs with passwords.
        logger.warning("health check failed: %s (%s)", name, type(exc).__name__)
        return "unreachable"
    return "ok"


router = APIRouter()


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse, "description": "A dependency is unreachable"}},
)
async def health(request: Request) -> JSONResponse:
    state = request.app.state
    checks = {
        "postgres": check_postgres(state.db_engine),
        "redis": check_redis(state.redis),
        "rabbitmq": check_rabbitmq(state.settings.rabbitmq_url),
    }
    results = await asyncio.gather(*(_probe(name, check) for name, check in checks.items()))
    dependencies = dict(zip(checks, results, strict=True))
    failed = [name for name, result in dependencies.items() if result != "ok"]

    body = HealthResponse(
        status="error" if failed else "ok", failed=failed, dependencies=dependencies
    )
    return JSONResponse(status_code=503 if failed else 200, content=body.model_dump())
