"""The resume.parse worker: PDF text -> CandidateProfile (LLM) -> embedding -> stage `parsed`.

Run it with `uv run --project backend python -m hireops.workers.resume_parse`.

Failure handling is shared by every job queue (workers/consumer.py): transient failures are
retried after a delay, permanent ones (unreadable PDF, no text, too long, refusal, truncated
output, 4xx, any unexpected error) and exhausted retries set `parse_failed`, write a
`resume.parse_failed` audit entry and go to the DLQ.

Processing is idempotent: an application that is no longer in stage `received` is skipped, and
the final update re-checks the stage under a row lock. After a successful parse, the worker
queues `application.score`; if that publish fails, the parse message is retried, finds the
application already `parsed`, and queues scoring again (the scorer is idempotent too).
"""

import asyncio
import logging
import signal
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from aio_pika.abc import AbstractChannel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from hireops.core import storage
from hireops.core.config import Settings, get_settings
from hireops.core.llm import (
    EmbeddingProvider,
    LLMProvider,
    Tracer,
    cost_label,
    create_embedder,
    create_llm,
    total_cost,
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
from hireops.workers.broker import (
    APPLICATION_SCORE,
    RESUME_PARSE,
    ApplicationScoreMessage,
    ResumeParseMessage,
    Topology,
    publish,
)
from hireops.workers.consumer import is_transient, serve

logger = logging.getLogger(__name__)

ACTOR = "worker:resume_parse"

__all__ = ["ResumeParser", "is_transient", "run"]


class EmptyProfileError(Exception):
    """The model found nothing to match on (no title, skills, roles...): permanent."""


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
        on_parsed: Callable[[ResumeParseMessage], Awaitable[None]] | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._storage_dir = storage_dir
        self._llm = llm
        self._embedder = embedder
        self._on_parsed = on_parsed

    async def process(self, msg: ResumeParseMessage) -> None:
        """Parse, then hand the application on to scoring (also after a redelivery)."""
        await self.parse(msg)
        if self._on_parsed is not None:
            if await self._stage(msg.application_id) == ApplicationStage.PARSED:
                await self._on_parsed(msg)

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
                cost_label(result.usage, embedded.usage): total_cost(result.usage, embedded.usage),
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


async def run(
    settings: Settings,
    *,
    llm: LLMProvider,
    embedder: EmbeddingProvider,
    stop: asyncio.Event,
    ready: asyncio.Event | None = None,
) -> None:
    """Consume resume.parse until `stop` is set (see workers/consumer.serve)."""

    def make_processor(
        sessionmaker: async_sessionmaker, channel: AbstractChannel, topology: Topology
    ) -> ResumeParser:
        async def queue_scoring(msg: ResumeParseMessage) -> None:
            await publish(
                channel,
                topology,
                APPLICATION_SCORE,
                ApplicationScoreMessage(application_id=msg.application_id, agency_id=msg.agency_id),
                message_id=str(msg.application_id),
            )

        return ResumeParser(
            sessionmaker=sessionmaker,
            storage_dir=settings.storage_dir,
            llm=llm,
            embedder=embedder,
            on_parsed=queue_scoring,
        )

    await serve(
        settings,
        job=RESUME_PARSE,
        model=ResumeParseMessage,
        make_processor=make_processor,
        stop=stop,
        ready=ready,
        describe=f", model={llm.model}",
    )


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
