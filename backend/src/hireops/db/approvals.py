"""Queries shared by the shortlist endpoint, ATS write proposals and the Slack callback."""

import uuid
from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from hireops.db.models import Application, Approval, ApprovalAction, Candidate, Job, User
from hireops.integrations.slack import AtsWriteEntry, ShortlistEntry


async def decider_refs(session: AsyncSession, decided_by: set[str]) -> dict[str, str]:
    """Map `user:<uuid>` actors to `slack:<member id>` (or the email when not linked), for
    display in Slack. Other values (e.g. `slack:U…` from before Phase 4) map to themselves."""
    ids = []
    for actor in decided_by:
        try:
            ids.append(uuid.UUID(actor.removeprefix("user:")))
        except ValueError:
            continue
    refs = {actor: actor for actor in decided_by}
    if ids:
        for user in await session.scalars(select(User).where(User.id.in_(ids))):
            refs[f"user:{user.id}"] = (
                f"slack:{user.slack_user_id}" if user.slack_user_id else user.email
            )
    return refs


async def shortlist_entries(
    session: AsyncSession,
    *,
    approval_ids: Sequence[uuid.UUID] | None = None,
    slack_ts: str | None = None,
) -> list[ShortlistEntry]:
    """Entries for the given approvals, or for every approval in one Slack message, ranked
    by score (highest first), as they appear in the message."""
    query = (
        select(Approval, Application, Candidate)
        .join(Application, Application.id == Approval.application_id)
        .join(Candidate, Candidate.id == Application.candidate_id)
        .order_by(Application.score.desc().nulls_last(), Application.created_at, Application.id)
    )
    if approval_ids is not None:
        query = query.where(Approval.id.in_(approval_ids))
    if slack_ts is not None:
        query = query.where(Approval.slack_ts == slack_ts)
    rows = (await session.execute(query)).all()
    refs = await decider_refs(session, {a.decided_by for a, _, _ in rows if a.decided_by})
    return [
        ShortlistEntry(
            approval_id=str(approval.id),
            application_id=str(application.id),
            candidate_name=candidate.name or "Unnamed candidate",
            current_title=(candidate.profile or {}).get("current_title"),
            score=application.score,
            summary=(application.rationale or {}).get("summary"),
            status=approval.status,
            decided_by=refs.get(approval.decided_by) if approval.decided_by else None,
            slack_ts=approval.slack_ts,
        )
        for approval, application, candidate in rows
    ]


async def ats_write_entry(session: AsyncSession, approval_id: uuid.UUID) -> AtsWriteEntry | None:
    """The proposed ATS write behind an `ats_write` approval, for its Slack message."""
    row = (
        await session.execute(
            select(Approval, Application, Candidate, Job.title)
            .join(Application, Application.id == Approval.application_id)
            .join(Candidate, Candidate.id == Application.candidate_id)
            .join(Job, Job.id == Application.job_id)
            .where(Approval.id == approval_id, Approval.action == ApprovalAction.ATS_WRITE)
        )
    ).one_or_none()
    if row is None:
        return None
    approval, application, candidate, job_title = row
    refs = await decider_refs(session, {approval.decided_by} if approval.decided_by else set())
    payload = approval.payload or {}
    return AtsWriteEntry(
        approval_id=str(approval.id),
        application_id=str(application.id),
        tool=payload.get("tool", ""),
        arguments=payload.get("arguments", {}),
        candidate_name=candidate.name or "Unnamed candidate",
        job_title=job_title,
        current_stage=application.stage,
        status=approval.status,
        decided_by=refs.get(approval.decided_by) if approval.decided_by else None,
    )
