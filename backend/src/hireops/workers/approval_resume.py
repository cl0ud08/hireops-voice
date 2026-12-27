"""The approval.resume worker: a recruiter decided in Slack -> resume the waiting graph.

`call` approvals resume the application's `screening_pipeline` thread; `ats_write` approvals
(Phase 5) resume their `ats_write` thread, which then writes to the ATS through MCP (so this
worker needs the MCP ATS server running, and MCP_AGENT_SECRET).

    uv run --project backend python -m hireops.workers.approval_resume

The decision is read from the approvals table (the graph does it again in `await_approval`);
the message only says which approval to look at. Resuming is idempotent: a thread no longer
waiting on that approval is left alone, so redeliveries are harmless.

Catch-up at startup: a decision recorded but never resumed (the API crashed between its commit
and the publish, or the message was dead-lettered) is resumed before consuming starts. That
covers every gap between "decided" and "applied" without an outbox table. For `ats_write`,
that is every decided approval whose thread has not recorded `ats_write.finished`, including
one whose MCP call failed earlier (the thread continues from the failed step).
"""

import asyncio
import logging
import signal

from aio_pika.abc import AbstractChannel
from sqlalchemy import Text, exists, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hireops.agent.ats_client import AtsClient
from hireops.agent.ats_write import FINISHED
from hireops.agent.pipeline import LazyPipeline, PipelineError
from hireops.core.config import Settings, get_settings
from hireops.db import audit
from hireops.db.models import (
    Application,
    ApplicationStage,
    Approval,
    ApprovalAction,
    ApprovalStatus,
    AuditLog,
)
from hireops.workers.broker import APPROVAL_RESUME, ApprovalResumeMessage, Topology
from hireops.workers.consumer import serve

logger = logging.getLogger(__name__)

ACTOR = "worker:approval.resume"


class ApprovalResumer:
    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        pipeline: LazyPipeline,
        ats: AtsClient,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._pipeline = pipeline
        self._ats = ats

    async def _resume(self, approval: Approval) -> bool:
        if approval.action == ApprovalAction.ATS_WRITE:
            ats_write = await self._pipeline.get_ats_write(self._ats)
            return await ats_write.resume(approval.id)
        pipeline = await self._pipeline.get()
        return await pipeline.resume(approval.application_id, approval.id)

    async def process(self, msg: ApprovalResumeMessage) -> None:
        async with self._sessionmaker() as session:
            approval = await session.get(Approval, msg.approval_id)
        if approval is None or approval.application_id != msg.application_id:
            raise PipelineError(f"approval {msg.approval_id} not found for this application")
        if approval.status == ApprovalStatus.PENDING:
            raise PipelineError(f"approval {msg.approval_id} is not decided")
        resumed = await self._resume(approval)
        logger.info(
            "approval=%s action=%s application=%s decision=%s resumed=%s",
            msg.approval_id,
            approval.action,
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
        finished = exists().where(
            AuditLog.action == FINISHED,
            AuditLog.payload["approval_id"].astext == Approval.id.cast(Text),
        )
        async with self._sessionmaker() as session:
            calls = (
                await session.scalars(
                    select(Approval)
                    .join(Application, Application.id == Approval.application_id)
                    .where(
                        Approval.action == ApprovalAction.CALL,
                        Approval.status != ApprovalStatus.PENDING,
                        Application.stage == ApplicationStage.AWAITING_CALL_APPROVAL,
                    )
                    .order_by(Approval.decided_at)
                )
            ).all()
            writes = (
                await session.scalars(
                    select(Approval)
                    .where(
                        Approval.action == ApprovalAction.ATS_WRITE,
                        Approval.status != ApprovalStatus.PENDING,
                        ~finished,
                    )
                    .order_by(Approval.decided_at)
                )
            ).all()
        rows = [*calls, *writes]
        resumed = 0
        for approval in rows:
            try:
                if await self._resume(approval):
                    resumed += 1
            except Exception:  # one bad thread must not block the others or the worker
                logger.exception("catch-up failed approval=%s", approval.id)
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
        return ApprovalResumer(
            sessionmaker=sessionmaker, pipeline=pipeline, ats=AtsClient(settings)
        )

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
