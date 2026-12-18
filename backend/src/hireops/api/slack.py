"""POST /slack/events: the recruiter's Approve / Reject click (Slack interactivity).

Bolt verifies every request with the signing secret (HMAC-SHA256 of `v0:{timestamp}:{body}`,
constant-time compare, timestamps older than 5 minutes refused) before any listener runs.

A click is applied only if:
- the clicker is in SLACK_APPROVER_USER_IDS (others get a private "not allowed" note);
- the approval exists and was posted in this very message and channel;
- it is still pending (`UPDATE ... WHERE status = 'pending'` semantics under a row lock): a
  double click or two recruiters racing has exactly one winner.

The decision and its audit entry commit together; then `approval.resume` is queued (the worker
resumes the graph, reading the decision from the database) and the message is re-rendered.
If queuing fails, the worker's startup catch-up resumes it. `process_before_response=True`:
Slack gets its 200 when the listener finishes, which stays well inside Slack's 3 seconds
(database update, one publish, one message update capped at UPDATE_TIMEOUT_SECONDS).
"""

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from slack_bolt.adapter.fastapi.async_handler import AsyncSlackRequestHandler
from slack_bolt.async_app import AsyncApp
from slack_sdk.web.async_client import AsyncWebClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hireops.core.config import Settings
from hireops.db import audit
from hireops.db.approvals import shortlist_entries
from hireops.db.models import Application, Approval, ApprovalStatus, Job
from hireops.integrations.slack import (
    APPROVE_ACTION,
    REJECT_ACTION,
    shortlist_message,
    slack_user,
)
from hireops.workers.broker import ApprovalResumeMessage, Broker

logger = logging.getLogger(__name__)
router = APIRouter(tags=["slack"])

UPDATE_TIMEOUT_SECONDS = 2.0


@router.post("/slack/events", include_in_schema=False)
async def slack_events(request: Request) -> Response:
    handler: AsyncSlackRequestHandler | None = request.app.state.slack_handler
    if handler is None:
        raise HTTPException(503, "Slack is not configured (see docs/SLACK_SETUP.md)")
    return await handler.handle(request)


@dataclass(frozen=True)
class Outcome:
    kind: str  # decided | already_decided | not_found
    approval: Approval | None = None
    job_title: str = ""


async def record_decision(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    approval_id: uuid.UUID,
    status: ApprovalStatus,
    user_id: str,
    channel_id: str,
    message_ts: str,
) -> Outcome:
    """Decide a pending approval posted in this message. One transaction with its audit."""
    async with sessionmaker.begin() as session:
        approval = await session.scalar(
            select(Approval).where(Approval.id == approval_id).with_for_update()
        )
        if (
            approval is None
            or approval.slack_channel != channel_id
            or approval.slack_ts != message_ts
        ):
            return Outcome("not_found")
        job_title = await session.scalar(
            select(Job.title)
            .join(Application, Application.job_id == Job.id)
            .where(Application.id == approval.application_id)
        )
        if approval.status != ApprovalStatus.PENDING:
            return Outcome("already_decided", approval, job_title or "")
        approval.status = status
        approval.decided_by = f"slack:{user_id}"
        approval.decided_at = datetime.now(UTC)
        audit.record(
            session,
            agency_id=approval.agency_id,
            actor=approval.decided_by,
            action="approval.decided",
            payload={
                "approval_id": str(approval.id),
                "application_id": str(approval.application_id),
                "approval_action": approval.action,
                "decision": status.value,
            },
        )
    return Outcome("decided", approval, job_title or "")


def create_bolt_app(
    settings: Settings,
    client: AsyncWebClient,
    sessionmaker: async_sessionmaker[AsyncSession],
    broker: Broker,
) -> AsyncApp:
    assert settings.slack_signing_secret is not None
    bolt = AsyncApp(
        signing_secret=settings.slack_signing_secret.get_secret_value(),
        client=client,
        process_before_response=True,
    )
    approvers = set(settings.slack_approver_user_ids)

    async def ephemeral(channel: str, user: str, text: str) -> None:
        try:
            await client.chat_postEphemeral(channel=channel, user=user, text=text)
        except Exception as exc:  # a note to one user; never fail the request over it
            logger.warning("ephemeral message failed: %s", exc)

    async def refresh_message(channel: str, ts: str, job_title: str) -> None:
        async with sessionmaker() as session:
            entries = await shortlist_entries(session, slack_ts=ts)
        text, blocks = shortlist_message(job_title, entries)
        try:
            await asyncio.wait_for(
                client.chat_update(channel=channel, ts=ts, text=text, blocks=blocks),
                UPDATE_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # the decision is saved; only the message is stale
            logger.warning("message update failed channel=%s ts=%s: %s", channel, ts, exc)

    async def decide(ack: Any, body: dict[str, Any], action: dict[str, Any], status) -> None:  # noqa: ANN001
        user = body["user"]["id"]
        container = body.get("container") or {}
        channel = container.get("channel_id") or (body.get("channel") or {}).get("id", "")
        message_ts = container.get("message_ts") or (body.get("message") or {}).get("ts", "")
        await ack()
        if user not in approvers:
            logger.warning("approval click refused: %s is not an approver", user)
            await ephemeral(channel, user, "You are not allowed to approve or reject calls.")
            return
        try:
            approval_id = uuid.UUID(action.get("value", ""))
        except ValueError:
            approval_id = None
        outcome = (
            Outcome("not_found")
            if approval_id is None
            else await record_decision(
                sessionmaker,
                approval_id=approval_id,
                status=status,
                user_id=user,
                channel_id=channel,
                message_ts=message_ts,
            )
        )
        if outcome.kind == "not_found":
            await ephemeral(channel, user, "This approval was not found in this message.")
            return
        approval = outcome.approval
        assert approval is not None
        if outcome.kind == "already_decided":
            word = "approved" if approval.status == ApprovalStatus.APPROVED else "rejected"
            await ephemeral(channel, user, f"Already {word} by {slack_user(approval.decided_by)}.")
        else:
            try:
                await broker.publish_approval_resume(
                    ApprovalResumeMessage(
                        approval_id=approval.id,
                        application_id=approval.application_id,
                        agency_id=approval.agency_id,
                    )
                )
            except Exception as exc:  # the worker's startup catch-up resumes it
                logger.error("queueing approval.resume failed approval=%s: %s", approval.id, exc)
        await refresh_message(channel, message_ts, outcome.job_title)

    @bolt.action(APPROVE_ACTION)
    async def approve(ack, body, action) -> None:  # noqa: ANN001
        await decide(ack, body, action, ApprovalStatus.APPROVED)

    @bolt.action(REJECT_ACTION)
    async def reject(ack, body, action) -> None:  # noqa: ANN001
        await decide(ack, body, action, ApprovalStatus.REJECTED)

    return bolt
