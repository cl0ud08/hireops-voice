"""The approval.resume worker: Slack decision -> resumed graph (real RabbitMQ and Postgres)."""

import asyncio
import uuid

import aio_pika
import psycopg
import psycopg_pool
import pytest
from approval_helpers import decide
from conftest import Api
from fakes import run_resumer_until, stages_settled
from test_slack_callback import click, click_payload, shortlisted

from hireops.db.models import DEFAULT_AGENCY_ID
from hireops.integrations.slack import REJECT_ACTION
from hireops.workers.broker import (
    APPROVAL_RESUME,
    APPROVAL_RESUME_DLQ,
    ApprovalResumeMessage,
    declare,
    publish,
)
from hireops.workers.consumer import is_transient

WAITING = ("awaiting_call_approval",)


def _application(api: Api, approval_id: str) -> str:
    return str(api.db.fetchval("SELECT application_id FROM approvals WHERE id = $1", approval_id))


def _stage(api: Api, application_id: str) -> str:
    return api.db.fetchval("SELECT stage FROM applications WHERE id = $1", application_id)


def _applied(api: Api) -> int:
    return api.db.fetchval("SELECT count(*) FROM audit_log WHERE action = 'approval.applied'")


def _run(api: Api, application_ids: list[str]) -> None:
    asyncio.run(run_resumer_until(api.settings, stages_settled(application_ids, WAITING)))


def _publish(api: Api, approval_id: str, application_id: str) -> None:
    async def send() -> None:
        connection = await aio_pika.connect(api.settings.rabbitmq_url)
        async with connection:
            channel = await connection.channel(on_return_raises=True)
            await declare(channel, api.rabbit.topology)
            await publish(
                channel,
                api.rabbit.topology,
                APPROVAL_RESUME,
                ApprovalResumeMessage(
                    approval_id=uuid.UUID(approval_id),
                    application_id=uuid.UUID(application_id),
                    agency_id=DEFAULT_AGENCY_ID,
                ),
                message_id=approval_id,
            )

    asyncio.run(send())


def test_slack_decisions_resume_their_threads(slack_api: Api) -> None:
    (first, second), ts = shortlisted(slack_api)
    click(slack_api, click_payload(first, message_ts=ts))
    click(slack_api, click_payload(second, action_id=REJECT_ACTION, message_ts=ts))
    apps = [_application(slack_api, first), _application(slack_api, second)]

    _run(slack_api, apps)

    assert [_stage(slack_api, a) for a in apps] == ["call_approved", "call_rejected"]
    assert _applied(slack_api) == 2
    assert slack_api.rabbit.messages(APPROVAL_RESUME) == []
    assert slack_api.rabbit.messages(APPROVAL_RESUME_DLQ) == []


def test_a_redelivered_message_changes_nothing(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)
    click(slack_api, click_payload(first, message_ts=ts))
    application = _application(slack_api, first)
    _publish(slack_api, first, application)  # a duplicate of the callback's message

    _run(slack_api, [application])

    assert _stage(slack_api, application) == "call_approved"
    assert _applied(slack_api) == 1
    assert slack_api.rabbit.messages(APPROVAL_RESUME_DLQ) == []


def test_catch_up_resumes_a_decision_whose_message_was_lost(slack_api: Api) -> None:
    """The API committed the decision but crashed before publishing approval.resume."""
    (first, second), _ = shortlisted(slack_api)
    decide(slack_api.db, first, "approved")  # recorded, nothing queued
    application = _application(slack_api, first)

    _run(slack_api, [application])

    assert _stage(slack_api, application) == "call_approved"
    assert _stage(slack_api, _application(slack_api, second)) == "awaiting_call_approval"
    assert _applied(slack_api) == 1


def test_a_resume_for_an_undecided_approval_is_dead_lettered(slack_api: Api) -> None:
    (first, _), _ = shortlisted(slack_api)
    application = _application(slack_api, first)
    _publish(slack_api, first, application)

    async def dead_lettered(connection) -> bool:  # noqa: ANN001
        return bool(
            await connection.fetchval(
                "SELECT count(*) FROM audit_log WHERE action = 'approval.resume_failed'"
            )
        )

    asyncio.run(run_resumer_until(slack_api.settings, dead_lettered))

    assert _stage(slack_api, application) == "awaiting_call_approval"
    [dead] = slack_api.rabbit.messages(APPROVAL_RESUME_DLQ)
    assert dead["body"]["approval_id"] == first
    assert dead["headers"]["x-error"] == "PipelineError"


@pytest.mark.parametrize(
    "exc", [psycopg.OperationalError("down"), psycopg_pool.PoolTimeout("busy")]
)
def test_checkpointer_connection_errors_are_transient(exc: Exception) -> None:
    assert is_transient(exc)
