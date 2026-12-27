"""POST /slack/events: the recruiter's Approve / Reject click (Slack interactivity).

Bolt verifies every request with the signing secret (HMAC-SHA256 of `v0:{timestamp}:{body}`,
constant-time compare, timestamps older than 5 minutes refused) before any listener runs.

A click is applied only if:
- the clicker's Slack member id is linked to an active HireOps user, admin or recruiter
  (Phase 4; anyone else gets a private "not allowed" note, checked before anything else);
- the approval exists and was posted in this very message and channel;
- it is still pending (`UPDATE ... WHERE status = 'pending'` semantics under a row lock): a
  double click or two recruiters racing has exactly one winner.

Slack always gets its 200 (the click was handled), so a refused click is never silent on our
side: it is logged and audited as `approval.click_refused` with the reason, the clicked
channel and message ts, and the ones stored on the approval.

`decided_by` is `user:<uuid>`; the audit entry also records the Slack member id. The decision
and its audit entry commit together; then `approval.resume` is queued (the worker
resumes the graph, reading the decision from the database) and the message is re-rendered:
the shortlist for `call` approvals, the proposed write for `ats_write` approvals (Phase 5).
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
from hireops.db.approvals import ats_write_entry, decider_refs, shortlist_entries
from hireops.db.models import (
    DEFAULT_AGENCY_ID,
    Application,
    Approval,
    ApprovalAction,
    ApprovalStatus,
    Job,
    User,
)
from hireops.integrations.slack import (
    APPROVE_ACTION,
    REJECT_ACTION,
    ats_write_message,
    shortlist_message,
    slack_user,
)
from hireops.workers.broker import ApprovalResumeMessage, Broker

logger = logging.getLogger(__name__)
router = APIRouter(tags=["slack"])

UPDATE_TIMEOUT_SECONDS = 2.0
NOT_ALLOWED = "You are not allowed to approve or reject this."


@router.post("/slack/events", include_in_schema=False)
async def slack_events(request: Request) -> Response:
    handler: AsyncSlackRequestHandler | None = request.app.state.slack_handler
    if handler is None:
        raise HTTPException(503, "Slack is not configured (see docs/SLACK_SETUP.md)")
    return await handler.handle(request)


@dataclass(frozen=True)
class Outcome:
    kind: str  # decided | already_decided | not_found | not_allowed
    approval: Approval | None = None
    job_title: str = ""
    decider: str = ""  # slack:<member id> (or a label) of whoever decided


def _refuse(
    session: AsyncSession,
    reason: str,
    *,
    user: User | None,
    approval: Approval | None,
    approval_id: uuid.UUID | None,
    button_value: str,
    status: ApprovalStatus,
    slack_user_id: str,
    channel_id: str,
    message_ts: str,
) -> None:
    """Log and audit a click that decides nothing (it commits with the caller's transaction)."""
    payload = {
        "reason": reason,
        "approval_id": str(approval_id) if approval_id else None,
        "decision": status.value,
        "slack_user_id": slack_user_id,
        "clicked_channel": channel_id,
        "clicked_ts": message_ts,
        "stored_channel": approval.slack_channel if approval else None,
        "stored_ts": approval.slack_ts if approval else None,
        "approval_action": approval.action if approval else None,
        "approval_status": approval.status if approval else None,
    }
    if approval_id is None:
        payload["button_value"] = button_value[:64]
    logger.warning(
        "approval click refused reason=%s approval=%s slack_user=%s clicked=%s/%s stored=%s/%s",
        reason,
        payload["approval_id"],
        slack_user_id,
        channel_id,
        message_ts,
        payload["stored_channel"],
        payload["stored_ts"],
    )
    if user is not None:
        agency_id, actor = user.agency_id, f"user:{user.id}"
    else:
        agency_id = approval.agency_id if approval else DEFAULT_AGENCY_ID
        actor = f"slack:{slack_user_id}"
    audit.record(
        session, agency_id=agency_id, actor=actor, action="approval.click_refused", payload=payload
    )


async def record_decision(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    approval_id: uuid.UUID | None,  # None: the button value was not a UUID
    status: ApprovalStatus,
    slack_user_id: str,
    channel_id: str,
    message_ts: str,
    button_value: str = "",
) -> Outcome:
    """Decide a pending approval posted in this message, as the active HireOps user linked to
    this Slack member (any role: admins and recruiters may approve). One transaction with its
    audit entry; the approval row is locked, so a double click or a race has one winner."""
    async with sessionmaker.begin() as session:
        user = await session.scalar(
            select(User).where(User.slack_user_id == slack_user_id, User.is_active)
        )
        approval = (
            None
            if approval_id is None
            else await session.scalar(
                select(Approval).where(Approval.id == approval_id).with_for_update()
            )
        )
        if user is None:
            reason = "user_not_linked"
        elif approval_id is None:
            reason = "button_value_invalid"
        elif approval is None:
            reason = "approval_not_found"
        elif approval.agency_id != user.agency_id:
            reason = "other_agency"
            approval = None  # don't echo another agency's message details
        elif approval.slack_channel != channel_id:
            reason = "other_channel"
        elif approval.slack_ts != message_ts:
            reason = "other_message"
        else:
            reason = ""
        if reason:
            _refuse(
                session,
                reason,
                user=user,
                approval=approval,
                approval_id=approval_id,
                button_value=button_value,
                status=status,
                slack_user_id=slack_user_id,
                channel_id=channel_id,
                message_ts=message_ts,
            )
            return Outcome("not_allowed" if user is None else "not_found")
        job_title = await session.scalar(
            select(Job.title)
            .join(Application, Application.job_id == Job.id)
            .where(Application.id == approval.application_id)
        )
        if approval.status != ApprovalStatus.PENDING:
            refs = await decider_refs(session, {approval.decided_by or ""})
            return Outcome(
                "already_decided",
                approval,
                job_title or "",
                refs.get(approval.decided_by or "", ""),
            )
        approval.status = status
        approval.decided_by = f"user:{user.id}"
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
                "slack_user_id": slack_user_id,
            },
        )
    return Outcome("decided", approval, job_title or "", f"slack:{slack_user_id}")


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

    async def ephemeral(channel: str, user: str, text: str) -> None:
        try:
            await client.chat_postEphemeral(channel=channel, user=user, text=text)
        except Exception as exc:  # a note to one user; never fail the request over it
            logger.warning("ephemeral message failed: %s", exc)

    async def refresh_message(channel: str, ts: str, approval: Approval, job_title: str) -> None:
        async with sessionmaker() as session:
            if approval.action == ApprovalAction.ATS_WRITE:
                entry = await ats_write_entry(session, approval.id)
                if entry is None:
                    return
                text, blocks = ats_write_message(entry)
            else:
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
        try:
            approval_id = uuid.UUID(action.get("value", ""))
        except ValueError:
            approval_id = None
        outcome = await record_decision(
            sessionmaker,
            approval_id=approval_id,
            status=status,
            slack_user_id=user,
            channel_id=channel,
            message_ts=message_ts,
            button_value=action.get("value", ""),
        )
        if outcome.kind == "not_allowed":
            await ephemeral(channel, user, NOT_ALLOWED)
            return
        if outcome.kind == "not_found":
            await ephemeral(channel, user, "This approval was not found in this message.")
            return
        approval = outcome.approval
        assert approval is not None
        if outcome.kind == "already_decided":
            word = "approved" if approval.status == ApprovalStatus.APPROVED else "rejected"
            await ephemeral(channel, user, f"Already {word} by {slack_user(outcome.decider)}.")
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
        await refresh_message(channel, message_ts, approval, outcome.job_title)

    @bolt.action(APPROVE_ACTION)
    async def approve(ack, body, action) -> None:  # noqa: ANN001
        await decide(ack, body, action, ApprovalStatus.APPROVED)

    @bolt.action(REJECT_ACTION)
    async def reject(ack, body, action) -> None:  # noqa: ANN001
        await decide(ack, body, action, ApprovalStatus.REJECTED)

    return bolt
