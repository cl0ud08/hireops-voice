"""The `ats_write` graph (SPEC §4, amended 2026-12-27): one approved write to the ATS, via MCP.

    load_context -> await_approval [interrupt] -> write_ats (MCP) -> record_result
                                              \\-> record_result (rejected)

One checkpointed thread per approval (thread id `ats_write:<approval id>`). `propose()`
creates the pending `ats_write` approval for one exact tool call, starts the thread (it stops
at the interrupt) and posts the proposal to Slack. A recruiter's click is recorded by the Slack
callback; the `approval.resume` worker resumes the thread, which reads the decision from the
approvals table. Only then does `write_ats` call the MCP server, which checks the approval
again. Phase 7c's `build_scorecard` will call `propose()`; in Phase 5 the development CLI does.

Restart safety:
- `await_approval` holds exactly one `interrupt()` (resumes are matched by position).
- If `write_ats` fails (MCP server down), the thread keeps its place; `resume()` continues it.
  If it crashed after the MCP call succeeded, the repeat returns the stored result: the server
  never writes twice for one approval.
- `record_result` writes its audit entry once.
"""

import logging
import uuid
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime
from langgraph.types import Command, interrupt
from slack_sdk.web.async_client import AsyncWebClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hireops.agent.ats_client import AGENT, AtsClient, AtsRefused
from hireops.agent.pipeline import DURABILITY
from hireops.db import audit
from hireops.db.approvals import ats_write_entry
from hireops.db.models import (
    Application,
    Approval,
    ApprovalAction,
    ApprovalStatus,
    AuditLog,
)
from hireops.integrations.slack import ats_write_message
from hireops.mcp_ats.schemas import WRITE_TOOLS, WriteArgs, write_payload

logger = logging.getLogger(__name__)

ACTOR = AGENT  # how this graph appears in audit_log and to the MCP server
FINISHED = "ats_write.finished"


class AtsWriteError(Exception):
    """The proposal or the thread is not in a state this step can handle."""


class AtsWriteState(TypedDict, total=False):
    approval_id: str
    application_id: str
    agency_id: str
    tool: str
    decision: str  # approved | rejected
    outcome: str  # written | refused | rejected
    reason: str  # refusal reason code, when refused
    result: dict[str, Any]


@dataclass(frozen=True)
class AtsWriteContext:
    sessionmaker: async_sessionmaker[AsyncSession]
    ats: AtsClient


def thread_config(approval_id: uuid.UUID | str) -> dict[str, Any]:
    return {"configurable": {"thread_id": f"ats_write:{approval_id}"}}


async def _approval(runtime: Runtime[AtsWriteContext], approval_id: str) -> Approval:
    async with runtime.context.sessionmaker() as session:
        approval = await session.get(Approval, uuid.UUID(approval_id))
    if approval is None or approval.action != ApprovalAction.ATS_WRITE or not approval.payload:
        raise AtsWriteError(f"approval {approval_id} is not an ats_write approval")
    return approval


# --- nodes -------------------------------------------------------------------------------------


async def load_context(state: AtsWriteState, runtime: Runtime[AtsWriteContext]) -> dict:
    approval = await _approval(runtime, state["approval_id"])
    return {
        "application_id": str(approval.application_id),
        "agency_id": str(approval.agency_id),
        "tool": approval.payload["tool"],
    }


async def await_approval(state: AtsWriteState, runtime: Runtime[AtsWriteContext]) -> dict:
    resumed = interrupt(
        {"approval_id": state["approval_id"], "action": ApprovalAction.ATS_WRITE.value}
    )
    if not isinstance(resumed, dict) or resumed.get("approval_id") != state["approval_id"]:
        raise AtsWriteError(f"resume for another approval: {resumed!r}")
    approval = await _approval(runtime, state["approval_id"])
    if approval.status == ApprovalStatus.PENDING:
        raise AtsWriteError(f"approval {state['approval_id']} is not decided")
    return {"decision": approval.status}


def after_decision(state: AtsWriteState) -> Literal["write_ats", "record_result"]:
    return "write_ats" if state["decision"] == ApprovalStatus.APPROVED else "record_result"


async def write_ats(state: AtsWriteState, runtime: Runtime[AtsWriteContext]) -> dict:
    """The one MCP call the recruiter approved, with the approval id; the server checks both."""
    approval = await _approval(runtime, state["approval_id"])
    arguments = dict(approval.payload["arguments"]) | {"approval_id": state["approval_id"]}
    try:
        result = await runtime.context.ats.call(approval.payload["tool"], arguments)
    except AtsRefused as exc:  # permanent (e.g. the stage moved on): record it, don't retry
        logger.warning("ats_write refused approval=%s: %s", state["approval_id"], exc)
        return {"outcome": "refused", "reason": exc.reason.value}
    return {"outcome": "written", "result": result}


async def record_result(state: AtsWriteState, runtime: Runtime[AtsWriteContext]) -> dict:
    outcome = state.get("outcome") or "rejected"
    async with runtime.context.sessionmaker.begin() as session:
        done = await session.scalar(
            select(AuditLog.id).where(
                AuditLog.action == FINISHED,
                AuditLog.payload["approval_id"].astext == state["approval_id"],
            )
        )
        if done is None:  # this node may re-run after a crash
            audit.record(
                session,
                agency_id=uuid.UUID(state["agency_id"]),
                actor=ACTOR,
                action=FINISHED,
                payload={
                    "approval_id": state["approval_id"],
                    "application_id": state["application_id"],
                    "tool": state["tool"],
                    "decision": state["decision"],
                    "outcome": outcome,
                    **({"reason": state["reason"]} if "reason" in state else {}),
                },
            )
    return {"outcome": outcome}


def build_graph(checkpointer: BaseCheckpointSaver):  # noqa: ANN201 (compiled graph type)
    graph = StateGraph(AtsWriteState, context_schema=AtsWriteContext)
    graph.add_node("load_context", load_context)
    graph.add_node("await_approval", await_approval)
    graph.add_node("write_ats", write_ats)
    graph.add_node("record_result", record_result)
    graph.add_edge(START, "load_context")
    graph.add_edge("load_context", "await_approval")
    graph.add_conditional_edges("await_approval", after_decision)
    graph.add_edge("write_ats", "record_result")
    graph.add_edge("record_result", END)
    return graph.compile(checkpointer=checkpointer, name="ats_write")


# --- running -----------------------------------------------------------------------------------


class AtsWritePipeline:
    """Start and resume `ats_write` threads."""

    def __init__(
        self,
        checkpointer: BaseCheckpointSaver,
        sessionmaker: async_sessionmaker[AsyncSession],
        ats: AtsClient,
    ) -> None:
        self.graph = build_graph(checkpointer)
        self._context = AtsWriteContext(sessionmaker=sessionmaker, ats=ats)

    async def _invoke(self, value: Any, approval_id: uuid.UUID | str) -> dict[str, Any]:
        return await self.graph.ainvoke(
            value, thread_config(approval_id), context=self._context, durability=DURABILITY
        )

    async def waiting(self, approval_id: uuid.UUID | str) -> bool:
        snapshot = await self.graph.aget_state(thread_config(approval_id))
        return any(
            isinstance(i.value, dict) and i.value.get("approval_id") == str(approval_id)
            for i in snapshot.interrupts
        )

    async def start(self, approval_id: uuid.UUID | str) -> None:
        """Run the thread to the approval interrupt. Idempotent."""
        if await self.waiting(approval_id):
            return
        await self._invoke({"approval_id": str(approval_id)}, approval_id)
        if not await self.waiting(approval_id):
            raise AtsWriteError(f"approval {approval_id} did not reach the interrupt")

    async def resume(self, approval_id: uuid.UUID | str) -> bool:
        """Resume a thread waiting on this (decided) approval, or continue one whose write
        failed earlier. False when there is nothing to do (finished, or never started)."""
        if await self.waiting(approval_id):
            await self._invoke(Command(resume={"approval_id": str(approval_id)}), approval_id)
            return True
        snapshot = await self.graph.aget_state(thread_config(approval_id))
        if snapshot.next:  # a node failed after the decision: continue from it
            await self._invoke(None, approval_id)
            return True
        return False


# --- proposing ---------------------------------------------------------------------------------


async def create_proposal(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    tool: str,
    args: WriteArgs,
    actor: str,
) -> uuid.UUID:
    """A pending `ats_write` approval for exactly this call, with its audit entry."""
    payload = write_payload(tool, args)
    async with sessionmaker.begin() as session:
        application = await session.get(Application, args.application_id)
        if application is None:
            raise AtsWriteError(f"no application {args.application_id}")
        pending = await session.scalar(
            select(Approval.id).where(
                Approval.application_id == application.id,
                Approval.action == ApprovalAction.ATS_WRITE,
                Approval.status == ApprovalStatus.PENDING,
            )
        )
        if pending is not None:
            raise AtsWriteError(
                f"application {application.id} already has a pending ATS write ({pending})"
            )
        approval = Approval(
            id=uuid.uuid4(),
            agency_id=application.agency_id,
            application_id=application.id,
            action=ApprovalAction.ATS_WRITE,
            payload=payload,
        )
        session.add(approval)
        audit.record(
            session,
            agency_id=application.agency_id,
            actor=actor,
            action="approval.requested",
            payload={
                "approval_id": str(approval.id),
                "application_id": str(application.id),
                "approval_action": ApprovalAction.ATS_WRITE.value,
                "tool": tool,
            },
        )
    return approval.id


async def post_proposal(
    sessionmaker: async_sessionmaker[AsyncSession],
    slack: AsyncWebClient,
    channel: str,
    approval_id: uuid.UUID,
    *,
    actor: str,
) -> str:
    """Post a pending proposal to Slack (once); returns the message ts."""
    async with sessionmaker() as session:
        approval = await session.get(Approval, approval_id)
        entry = await ats_write_entry(session, approval_id)
    if approval is None or entry is None:
        raise AtsWriteError(f"approval {approval_id} is not an ats_write approval")
    if approval.status != ApprovalStatus.PENDING:
        raise AtsWriteError(f"approval {approval_id} is already {approval.status}")
    if approval.slack_ts is not None:
        return approval.slack_ts
    text, blocks = ats_write_message(entry)
    response = await slack.chat_postMessage(channel=channel, text=text, blocks=blocks)
    async with sessionmaker.begin() as session:
        await session.execute(
            update(Approval)
            .where(Approval.id == approval_id)
            .values(slack_channel=response["channel"], slack_ts=response["ts"])
        )
        audit.record(
            session,
            agency_id=approval.agency_id,
            actor=actor,
            action="ats_write.posted",
            payload={
                "approval_id": str(approval_id),
                "slack_channel": response["channel"],
                "slack_ts": response["ts"],
            },
        )
    return response["ts"]


async def propose(
    sessionmaker: async_sessionmaker[AsyncSession],
    pipeline: AtsWritePipeline,
    slack: AsyncWebClient,
    channel: str,
    *,
    tool: str,
    args: WriteArgs,
    actor: str,
) -> uuid.UUID:
    """Propose one ATS write: pending approval, waiting thread, Slack message."""
    if not isinstance(args, WRITE_TOOLS[tool]):
        raise TypeError(f"{tool} takes {WRITE_TOOLS[tool].__name__}")
    approval_id = await create_proposal(sessionmaker, tool=tool, args=args, actor=actor)
    await pipeline.start(approval_id)
    await post_proposal(sessionmaker, slack, channel, approval_id, actor=actor)
    return approval_id
