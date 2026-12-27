"""POST /jobs/{job_id}/shortlist: post the job's top-k candidates to Slack for approval.

Recruiter-triggered (SPEC §2 step 5). For each of the job's k highest-scored applications
that is not yet decided, starts (or finds) its screening_pipeline thread, which creates a
pending call approval and waits. Approvals not yet in Slack are posted as one message.

Idempotent: calling again posts nothing new unless a previous post failed; a larger k
extends the shortlist. A Redis lock stops two concurrent calls for one job from both posting.
Posting to the recruiters' own Slack channel is internal: the external side effect (the call)
happens only after a recruiter approves it.
"""

import logging
import uuid
from typing import Annotated

import aiohttp
from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel
from redis.asyncio import Redis
from slack_sdk.errors import SlackApiError
from slack_sdk.web.async_client import AsyncWebClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from hireops.agent.pipeline import Pipeline
from hireops.api.deps import RecruiterDep, SessionDep, SettingsDep
from hireops.core.config import Settings
from hireops.db import audit
from hireops.db.approvals import shortlist_entries
from hireops.db.models import Application, ApplicationStage, Approval, ApprovalStatus, Job
from hireops.integrations.slack import shortlist_message

logger = logging.getLogger(__name__)
router = APIRouter(tags=["shortlist"])

MAX_K = 20
LOCK_SECONDS = 60
# Scored or later: a decided application still holds its place in the top k.
RANKED_STAGES = (
    ApplicationStage.SCORED,
    ApplicationStage.AWAITING_CALL_APPROVAL,
    ApplicationStage.CALL_APPROVED,
    ApplicationStage.CALL_REJECTED,
)
STARTABLE = (ApplicationStage.SCORED, ApplicationStage.AWAITING_CALL_APPROVAL)


class ShortlistItem(BaseModel):
    application_id: uuid.UUID
    approval_id: uuid.UUID
    candidate_name: str
    score: float | None
    status: str


class ShortlistOut(BaseModel):
    job_id: uuid.UUID
    items: list[ShortlistItem]
    posted: int  # approvals posted to Slack by this request
    slack_channel: str | None
    slack_ts: str | None


@router.post("/jobs/{job_id}/shortlist", response_model=ShortlistOut)
async def shortlist(
    job_id: uuid.UUID,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    user: RecruiterDep,
    k: Annotated[int, Query(ge=1, le=MAX_K)] = 5,
) -> ShortlistOut:
    slack = request.app.state.slack
    if slack is None:
        raise HTTPException(503, "Slack is not configured (see docs/SLACK_SETUP.md)")
    job = await session.get(Job, job_id)
    if job is None or job.agency_id != user.agency_id:
        raise HTTPException(404, "job not found")

    redis: Redis = request.app.state.redis
    lock = redis.lock(f"hireops:shortlist:{job_id}", timeout=LOCK_SECONDS, blocking_timeout=0)
    if not await lock.acquire():
        raise HTTPException(409, "a shortlist for this job is already being posted")
    try:
        pipeline = await request.app.state.pipeline.get()
        return await _shortlist(job, k, pipeline, slack, session, settings, user.actor)
    finally:
        await lock.release()


async def _shortlist(
    job: Job,
    k: int,
    pipeline: Pipeline,
    slack: AsyncWebClient,
    session: AsyncSession,
    settings: Settings,
    actor: str,
) -> ShortlistOut:
    ranked = (
        await session.execute(
            select(Application.id, Application.stage)
            .where(Application.job_id == job.id, Application.stage.in_(RANKED_STAGES))
            .order_by(Application.score.desc().nulls_last(), Application.created_at, Application.id)
            .limit(k)
        )
    ).all()
    await session.commit()  # end the read transaction; the pipeline uses its own sessions

    approval_ids = [
        uuid.UUID(await pipeline.start(row.id)) for row in ranked if row.stage in STARTABLE
    ]
    # Who asked, recorded even if the Slack post below fails (the approvals already exist).
    audit.record(
        session,
        agency_id=job.agency_id,
        actor=actor,
        action="shortlist.requested",
        payload={
            "job_id": str(job.id),
            "k": k,
            "approval_ids": [str(i) for i in approval_ids],
        },
    )
    await session.commit()
    entries = await shortlist_entries(session, approval_ids=approval_ids)
    unposted = [e for e in entries if e.status == ApprovalStatus.PENDING and e.slack_ts is None]
    channel, ts = settings.slack_approvals_channel_id, None
    if unposted:
        text, blocks = shortlist_message(job.title, unposted)
        try:
            response = await slack.chat_postMessage(channel=channel, text=text, blocks=blocks)
        except (SlackApiError, aiohttp.ClientError, TimeoutError) as exc:
            logger.warning("shortlist post failed job=%s: %s", job.id, exc)
            raise HTTPException(
                502, "posting to Slack failed; the approvals are saved, call again to retry"
            ) from exc
        ts = response["ts"]
        posted_ids = [uuid.UUID(e.approval_id) for e in unposted]
        await session.execute(
            update(Approval)
            .where(Approval.id.in_(posted_ids))
            .values(slack_channel=response["channel"], slack_ts=ts)
        )
        audit.record(
            session,
            agency_id=job.agency_id,
            actor=actor,
            action="shortlist.posted",
            payload={
                "job_id": str(job.id),
                "approval_ids": [str(i) for i in posted_ids],
                "slack_channel": response["channel"],
                "slack_ts": ts,
            },
        )
        await session.commit()
    return ShortlistOut(
        job_id=job.id,
        items=[
            ShortlistItem(
                application_id=uuid.UUID(e.application_id),
                approval_id=uuid.UUID(e.approval_id),
                candidate_name=e.candidate_name,
                score=e.score,
                status=e.status,
            )
            for e in entries
        ],
        posted=len(unposted),
        slack_channel=channel if unposted else None,
        slack_ts=ts,
    )
