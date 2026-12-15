"""The application.score worker: parsed application -> scoring graph -> stage `scored`.

Run it with `uv run --project backend python -m hireops.workers.application_score`.

The resume.parse worker queues every parsed application here. The first application scored for
a job extracts the job's requirement list and stores it on the job (under a row lock, so
concurrent workers extract it once); every later application for that job reuses it.

Failure handling is shared by every job queue (workers/consumer.py): transient failures
(rate limits, timeouts, malformed output, database errors) are retried after a delay;
permanent ones (no resume text, refusal, truncated output) and exhausted retries set
`score_failed`, write an `application.score_failed` audit entry and go to the DLQ.

Idempotent: an application that is no longer `parsed` is skipped, and the final update
re-checks the stage under a row lock.
"""

import asyncio
import logging
import signal
import uuid
from dataclasses import dataclass

from aio_pika.abc import AbstractChannel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from hireops.agent.scoring import JobInput, ScoringResult, extract_requirements, score_application
from hireops.core.config import Settings, get_settings
from hireops.core.llm import LLMProvider, Tracer, cost_label, create_llm, total_cost
from hireops.core.scoring import Requirement, ScoringError
from hireops.db import audit
from hireops.db.models import Application, ApplicationStage, Candidate, Job
from hireops.workers.broker import APPLICATION_SCORE, ApplicationScoreMessage, Topology
from hireops.workers.consumer import is_transient, serve

logger = logging.getLogger(__name__)

ACTOR = "worker:application_score"

__all__ = ["ApplicationScorer", "is_transient", "run"]


@dataclass(frozen=True)
class Context:
    job_id: uuid.UUID
    job: JobInput
    resume_text: str


class ApplicationScorer:
    """One message's work, independent of RabbitMQ."""

    def __init__(self, *, sessionmaker: async_sessionmaker, llm: LLMProvider) -> None:
        self._sessionmaker = sessionmaker
        self._llm = llm

    async def process(self, msg: ApplicationScoreMessage) -> None:
        await self.score(msg)

    async def score(self, msg: ApplicationScoreMessage) -> bool:
        """Score and store. Returns False when skipped (unknown or not `parsed`)."""
        context = await self._load(msg.application_id)
        if context is None:
            return False
        requirements = await self._requirements(context, msg.agency_id)
        result = await score_application(
            self._llm, job=context.job, resume_text=context.resume_text, requirements=requirements
        )
        return await self._store(msg, context, result)

    async def _load(self, application_id: uuid.UUID) -> Context | None:
        async with self._sessionmaker() as session:
            row = (
                await session.execute(
                    select(Application.stage, Job, Candidate.resume_text)
                    .join(Job, Job.id == Application.job_id)
                    .join(Candidate, Candidate.id == Application.candidate_id)
                    .where(Application.id == application_id)
                )
            ).one_or_none()
        if row is None or row.stage != ApplicationStage.PARSED:
            logger.info("skip application=%s stage=%s", application_id, row and row.stage)
            return None
        if not row.resume_text:
            raise ScoringError("candidate has no resume text")
        job: Job = row.Job
        return Context(
            job_id=job.id,
            job=JobInput(
                title=job.title,
                jd_text=job.jd_text,
                must_haves=list(job.must_haves or []),
                nice_to_haves=list(job.nice_to_haves or []),
            ),
            resume_text=row.resume_text,
        )

    async def _requirements(self, context: Context, agency_id: uuid.UUID) -> list[Requirement]:
        """The job's stored requirement list, extracted and stored on first use.

        The job row stays locked during the (single) extraction call, so concurrent scorers
        for the same job wait and then reuse the stored list instead of extracting their own.
        """
        async with self._sessionmaker.begin() as session:
            job = await session.scalar(
                select(Job).where(Job.id == context.job_id).with_for_update()
            )
            if job is None:
                raise LookupError(f"job {context.job_id} not found")
            if job.requirements:
                return [Requirement.model_validate(r) for r in job.requirements]
            requirements, call = await extract_requirements(self._llm, context.job)
            job.requirements = [r.model_dump(mode="json") for r in requirements]
            job.requirements_model = call.usage.model
            audit.record(
                session,
                agency_id=agency_id,
                actor=ACTOR,
                action="job.requirements_extracted",
                payload={
                    "job_id": str(job.id),
                    "requirements": len(requirements),
                    "from_jd": sum(r.source == "jd" for r in requirements),
                    "llm_model": call.usage.model,
                    "llm_input_tokens": call.usage.input_tokens,
                    "llm_output_tokens": call.usage.output_tokens,
                    "llm_latency_ms": call.usage.latency_ms,
                    cost_label(call.usage): total_cost(call.usage),
                },
            )
            return requirements

    async def _store(
        self, msg: ApplicationScoreMessage, context: Context, result: ScoringResult
    ) -> bool:
        usages = [c.usage for c in result.calls]
        async with self._sessionmaker.begin() as session:
            application = await session.scalar(
                select(Application).where(Application.id == msg.application_id).with_for_update()
            )
            if application is None or application.stage != ApplicationStage.PARSED:
                logger.info("skip application=%s: processed concurrently", msg.application_id)
                return False
            rationale = result.rationale
            application.score = rationale.score
            application.rationale = rationale.model_dump(mode="json")
            application.stage = ApplicationStage.SCORED
            audit.record(
                session,
                agency_id=msg.agency_id,
                actor=ACTOR,
                action="application.scored",
                payload={
                    "application_id": str(msg.application_id),
                    "job_id": str(context.job_id),
                    "score": rationale.score,
                    "llm_model": rationale.model,
                    "prompt_version": rationale.prompt_version,
                    "llm_calls": [c.operation for c in result.calls],
                    "llm_input_tokens": sum(u.input_tokens for u in usages),
                    "llm_output_tokens": sum(u.output_tokens for u in usages),
                    "llm_latency_ms": sum(u.latency_ms for u in usages),
                    "quote_stats": rationale.quote_stats.model_dump(),
                    cost_label(*usages): total_cost(*usages),
                },
            )
        return True

    async def mark_failed(
        self, msg: ApplicationScoreMessage, error: BaseException, attempt: int
    ) -> None:
        async with self._sessionmaker.begin() as session:
            application = await session.scalar(
                select(Application).where(Application.id == msg.application_id).with_for_update()
            )
            if application is None or application.stage != ApplicationStage.PARSED:
                return
            application.stage = ApplicationStage.SCORE_FAILED
            audit.record(
                session,
                agency_id=msg.agency_id,
                actor=ACTOR,
                action="application.score_failed",
                payload={
                    "application_id": str(msg.application_id),
                    "error": type(error).__name__,
                    "transient": is_transient(error),
                    "attempts": attempt,
                },
            )


async def run(
    settings: Settings,
    *,
    llm: LLMProvider,
    stop: asyncio.Event,
    ready: asyncio.Event | None = None,
) -> None:
    """Consume application.score until `stop` is set (see workers/consumer.serve)."""

    def make_processor(
        sessionmaker: async_sessionmaker, channel: AbstractChannel, topology: Topology
    ) -> ApplicationScorer:
        return ApplicationScorer(sessionmaker=sessionmaker, llm=llm)

    await serve(
        settings,
        job=APPLICATION_SCORE,
        model=ApplicationScoreMessage,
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
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stop.set)
        await run(settings, llm=llm, stop=stop)
    finally:
        tracer.shutdown()  # flushes pending Langfuse events


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(main())
