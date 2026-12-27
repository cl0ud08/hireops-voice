"""The `screening_pipeline` graph from the shortlist on (SPEC §4, Phase 3).

    load_context -> create_approval(call) -> await_approval [interrupt] -> record_decision

One thread per application (thread_id = application id), checkpointed in Postgres, so a run
waiting for a recruiter survives restarts of the API and the workers. Scoring runs earlier in
the application.score worker; a recruiter's shortlist request starts these threads.

LangGraph re-runs a node from its start when it resumes, so:
- `create_approval` is idempotent: it reuses the application's pending approval;
- `await_approval` does nothing but `interrupt()` and read the decision. It reads the decision
  from the approvals table, never from the resume value, and refuses a resume for another
  approval. Keep exactly one `interrupt()` in it: resumes are matched by position, so changing
  that while threads wait would break them.

Phase 3 stops after the decision (`call_approved` / `call_rejected`); Phase 7b adds place_call.
"""

import asyncio
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from typing import Any, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hireops.agent.checkpoint import open_checkpointer
from hireops.db import audit
from hireops.db.models import (
    Application,
    ApplicationStage,
    Approval,
    ApprovalAction,
    ApprovalStatus,
)

ACTOR = "agent:screening_pipeline"
DURABILITY = "sync"  # checkpoint written before the next step: nothing is lost on a crash


class PipelineError(Exception):
    """The application cannot go through this step (wrong stage, unknown approval)."""


class PipelineState(TypedDict, total=False):
    application_id: str
    agency_id: str
    approval_id: str
    decision: str  # approved | rejected
    decided_by: str


@dataclass(frozen=True)
class PipelineContext:
    sessionmaker: async_sessionmaker[AsyncSession]


def thread_config(application_id: uuid.UUID | str) -> dict[str, Any]:
    return {"configurable": {"thread_id": str(application_id)}}


# --- nodes -----------------------------------------------------------------------------------


async def load_context(state: PipelineState, runtime: Runtime[PipelineContext]) -> dict:
    async with runtime.context.sessionmaker() as session:
        application = await session.get(Application, uuid.UUID(state["application_id"]))
    if application is None:
        raise PipelineError(f"application {state['application_id']} not found")
    return {"agency_id": str(application.agency_id)}


async def create_approval(state: PipelineState, runtime: Runtime[PipelineContext]) -> dict:
    """Reuse the pending call approval, or create one and move the application to waiting."""
    application_id = uuid.UUID(state["application_id"])
    async with runtime.context.sessionmaker.begin() as session:
        application = await session.scalar(
            select(Application).where(Application.id == application_id).with_for_update()
        )
        pending = await session.scalar(
            select(Approval).where(
                Approval.application_id == application_id,
                Approval.action == ApprovalAction.CALL,
                Approval.status == ApprovalStatus.PENDING,
            )
        )
        if pending is not None:
            return {"approval_id": str(pending.id)}
        if application is None or application.stage != ApplicationStage.SCORED:
            stage = application and application.stage
            raise PipelineError(f"application {application_id} is {stage}, not scored")
        approval = Approval(
            id=uuid.uuid4(),
            agency_id=application.agency_id,
            application_id=application_id,
            action=ApprovalAction.CALL,
        )
        session.add(approval)
        application.stage = ApplicationStage.AWAITING_CALL_APPROVAL
        audit.record(
            session,
            agency_id=application.agency_id,
            actor=ACTOR,
            action="approval.requested",
            payload={
                "approval_id": str(approval.id),
                "application_id": str(application_id),
                "approval_action": ApprovalAction.CALL.value,
            },
        )
    return {"approval_id": str(approval.id)}


async def await_approval(state: PipelineState, runtime: Runtime[PipelineContext]) -> dict:
    resumed = interrupt({"approval_id": state["approval_id"], "action": ApprovalAction.CALL.value})
    if not isinstance(resumed, dict) or resumed.get("approval_id") != state["approval_id"]:
        raise PipelineError(f"resume for another approval: {resumed!r}")
    async with runtime.context.sessionmaker() as session:
        approval = await session.get(Approval, uuid.UUID(state["approval_id"]))
    if approval is None or approval.status == ApprovalStatus.PENDING:
        raise PipelineError(f"approval {state['approval_id']} is not decided")
    return {"decision": approval.status, "decided_by": approval.decided_by}


async def record_decision(state: PipelineState, runtime: Runtime[PipelineContext]) -> dict:
    stage = (
        ApplicationStage.CALL_APPROVED
        if state["decision"] == ApprovalStatus.APPROVED
        else ApplicationStage.CALL_REJECTED
    )
    async with runtime.context.sessionmaker.begin() as session:
        application = await session.scalar(
            select(Application)
            .where(Application.id == uuid.UUID(state["application_id"]))
            .with_for_update()
        )
        if application is None or application.stage != ApplicationStage.AWAITING_CALL_APPROVAL:
            return {}  # already applied (this node re-ran after a crash)
        application.stage = stage
        audit.record(
            session,
            agency_id=application.agency_id,
            actor=ACTOR,
            action="approval.applied",
            payload={
                "approval_id": state["approval_id"],
                "application_id": state["application_id"],
                "decision": state["decision"],
                "stage": stage.value,
            },
        )
    return {}


def build_graph(checkpointer: BaseCheckpointSaver):  # noqa: ANN201 (compiled graph type)
    graph = StateGraph(PipelineState, context_schema=PipelineContext)
    graph.add_node("load_context", load_context)
    graph.add_node("create_approval", create_approval)
    graph.add_node("await_approval", await_approval)
    graph.add_node("record_decision", record_decision)
    graph.add_edge(START, "load_context")
    graph.add_edge("load_context", "create_approval")
    graph.add_edge("create_approval", "await_approval")
    graph.add_edge("await_approval", "record_decision")
    graph.add_edge("record_decision", END)
    return graph.compile(checkpointer=checkpointer, name="screening_pipeline")


# --- running ---------------------------------------------------------------------------------


class Pipeline:
    """Start and resume `screening_pipeline` threads."""

    def __init__(
        self,
        checkpointer: BaseCheckpointSaver,
        sessionmaker: async_sessionmaker[AsyncSession],
    ) -> None:
        self.graph = build_graph(checkpointer)
        self._context = PipelineContext(sessionmaker=sessionmaker)

    async def waiting_for(self, application_id: uuid.UUID | str) -> str | None:
        """The approval id this application's thread is waiting on, if it is waiting."""
        snapshot = await self.graph.aget_state(thread_config(application_id))
        for item in snapshot.interrupts:
            if isinstance(item.value, dict) and "approval_id" in item.value:
                return item.value["approval_id"]
        return None

    async def start(self, application_id: uuid.UUID | str) -> str:
        """Run the thread to the approval interrupt; returns the approval id. Idempotent."""
        waiting = await self.waiting_for(application_id)
        if waiting is not None:
            return waiting
        await self.graph.ainvoke(
            {"application_id": str(application_id)},
            thread_config(application_id),
            context=self._context,
            durability=DURABILITY,
        )
        waiting = await self.waiting_for(application_id)
        if waiting is None:
            raise PipelineError(f"application {application_id} did not reach an approval")
        return waiting

    async def resume(self, application_id: uuid.UUID | str, approval_id: uuid.UUID | str) -> bool:
        """Resume a thread waiting on `approval_id` (decided in the database). False if the
        thread is not waiting on it (already resumed, or another approval): nothing happens."""
        if await self.waiting_for(application_id) != str(approval_id):
            return False
        await self.graph.ainvoke(
            Command(resume={"approval_id": str(approval_id)}),
            thread_config(application_id),
            context=self._context,
            durability=DURABILITY,
        )
        return True


class LazyPipeline:
    """Opens the checkpointer on first use, so the API and workers start (and /health can
    report it) while Postgres is down. One instance per process; `aclose()` on shutdown.
    `get_ats_write()` builds the Phase 5 `ats_write` graph on the same checkpointer."""

    def __init__(self, database_url: str, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._database_url = database_url
        self._sessionmaker = sessionmaker
        self._stack = AsyncExitStack()
        self._checkpointer: BaseCheckpointSaver | None = None
        self._pipeline: Pipeline | None = None
        self._ats_write: Any = None
        self._lock = asyncio.Lock()

    async def _get_checkpointer(self) -> BaseCheckpointSaver:
        if self._checkpointer is None:
            async with self._lock:
                if self._checkpointer is None:
                    self._checkpointer = await self._stack.enter_async_context(
                        open_checkpointer(self._database_url)
                    )
        return self._checkpointer

    async def get(self) -> Pipeline:
        if self._pipeline is None:
            self._pipeline = Pipeline(await self._get_checkpointer(), self._sessionmaker)
        return self._pipeline

    async def get_ats_write(self, ats: Any) -> Any:
        """The `ats_write` pipeline (hireops.agent.ats_write), using `ats` for MCP calls."""
        from hireops.agent.ats_write import AtsWritePipeline  # imports this module

        if self._ats_write is None:
            self._ats_write = AtsWritePipeline(
                await self._get_checkpointer(), self._sessionmaker, ats
            )
        return self._ats_write

    async def aclose(self) -> None:
        self._pipeline = None
        self._ats_write = None
        self._checkpointer = None
        await self._stack.aclose()
