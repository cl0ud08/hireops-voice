"""The shared consumer for every job queue: done, a retry queue, or the DLQ.

- Transient failures (LLM timeouts, rate limits, 5xx, malformed output; database or storage
  I/O errors; broker connection errors) go to the next retry queue, which hands them back after
  its delay.
- Permanent failures, and transient ones out of attempts, call the processor's `mark_failed`
  (stage `*_failed` plus an audit entry) and go to the job's DLQ.
- If even that fails, the message is rejected and RabbitMQ dead-letters it to the DLQ.

Messages are acked only after their outcome is stored or re-published, so a crash means a
redelivery, never a loss; processors must therefore be idempotent.
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import aio_pika
import psycopg
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker

from hireops.core.config import Settings
from hireops.core.llm import LLMTransientError
from hireops.db.session import create_engine, create_sessionmaker
from hireops.workers.broker import (
    ATTEMPT_HEADER,
    CONNECT_TIMEOUT_SECONDS,
    JobMessage,
    Topology,
    declare,
    dlq,
    publish,
)

logger = logging.getLogger(__name__)

SHUTDOWN_GRACE_SECONDS = 30.0


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, LLMTransientError):
        return True
    if isinstance(exc, (OperationalError, InterfaceError)):
        return True  # database unreachable or connection lost
    if isinstance(exc, psycopg.OperationalError):
        return True  # the LangGraph checkpointer's pool (psycopg): includes PoolTimeout
    if isinstance(exc, DBAPIError) and exc.connection_invalidated:
        return True
    if isinstance(exc, FileNotFoundError):
        return False  # the stored resume is gone: retrying will not bring it back
    return isinstance(exc, (OSError, TimeoutError))  # includes broker connection errors


class Processor[M: JobMessage](Protocol):
    async def process(self, msg: M) -> None: ...

    async def mark_failed(self, msg: M, error: BaseException, attempt: int) -> None: ...


def _attempt(message: AbstractIncomingMessage) -> int:
    value = (message.headers or {}).get(ATTEMPT_HEADER, 1)
    return value if isinstance(value, int) and value >= 1 else 1


class Consumer[M: JobMessage]:
    """Consumes one job queue and routes each message to done, a retry queue or the DLQ."""

    def __init__(
        self,
        *,
        job: str,
        model: type[M],
        processor: Processor[M],
        channel: AbstractChannel,
        topology: Topology,
    ) -> None:
        self._job = job
        self._model = model
        self._processor = processor
        self._channel = channel
        self._topology = topology
        self._inflight = 0
        self._idle = asyncio.Event()
        self._idle.set()

    async def wait_idle(self) -> None:
        await self._idle.wait()

    async def handle(self, message: AbstractIncomingMessage) -> None:
        self._inflight += 1
        self._idle.clear()
        try:
            await self._handle(message)
        finally:
            self._inflight -= 1
            if self._inflight == 0:
                self._idle.set()

    async def _handle(self, message: AbstractIncomingMessage) -> None:
        try:
            msg = self._model.model_validate_json(message.body)
        except ValidationError:
            logger.error("invalid %s message %s: dead-lettered", self._job, message.message_id)
            await message.reject(requeue=False)
            return

        attempt = _attempt(message)
        try:
            await self._processor.process(msg)
        except Exception as exc:  # classified below; nothing escapes unhandled
            try:
                await self._on_failure(msg, exc, attempt)
            except Exception:
                logger.exception(
                    "could not route failed %s application=%s", self._job, msg.application_id
                )
                with contextlib.suppress(Exception):
                    await message.reject(requeue=False)  # main queue DLX -> DLQ
                return
        await message.ack()

    async def _on_failure(self, msg: M, exc: Exception, attempt: int) -> None:
        transient = is_transient(exc)
        log_args = (
            self._job,
            msg.application_id,
            attempt,
            self._topology.max_attempts,
            type(exc).__name__,
        )
        if transient and attempt < self._topology.max_attempts:
            logger.warning("retry %s application=%s attempt=%d/%d error=%s", *log_args)
            await publish(
                self._channel,
                self._topology,
                self._topology.retry_key(self._job, attempt),
                msg,
                message_id=str(msg.application_id),
                attempt=attempt + 1,
            )
            return
        logger.error(
            "failed %s application=%s attempt=%d/%d error=%s",
            *log_args,
            exc_info=not transient,
        )
        await self._processor.mark_failed(msg, exc, attempt)
        await publish(
            self._channel,
            self._topology,
            dlq(self._job),
            msg,
            message_id=str(msg.application_id),
            attempt=attempt,
            headers={"x-error": type(exc).__name__},
        )


async def serve[M: JobMessage](
    settings: Settings,
    *,
    job: str,
    model: type[M],
    make_processor: Callable[[async_sessionmaker, AbstractChannel, Topology], Processor[M]],
    stop: asyncio.Event,
    ready: asyncio.Event | None = None,
    describe: str = "",
    before_consume: Callable[[Processor[M]], Awaitable[None]] | None = None,
) -> None:
    """Consume `job` until `stop` is set, then finish in-flight messages (bounded) and close.

    `before_consume` runs once the processor exists and before the first message (e.g. a
    catch-up pass)."""
    topology = Topology.from_settings(settings)
    engine = create_engine(settings.database_url)
    connection = await aio_pika.connect_robust(
        settings.rabbitmq_url, timeout=CONNECT_TIMEOUT_SECONDS
    )
    try:
        channel = await connection.channel(on_return_raises=True)
        await channel.set_qos(prefetch_count=settings.worker_prefetch)
        await declare(channel, topology)
        processor = make_processor(create_sessionmaker(engine), channel, topology)
        if before_consume is not None:
            await before_consume(processor)
        consumer = Consumer(
            job=job, model=model, processor=processor, channel=channel, topology=topology
        )
        queue = await channel.get_queue(topology.queue(job))
        consumer_tag = await queue.consume(consumer.handle)
        logger.info("consuming %s (prefetch=%d%s)", queue.name, settings.worker_prefetch, describe)
        if ready is not None:
            ready.set()
        await stop.wait()

        logger.info("shutting down: finishing in-flight messages")
        await queue.cancel(consumer_tag)
        try:
            await asyncio.wait_for(consumer.wait_idle(), SHUTDOWN_GRACE_SECONDS)
        except TimeoutError:
            logger.warning("shutdown grace period over; unacked messages will be redelivered")
    finally:
        await connection.close()
        await engine.dispose()
