"""The resume.parse worker: PDF text -> CandidateProfile (LLM) -> embedding -> stage `parsed`.

Run it with `uv run --project backend python -m hireops.workers.resume_parse`.

Failure handling (see the topology in workers/broker.py):
- Transient failures (LLM timeouts, rate limits, 5xx, malformed output; database or storage
  I/O errors) go to the next retry queue, which hands them back after its delay.
- Permanent failures (unreadable PDF, no text, too long, refusal, truncated output, 4xx, any
  unexpected error), and transient ones out of attempts, set the application to
  `parse_failed`, write a `resume.parse_failed` audit entry and go to the DLQ.
- If even that fails, the message is rejected and RabbitMQ dead-letters it to the DLQ.

Messages are acked only after their outcome is stored or re-published, so a crash means a
redelivery, never a loss. Processing is idempotent: an application that is no longer in stage
`received` is skipped, and the final update re-checks the stage under a row lock.
"""

import asyncio
import contextlib
import logging
import signal
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aio_pika
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker

from hireops.core import storage
from hireops.core.config import Settings, get_settings
from hireops.core.llm import (
    COST_LABEL,
    FREE_TIER_COST_LABEL,
    EmbeddingProvider,
    LLMProvider,
    LLMTransientError,
    Tracer,
    Usage,
    create_embedder,
    create_llm,
)
from hireops.core.pdf_text import extract_text
from hireops.core.profile import (
    EMBED_OPERATION,
    PARSE_OPERATION,
    SYSTEM_PROMPT,
    CandidateProfile,
    embedding_text,
    user_prompt,
)
from hireops.db import audit
from hireops.db.models import Application, ApplicationStage, Candidate
from hireops.db.session import create_engine, create_sessionmaker
from hireops.workers.broker import (
    ATTEMPT_HEADER,
    CONNECT_TIMEOUT_SECONDS,
    RESUME_PARSE,
    RESUME_PARSE_DLQ,
    ResumeParseMessage,
    Topology,
    declare,
    publish,
)

logger = logging.getLogger(__name__)

ACTOR = "worker:resume_parse"
SHUTDOWN_GRACE_SECONDS = 30.0


class EmptyProfileError(Exception):
    """The model found nothing to match on (no title, skills, roles...): permanent."""


def is_transient(exc: BaseException) -> bool:
    if isinstance(exc, LLMTransientError):
        return True
    if isinstance(exc, (OperationalError, InterfaceError)):
        return True  # database unreachable or connection lost
    if isinstance(exc, DBAPIError) and exc.connection_invalidated:
        return True
    if isinstance(exc, FileNotFoundError):
        return False  # the stored resume is gone: retrying will not bring it back
    return isinstance(exc, (OSError, TimeoutError))


@dataclass(frozen=True)
class Parsed:
    profile: CandidateProfile
    resume_text: str
    vector: list[float]
    audit_payload: dict[str, Any]


class ResumeParser:
    """One message's work, independent of RabbitMQ."""

    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker,
        storage_dir: Path,
        llm: LLMProvider,
        embedder: EmbeddingProvider,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._storage_dir = storage_dir
        self._llm = llm
        self._embedder = embedder

    async def _stage(self, application_id: uuid.UUID) -> str | None:
        async with self._sessionmaker() as session:
            return await session.scalar(
                select(Application.stage).where(Application.id == application_id)
            )

    async def parse(self, msg: ResumeParseMessage) -> bool:
        """Parse and store. Returns False when skipped (unknown or already processed)."""
        stage = await self._stage(msg.application_id)
        if stage != ApplicationStage.RECEIVED:
            logger.info("skip application=%s stage=%s", msg.application_id, stage)
            return False

        data = await asyncio.to_thread(storage.read, self._storage_dir, msg.storage_key)
        resume_text = await asyncio.to_thread(extract_text, data)
        result = await self._llm.structured(
            system=SYSTEM_PROMPT,
            user=user_prompt(resume_text),
            schema=CandidateProfile,
            operation=PARSE_OPERATION,
        )
        profile = result.output
        text = embedding_text(profile)
        if not text:
            raise EmptyProfileError("no title, skills or experience extracted")
        embedded = await self._embedder.embed([text], operation=EMBED_OPERATION)

        parsed = Parsed(
            profile=profile,
            resume_text=resume_text,
            vector=embedded.vectors[0],
            audit_payload={
                "application_id": str(msg.application_id),
                "candidate_id": str(msg.candidate_id),
                "llm_model": result.usage.model,
                "llm_input_tokens": result.usage.input_tokens,
                "llm_output_tokens": result.usage.output_tokens,
                "llm_latency_ms": result.usage.latency_ms,
                "embedding_model": embedded.usage.model,
                "embedding_tokens": embedded.usage.input_tokens,
                "embedding_tokens_estimated": embedded.usage.tokens_estimated,
                # "cost_usd", or "estimated_paid_tier_cost_usd" if any call used a free tier.
                _cost_label(result.usage, embedded.usage): _total_cost(
                    result.usage.cost_usd, embedded.usage.cost_usd
                ),
            },
        )
        return await self._store(msg, parsed)

    async def _store(self, msg: ResumeParseMessage, parsed: Parsed) -> bool:
        async with self._sessionmaker.begin() as session:
            application = await session.scalar(
                select(Application).where(Application.id == msg.application_id).with_for_update()
            )
            if application is None or application.stage != ApplicationStage.RECEIVED:
                logger.info("skip application=%s: processed concurrently", msg.application_id)
                return False
            candidate = await session.get(Candidate, msg.candidate_id)
            if candidate is None:
                raise LookupError(f"candidate {msg.candidate_id} not found")
            profile = parsed.profile
            candidate.name = profile.name
            candidate.email = profile.email
            candidate.phone = profile.phone
            candidate.resume_text = parsed.resume_text
            candidate.profile = profile.model_dump(mode="json")
            candidate.embedding = parsed.vector
            candidate.embedding_model = parsed.audit_payload["embedding_model"]
            application.stage = ApplicationStage.PARSED
            audit.record(
                session,
                agency_id=msg.agency_id,
                actor=ACTOR,
                action="resume.parsed",
                payload=parsed.audit_payload,
            )
        return True

    async def mark_failed(
        self, msg: ResumeParseMessage, error: BaseException, attempt: int
    ) -> None:
        async with self._sessionmaker.begin() as session:
            application = await session.scalar(
                select(Application).where(Application.id == msg.application_id).with_for_update()
            )
            if application is None or application.stage != ApplicationStage.RECEIVED:
                return
            application.stage = ApplicationStage.PARSE_FAILED
            audit.record(
                session,
                agency_id=msg.agency_id,
                actor=ACTOR,
                action="resume.parse_failed",
                payload={
                    "application_id": str(msg.application_id),
                    "candidate_id": str(msg.candidate_id),
                    "error": type(error).__name__,
                    "transient": is_transient(error),
                    "attempts": attempt,
                },
            )


def _cost_label(*usages: Usage) -> str:
    labels = {usage.cost_label for usage in usages}
    return FREE_TIER_COST_LABEL if FREE_TIER_COST_LABEL in labels else COST_LABEL


def _total_cost(*costs: float | None) -> float | None:
    if any(cost is None for cost in costs):
        return None
    return round(sum(c for c in costs if c is not None), 8)


def _attempt(message: AbstractIncomingMessage) -> int:
    value = (message.headers or {}).get(ATTEMPT_HEADER, 1)
    return value if isinstance(value, int) and value >= 1 else 1


class Worker:
    """Consumes resume.parse and routes each message to done, a retry queue or the DLQ."""

    def __init__(self, parser: ResumeParser, channel: AbstractChannel, topology: Topology) -> None:
        self._parser = parser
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
            msg = ResumeParseMessage.model_validate_json(message.body)
        except ValidationError:
            logger.error("invalid resume.parse message %s: dead-lettered", message.message_id)
            await message.reject(requeue=False)
            return

        attempt = _attempt(message)
        try:
            await self._parser.parse(msg)
        except Exception as exc:  # classified below; nothing escapes unhandled
            try:
                await self._on_failure(msg, exc, attempt)
            except Exception:
                logger.exception("could not route failed application=%s", msg.application_id)
                with contextlib.suppress(Exception):
                    await message.reject(requeue=False)  # main queue DLX -> DLQ
                return
        await message.ack()

    async def _on_failure(self, msg: ResumeParseMessage, exc: Exception, attempt: int) -> None:
        transient = is_transient(exc)
        log_args = (msg.application_id, attempt, self._topology.max_attempts, type(exc).__name__)
        if transient and attempt < self._topology.max_attempts:
            logger.warning("retry application=%s attempt=%d/%d error=%s", *log_args)
            await publish(
                self._channel,
                self._topology,
                self._topology.retry_key(attempt),
                msg,
                message_id=str(msg.application_id),
                attempt=attempt + 1,
            )
            return
        logger.error(
            "parse_failed application=%s attempt=%d/%d error=%s", *log_args, exc_info=not transient
        )
        await self._parser.mark_failed(msg, exc, attempt)
        await publish(
            self._channel,
            self._topology,
            RESUME_PARSE_DLQ,
            msg,
            message_id=str(msg.application_id),
            attempt=attempt,
            headers={"x-error": type(exc).__name__},
        )


async def run(
    settings: Settings,
    *,
    llm: LLMProvider,
    embedder: EmbeddingProvider,
    stop: asyncio.Event,
    ready: asyncio.Event | None = None,
) -> None:
    """Consume until `stop` is set, then finish in-flight messages (bounded) and close."""
    topology = Topology.from_settings(settings)
    engine = create_engine(settings.database_url)
    connection = await aio_pika.connect_robust(
        settings.rabbitmq_url, timeout=CONNECT_TIMEOUT_SECONDS
    )
    try:
        channel = await connection.channel(on_return_raises=True)
        await channel.set_qos(prefetch_count=settings.worker_prefetch)
        await declare(channel, topology)
        parser = ResumeParser(
            sessionmaker=create_sessionmaker(engine),
            storage_dir=settings.storage_dir,
            llm=llm,
            embedder=embedder,
        )
        worker = Worker(parser, channel, topology)
        queue = await channel.get_queue(topology.queue(RESUME_PARSE))
        consumer_tag = await queue.consume(worker.handle)
        logger.info(
            "consuming %s (prefetch=%d, model=%s)",
            queue.name,
            settings.worker_prefetch,
            llm.model,
        )
        if ready is not None:
            ready.set()
        await stop.wait()

        logger.info("shutting down: finishing in-flight messages")
        await queue.cancel(consumer_tag)
        try:
            await asyncio.wait_for(worker.wait_idle(), SHUTDOWN_GRACE_SECONDS)
        except TimeoutError:
            logger.warning("shutdown grace period over; unacked messages will be redelivered")
    finally:
        await connection.close()
        await engine.dispose()


async def main() -> None:
    settings = get_settings()
    tracer = Tracer.from_settings(settings)
    try:
        llm = create_llm(settings, tracer)
        embedder = create_embedder(settings, tracer)
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await run(settings, llm=llm, embedder=embedder, stop=stop)
    finally:
        tracer.shutdown()  # flushes pending Langfuse events


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(main())
