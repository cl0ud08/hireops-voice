"""The ATS behind the MCP tools: reads, and writes gated by recruiter approval (Phase 5).

Plain async functions over the HireOps database; the MCP server (server.py) only adapts them.
Every call names its `Principal` (who is calling, for which agency), and every query is scoped
to that agency.

Approval gate (SPEC §2, enforced here for every caller, agent or recruiter): a write needs
the id of an `ats_write` approval that
- belongs to the caller's agency and to the same application,
- a recruiter approved,
- authorizes this tool with exactly these arguments (`payload`), and
- has not been used for anything else.
The approval row is locked for the whole write. The write, `executed_at` + `result` on the
approval, and an `ats.<tool>` audit entry commit together. Calling again with the same
approval and arguments returns the stored result and writes nothing (a retry after a crash
is safe). A refused write changes nothing and is audited as `ats.write_refused`.
"""

import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hireops.db import audit
from hireops.db.models import (
    Application,
    ApplicationStage,
    Approval,
    ApprovalAction,
    ApprovalStatus,
    Candidate,
    Job,
    Note,
    Scorecard,
)
from hireops.mcp_ats.schemas import (
    WRITE_TOOLS,
    AddNoteArgs,
    AddScorecardArgs,
    ApplicationDetail,
    ApprovalOut,
    JobList,
    JobSummary,
    NoteAdded,
    NoteOut,
    RequirementOut,
    ScorecardAdded,
    ScorecardOut,
    StageUpdated,
    UpdateStageArgs,
    WriteArgs,
    arguments_sha256,
    canonical_arguments,
)

logger = logging.getLogger(__name__)

MAX_JOBS_PAGE = 100

# update_stage: from-stage -> stages it may move to.
STAGE_TRANSITIONS: dict[ApplicationStage, frozenset[ApplicationStage]] = {
    ApplicationStage.CALL_APPROVED: frozenset({ApplicationStage.NOT_SELECTED}),
    ApplicationStage.SCREENED: frozenset({ApplicationStage.NOT_SELECTED}),
}
SCORECARD_FROM_STAGE = ApplicationStage.CALL_APPROVED


@dataclass(frozen=True)
class Principal:
    """The authenticated MCP caller: `user:<uuid>` or `agent:<name>`, and its agency."""

    actor: str
    agency_id: uuid.UUID


class Refusal(StrEnum):
    APPLICATION_NOT_FOUND = "application_not_found"
    APPROVAL_NOT_FOUND = "approval_not_found"
    APPROVAL_NOT_ATS_WRITE = "approval_not_ats_write"
    APPROVAL_FOR_OTHER_APPLICATION = "approval_for_other_application"
    APPROVAL_PENDING = "approval_pending"
    APPROVAL_REJECTED = "approval_rejected"
    APPROVAL_FOR_OTHER_TOOL = "approval_for_other_tool"
    ARGUMENTS_DIFFER = "arguments_differ"
    INVALID_STAGE = "invalid_stage"
    SCORECARD_EXISTS = "scorecard_exists"


class AtsError(Exception):
    """A refused call. `str(exc)` is safe to show to the caller (and to a model)."""

    def __init__(self, reason: Refusal, message: str) -> None:
        super().__init__(message)
        self.reason = reason


# --- reads -------------------------------------------------------------------------------------


async def list_jobs(
    sessionmaker: async_sessionmaker[AsyncSession],
    principal: Principal,
    *,
    limit: int = 20,
    offset: int = 0,
) -> JobList:
    if not 1 <= limit <= MAX_JOBS_PAGE or offset < 0:
        raise ValueError(f"limit must be 1 to {MAX_JOBS_PAGE} and offset at least 0")
    async with sessionmaker() as session:
        total = await session.scalar(
            select(func.count()).select_from(Job).where(Job.agency_id == principal.agency_id)
        )
        jobs = list(
            await session.scalars(
                select(Job)
                .where(Job.agency_id == principal.agency_id)
                .order_by(Job.created_at.desc(), Job.id)
                .limit(limit)
                .offset(offset)
            )
        )
        counts: dict[uuid.UUID, dict[str, int]] = {job.id: {} for job in jobs}
        if jobs:
            rows = await session.execute(
                select(Application.job_id, Application.stage, func.count())
                .where(Application.job_id.in_(counts))
                .group_by(Application.job_id, Application.stage)
            )
            for job_id, stage, count in rows:
                counts[job_id][stage] = count
    next_offset = offset + len(jobs)
    return JobList(
        jobs=[
            JobSummary(
                job_id=job.id,
                title=job.title,
                created_at=job.created_at,
                applications_by_stage=counts[job.id],
            )
            for job in jobs
        ],
        total=total or 0,
        next_offset=next_offset if next_offset < (total or 0) else None,
    )


async def get_application(
    sessionmaker: async_sessionmaker[AsyncSession],
    principal: Principal,
    application_id: uuid.UUID,
) -> ApplicationDetail:
    async with sessionmaker() as session:
        row = (
            await session.execute(
                select(Application, Job.title, Candidate.name)
                .join(Job, Job.id == Application.job_id)
                .join(Candidate, Candidate.id == Application.candidate_id)
                .where(
                    Application.id == application_id,
                    Application.agency_id == principal.agency_id,
                )
            )
        ).one_or_none()
        if row is None:
            raise AtsError(Refusal.APPLICATION_NOT_FOUND, f"no application {application_id}")
        application, job_title, candidate_name = row
        scorecard = await session.scalar(
            select(Scorecard).where(Scorecard.application_id == application_id)
        )
        notes = await session.scalars(
            select(Note).where(Note.application_id == application_id).order_by(Note.created_at)
        )
        approvals = await session.scalars(
            select(Approval)
            .where(Approval.application_id == application_id)
            .order_by(Approval.requested_at)
        )
        rationale = application.rationale or {}
        return ApplicationDetail(
            application_id=application.id,
            job_id=application.job_id,
            job_title=job_title,
            candidate_name=candidate_name,
            stage=ApplicationStage(application.stage),
            score=application.score,
            score_summary=rationale.get("summary"),
            requirements=[
                RequirementOut.model_validate(item, from_attributes=False)
                for item in _requirements(rationale)
            ],
            scorecard=_scorecard_out(scorecard) if scorecard is not None else None,
            notes=[
                NoteOut(note_id=n.id, body=n.body, created_by=n.created_by, created_at=n.created_at)
                for n in notes
            ],
            approvals=[
                ApprovalOut(
                    approval_id=a.id,
                    action=a.action,
                    status=a.status,
                    tool=(a.payload or {}).get("tool"),
                    requested_at=a.requested_at,
                    decided_at=a.decided_at,
                    executed=a.executed_at is not None,
                )
                for a in approvals
            ],
        )


def _requirements(rationale: dict[str, Any]) -> list[dict[str, Any]]:
    fields = RequirementOut.model_fields
    return [{k: item.get(k) for k in fields} for item in rationale.get("requirements", [])]


def _scorecard_out(scorecard: Scorecard) -> ScorecardOut:
    return ScorecardOut(
        scorecard_id=scorecard.id,
        items=scorecard.items,
        overall=scorecard.overall,
        recommendation=scorecard.recommendation,
        created_by=scorecard.created_by,
        created_at=scorecard.created_at,
    )


# --- writes ------------------------------------------------------------------------------------

Apply = Callable[[AsyncSession, Application, Approval], Awaitable[tuple[BaseModel, dict[str, Any]]]]


def _check_approval(
    approval: Approval | None, principal: Principal, tool: str, args: WriteArgs
) -> None:
    if approval is None or approval.agency_id != principal.agency_id:
        raise AtsError(Refusal.APPROVAL_NOT_FOUND, "no such approval")
    if approval.action != ApprovalAction.ATS_WRITE:
        raise AtsError(Refusal.APPROVAL_NOT_ATS_WRITE, "that approval is not for an ATS write")
    if approval.application_id != args.application_id:
        raise AtsError(
            Refusal.APPROVAL_FOR_OTHER_APPLICATION, "that approval is for another application"
        )
    if approval.status == ApprovalStatus.PENDING:
        raise AtsError(Refusal.APPROVAL_PENDING, "a recruiter has not approved this write yet")
    if approval.status != ApprovalStatus.APPROVED:
        raise AtsError(Refusal.APPROVAL_REJECTED, "a recruiter rejected this write")
    payload = approval.payload or {}
    if payload.get("tool") != tool:
        raise AtsError(Refusal.APPROVAL_FOR_OTHER_TOOL, "that approval is for another tool")
    try:
        approved = WRITE_TOOLS[tool].model_validate(payload.get("arguments"))
    except ValidationError:
        approved = None
    if approved is None or canonical_arguments(approved) != canonical_arguments(args):
        raise AtsError(
            Refusal.ARGUMENTS_DIFFER,
            "these arguments differ from the ones the recruiter approved",
        )


async def _write(
    sessionmaker: async_sessionmaker[AsyncSession],
    principal: Principal,
    tool: str,
    args: WriteArgs,
    approval_id: uuid.UUID,
    result_model: type[BaseModel],
    apply: Apply,
) -> BaseModel:
    try:
        async with sessionmaker.begin() as session:
            approval = await session.scalar(
                select(Approval).where(Approval.id == approval_id).with_for_update()
            )
            _check_approval(approval, principal, tool, args)
            assert approval is not None
            if approval.executed_at is not None:
                # Same approval, same tool and arguments: a retry. Nothing is written again.
                logger.info("ats %s replayed for approval %s", tool, approval_id)
                return result_model.model_validate(approval.result)
            application = await session.scalar(
                select(Application)
                .where(
                    Application.id == args.application_id,
                    Application.agency_id == principal.agency_id,
                )
                .with_for_update()
            )
            if application is None:
                raise AtsError(
                    Refusal.APPLICATION_NOT_FOUND, f"no application {args.application_id}"
                )
            result, details = await apply(session, application, approval)
            approval.executed_at = func.now()
            approval.result = result.model_dump(mode="json")
            audit.record(
                session,
                agency_id=principal.agency_id,
                actor=principal.actor,
                action=f"ats.{tool}",
                payload={
                    "application_id": str(args.application_id),
                    "approval_id": str(approval_id),
                    "approved_by": approval.decided_by,
                    "arguments_sha256": arguments_sha256(args),
                    "via": "mcp",
                    **details,
                },
            )
            return result
    except AtsError as exc:
        await _record_refusal(sessionmaker, principal, tool, args, approval_id, exc.reason)
        raise


async def _record_refusal(
    sessionmaker: async_sessionmaker[AsyncSession],
    principal: Principal,
    tool: str,
    args: WriteArgs,
    approval_id: uuid.UUID,
    reason: Refusal,
) -> None:
    async with sessionmaker.begin() as session:
        audit.record(
            session,
            agency_id=principal.agency_id,
            actor=principal.actor,
            action="ats.write_refused",
            payload={
                "tool": tool,
                "reason": reason.value,
                "application_id": str(args.application_id),
                "approval_id": str(approval_id),
                "via": "mcp",
            },
        )


async def update_stage(
    sessionmaker: async_sessionmaker[AsyncSession],
    principal: Principal,
    args: UpdateStageArgs,
    approval_id: uuid.UUID,
) -> StageUpdated:
    target = ApplicationStage(args.to_stage)

    async def apply(
        session: AsyncSession, application: Application, approval: Approval
    ) -> tuple[BaseModel, dict[str, Any]]:
        current = ApplicationStage(application.stage)
        if target not in STAGE_TRANSITIONS.get(current, frozenset()):
            allowed = sorted(s for s, targets in STAGE_TRANSITIONS.items() if target in targets)
            raise AtsError(
                Refusal.INVALID_STAGE,
                f"the application is {current}; {target} can only be set from "
                + ", ".join(allowed),
            )
        application.stage = target
        result = StageUpdated(
            application_id=application.id,
            from_stage=current,
            to_stage=target,
            approval_id=approval.id,
        )
        return result, {"from_stage": current.value, "to_stage": target.value}

    result = await _write(
        sessionmaker, principal, "update_stage", args, approval_id, StageUpdated, apply
    )
    assert isinstance(result, StageUpdated)
    return result


async def add_scorecard(
    sessionmaker: async_sessionmaker[AsyncSession],
    principal: Principal,
    args: AddScorecardArgs,
    approval_id: uuid.UUID,
) -> ScorecardAdded:
    async def apply(
        session: AsyncSession, application: Application, approval: Approval
    ) -> tuple[BaseModel, dict[str, Any]]:
        existing = await session.scalar(
            select(Scorecard.id).where(Scorecard.application_id == application.id)
        )
        if existing is not None:
            raise AtsError(Refusal.SCORECARD_EXISTS, "this application already has a scorecard")
        if application.stage != SCORECARD_FROM_STAGE:
            raise AtsError(
                Refusal.INVALID_STAGE,
                f"the application is {application.stage}; a scorecard needs {SCORECARD_FROM_STAGE}",
            )
        scorecard = Scorecard(
            id=uuid.uuid4(),
            agency_id=application.agency_id,
            application_id=application.id,
            items=[item.model_dump(mode="json") for item in args.scorecard.items],
            overall=args.scorecard.overall,
            recommendation=args.scorecard.recommendation.value,
            created_by=principal.actor,
            approval_id=approval.id,
        )
        session.add(scorecard)
        from_stage = application.stage
        application.stage = ApplicationStage.SCREENED
        result = ScorecardAdded(
            scorecard_id=scorecard.id,
            application_id=application.id,
            stage=ApplicationStage.SCREENED,
            approval_id=approval.id,
        )
        return result, {
            "scorecard_id": str(scorecard.id),
            "from_stage": from_stage,
            "to_stage": ApplicationStage.SCREENED.value,
        }

    result = await _write(
        sessionmaker, principal, "add_scorecard", args, approval_id, ScorecardAdded, apply
    )
    assert isinstance(result, ScorecardAdded)
    return result


async def add_note(
    sessionmaker: async_sessionmaker[AsyncSession],
    principal: Principal,
    args: AddNoteArgs,
    approval_id: uuid.UUID,
) -> NoteAdded:
    async def apply(
        session: AsyncSession, application: Application, approval: Approval
    ) -> tuple[BaseModel, dict[str, Any]]:
        note = Note(
            id=uuid.uuid4(),
            agency_id=application.agency_id,
            application_id=application.id,
            body=args.body,
            created_by=principal.actor,
            approval_id=approval.id,
        )
        session.add(note)
        result = NoteAdded(note_id=note.id, application_id=application.id, approval_id=approval.id)
        return result, {"note_id": str(note.id)}

    result = await _write(sessionmaker, principal, "add_note", args, approval_id, NoteAdded, apply)
    assert isinstance(result, NoteAdded)
    return result
