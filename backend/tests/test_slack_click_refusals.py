"""Refused Slack clicks are logged and audited, never silent (bug found in the Phase 5 manual run).

Slack always gets a 200 for a handled click. Before this fix, a click refused because the
approval wasn't found in that message wrote no log line and no audit entry, so "200 OK but
nothing happened" left no trace. Every refusal now writes `approval.click_refused` with the
reason, the clicked channel and message ts, and the ones stored on the approval.
"""

import json
import logging
import uuid

import pytest
from approval_helpers import AGENCY, seed_job, seed_scored_application
from conftest import SLACK_APPROVER, SLACK_CHANNEL, Api, create_user
from test_slack_callback import click, click_payload, shortlisted

from hireops.mcp_ats.schemas import AddNoteArgs, write_payload
from hireops.workers.broker import APPROVAL_RESUME


def _refusals(api: Api) -> list[dict]:
    rows = api.db.fetch(
        "SELECT actor, payload FROM audit_log WHERE action = 'approval.click_refused' ORDER BY id"
    )
    return [{"actor": r["actor"], **json.loads(r["payload"])} for r in rows]


def _status(api: Api, approval_id: str) -> str:
    return api.db.fetchval("SELECT status FROM approvals WHERE id = $1", approval_id)


def _ats_write_approval(api: Api, *, ts: str = "1798367948.399569") -> tuple[str, str]:
    """A pending ats_write approval as `repost` leaves it: payload, channel and ts stored."""
    application = seed_scored_application(api.db, seed_job(api.db), stage="call_approved")
    args = AddNoteArgs(application_id=application, body="Strong SQL.")
    approval_id = api.db.fetchval(
        "INSERT INTO approvals (agency_id, application_id, action, payload, slack_channel,"
        " slack_ts) VALUES ($1, $2, 'ats_write', $3::jsonb, $4, $5) RETURNING id::text",
        AGENCY,
        application,
        json.dumps(write_payload("add_note", args)),
        SLACK_CHANNEL,
        ts,
    )
    return approval_id, ts


@pytest.mark.parametrize(
    ("case", "reason"),
    [
        ("no_account", "user_not_linked"),
        ("inactive", "user_not_linked"),
        ("bad_value", "button_value_invalid"),
        ("unknown_approval", "approval_not_found"),
        ("other_message", "other_message"),
        ("other_channel", "other_channel"),
    ],
)
def test_every_refused_click_is_logged_and_audited(
    slack_api: Api, caplog: pytest.LogCaptureFixture, case: str, reason: str
) -> None:
    (first, _), ts = shortlisted(slack_api)
    user, value, channel, clicked_ts = SLACK_APPROVER, first, SLACK_CHANNEL, ts
    if case in ("no_account", "inactive"):
        user = "U0INTRUDER"
        if case == "inactive":
            create_user(slack_api.db, "gone@example.com", slack_user_id=user, is_active=False)
    elif case == "bad_value":
        value = "not-a-uuid"
    elif case == "unknown_approval":
        value = str(uuid.uuid4())
    elif case == "other_message":
        clicked_ts = "1700000000.999999"
    elif case == "other_channel":
        channel = "C0ELSEWHERE"

    with caplog.at_level(logging.WARNING, logger="hireops.api.slack"):
        response = click(
            slack_api, click_payload(value, user=user, channel=channel, message_ts=clicked_ts)
        )

    assert response.status_code == 200
    assert _status(slack_api, first) == "pending"
    assert slack_api.rabbit.messages(APPROVAL_RESUME) == []
    [entry] = _refusals(slack_api)
    assert entry["reason"] == reason
    assert entry["slack_user_id"] == user and entry["decision"] == "approved"
    assert (entry["clicked_channel"], entry["clicked_ts"]) == (channel, clicked_ts)
    if case in ("other_message", "other_channel", "no_account", "inactive"):
        assert (entry["stored_channel"], entry["stored_ts"]) == (SLACK_CHANNEL, ts)
        assert (entry["approval_action"], entry["approval_status"]) == ("call", "pending")
    if case == "bad_value":
        assert entry["approval_id"] is None and entry["button_value"] == "not-a-uuid"
    expected_actor = f"slack:{user}" if reason == "user_not_linked" else f"user:{slack_api.user_id}"
    assert entry["actor"] == expected_actor
    assert f"approval click refused reason={reason}" in caplog.text


def test_another_agencys_approval_is_refused_without_echoing_it(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)
    other = uuid.uuid4()
    slack_api.db.execute("INSERT INTO agencies (id, name) VALUES ($1, 'Other')", other)
    try:
        slack_api.db.execute(
            "UPDATE users SET agency_id = $1 WHERE id = $2", other, slack_api.user_id
        )

        click(slack_api, click_payload(first, message_ts=ts))

        [entry] = _refusals(slack_api)
        assert entry["reason"] == "other_agency"
        assert entry["stored_channel"] is None and entry["stored_ts"] is None
        assert _status(slack_api, first) == "pending"
    finally:
        slack_api.db.execute("DELETE FROM audit_log WHERE agency_id = $1", other)
        slack_api.db.execute(
            "UPDATE users SET agency_id = $1 WHERE id = $2", uuid.UUID(AGENCY), slack_api.user_id
        )
        slack_api.db.execute("DELETE FROM agencies WHERE id = $1", other)


def test_a_click_on_the_current_ats_write_message_decides_it(slack_api: Api) -> None:
    """The Phase 5 manual-run scenario: a reposted ats_write proposal, clicked by its linked
    recruiter on the message the approval points to, is decided and queued."""
    approval_id, ts = _ats_write_approval(slack_api)

    response = click(slack_api, click_payload(approval_id, message_ts=ts))

    assert response.status_code == 200
    assert _status(slack_api, approval_id) == "approved"
    assert _refusals(slack_api) == []
    [queued] = slack_api.rabbit.messages(APPROVAL_RESUME)
    assert queued["body"]["approval_id"] == approval_id
    update = slack_api.slack.called("chat.update")[-1]
    assert "Write approved" in json.dumps(update["blocks"])


def test_an_ats_write_click_on_another_message_says_why(slack_api: Api) -> None:
    approval_id, ts = _ats_write_approval(slack_api)

    click(slack_api, click_payload(approval_id, message_ts="1798367700.000001"))

    [entry] = _refusals(slack_api)
    assert entry["reason"] == "other_message" and entry["approval_action"] == "ats_write"
    assert (entry["clicked_ts"], entry["stored_ts"]) == ("1798367700.000001", ts)
    assert _status(slack_api, approval_id) == "pending"


def test_a_crash_while_recording_is_not_reported_to_slack_as_success(
    slack_api: Api, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other way a click could look handled without being recorded: the listener fails."""
    (first, _), ts = shortlisted(slack_api)

    async def broken(*_, **__):  # noqa: ANN002, ANN003, ANN202
        raise RuntimeError("database down")

    monkeypatch.setattr("hireops.api.slack.record_decision", broken)
    response = click(slack_api, click_payload(first, message_ts=ts))

    assert response.status_code != 200
    assert _status(slack_api, first) == "pending"
