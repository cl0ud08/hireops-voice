"""The approval.resume worker: a recruiter decided in Slack -> resume the screening_pipeline.

    uv run --project backend python -m hireops.workers.approval_resume

The decision is read from the approvals table (the graph does it again in `await_approval`);
the message only says which approval to look at. Resuming is idempotent: a thread no longer
waiting on that approval is left alone, so redeliveries are harmless.

Catch-up at startup: a decision recorded but never resumed (the API crashed between its commit
and the publish, or the message was dead-lettered) is resumed before consuming starts. That
covers every gap between "decided" and "applied" without an outbox table.
"""

import asyncio
import logging
import signal

from aio_pika.abc import AbstractChannel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hireops.agent.pipeline import LazyPipeline, PipelineError
from hireops.core.config import Settings, get_settings
from hireops.db import audit
from hireops.db.models import Application, ApplicationStage, Approval, ApprovalStatus
from hireops.workers.broker import APPROVAL_RESUME, ApprovalResumeMessage, Topology
from hireops.workers.consumer import serve

logger = logging.getLogger(__name__)

ACTOR = "worker:approval.resume"


class ApprovalResumer:
    def __init__(
        self, *, sessionmaker: async_sessionmaker[AsyncSession], pipeline: LazyPipeline
    ) -> None:
        self._sessionmaker = sessionmaker
        self._pipeline = pipeline

    async def process(self, msg: ApprovalResumeMessage) -> None:
        async with self._sessionmaker() as session:
            approval = await session.get(Approval, msg.approval_id)
        if approval is None or approval.application_id != msg.application_id:
            raise PipelineError(f"approval {msg.approval_id} not found for this application")
        if approval.status == ApprovalStatus.PENDING:
            raise PipelineError(f"approval {msg.approval_id} is not decided")
        pipeline = await self._pipeline.get()
        resumed = await pipeline.resume(msg.application_id, msg.approval_id)
        logger.info(
            "approval=%s application=%s decision=%s resumed=%s",
            msg.approval_id,
            msg.application_id,
            approval.status,
            resumed,
        )

    async def mark_failed(
        self, msg: ApprovalResumeMessage, error: BaseException, attempt: int
    ) -> None:
        """No stage to change (the application keeps waiting); record why, for a human."""
        async with self._sessionmaker.begin() as session:
            audit.record(
                session,
                agency_id=msg.agency_id,
                actor=ACTOR,
                action="approval.resume_failed",
                payload={
                    "approval_id": str(msg.approval_id),
                    "application_id": str(msg.application_id),
                    "error": type(error).__name__,
                    "attempts": attempt,
                },
            )

    async def catch_up(self) -> int:
        """Resume every decided approval whose application still waits. Returns how many."""
        async with self._sessionmaker() as session:
            rows = (
                await session.execute(
                    select(Approval.id, Approval.application_id)
                    .join(Application, Application.id == Approval.application_id)
                    .where(
                        Approval.status != ApprovalStatus.PENDING,
                        Application.stage == ApplicationStage.AWAITING_CALL_APPROVAL,
                    )
                    .order_by(Approval.decided_at)
                )
            ).all()
        resumed = 0
        for approval_id, application_id in rows:
            try:
                pipeline = await self._pipeline.get()
                if await pipeline.resume(application_id, approval_id):
                    resumed += 1
            except Exception:  # one bad thread must not block the others or the worker
                logger.exception("catch-up failed approval=%s", approval_id)
        if rows:
            logger.info("catch-up: %d of %d decided approval(s) resumed", resumed, len(rows))
        return resumed


async def run(
    settings: Settings, *, stop: asyncio.Event, ready: asyncio.Event | None = None
) -> None:
    """Catch up, then consume approval.resume until `stop` is set."""
    pipelines: list[LazyPipeline] = []

    def make_processor(
        sessionmaker: async_sessionmaker, channel: AbstractChannel, topology: Topology
    ) -> ApprovalResumer:
        pipeline = LazyPipeline(settings.database_url, sessionmaker)
        pipelines.append(pipeline)
        return ApprovalResumer(sessionmaker=sessionmaker, pipeline=pipeline)

    async def before_consume(processor: ApprovalResumer) -> None:
        await processor.catch_up()

    try:
        await serve(
            settings,
            job=APPROVAL_RESUME,
            model=ApprovalResumeMessage,
            make_processor=make_processor,
            before_consume=before_consume,
            stop=stop,
            ready=ready,
        )
    finally:
        for pipeline in pipelines:
            await pipeline.aclose()


async def main() -> None:
    settings = get_settings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await run(settings, stop=stop)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    asyncio.run(main())
