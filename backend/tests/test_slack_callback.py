"""POST /slack/events: signed Approve/Reject clicks, verified by Bolt with the signing secret.

Requests are signed here exactly as Slack signs them (slack_sdk's SignatureVerifier with the
test secret) and checked by the app's real verification. Slack's Web API is the fake server.
"""

import json
import time
import uuid
from urllib.parse import urlencode

import pytest
from approval_helpers import seed_job, seed_scored_application
from conftest import SLACK_APPROVER, SLACK_CHANNEL, SLACK_SIGNING_SECRET, Api, create_user
from slack_sdk.signature import SignatureVerifier

from hireops.integrations.slack import APPROVE_ACTION, REJECT_ACTION
from hireops.workers.broker import APPROVAL_RESUME


def click_payload(
    approval_id: str,
    *,
    action_id: str = APPROVE_ACTION,
    user: str = SLACK_APPROVER,
    channel: str = SLACK_CHANNEL,
    message_ts: str,
) -> dict:
    """A block_actions payload with the fields Slack documents (reference/interaction-payloads)."""
    return {
        "type": "block_actions",
        "user": {"id": user, "username": "recruiter", "team_id": "T0TEST"},
        "api_app_id": "A0TEST",
        "team": {"id": "T0TEST", "domain": "hireops-dev"},
        "container": {
            "type": "message",
            "message_ts": message_ts,
            "channel_id": channel,
            "is_ephemeral": False,
        },
        "channel": {"id": channel, "name": "hireops-approvals"},
        "message": {"ts": message_ts, "type": "message"},
        "trigger_id": "123.456.abc",
        "response_url": "https://hooks.slack.com/actions/T0TEST/1/abc",
        "actions": [
            {
                "type": "button",
                "action_id": action_id,
                "block_id": f"approval:{approval_id}",
                "value": approval_id,
                "action_ts": "1765900001.000100",
            }
        ],
    }


def signed(payload: dict, *, secret: str = SLACK_SIGNING_SECRET, timestamp: int | None = None):
    body = urlencode({"payload": json.dumps(payload)})
    ts = str(int(time.time()) if timestamp is None else timestamp)
    signature = SignatureVerifier(secret).generate_signature(timestamp=ts, body=body)
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Slack-Request-Timestamp": ts,
        "X-Slack-Signature": signature,
    }
    return body, headers


def click(api: Api, payload: dict, **sign):  # noqa: ANN003, ANN201
    body, headers = signed(payload, **sign)
    return api.client.post("/slack/events", content=body, headers=headers)


def shortlisted(api: Api, n: int = 2) -> tuple[list[str], str]:
    """n pending approvals posted in one message: (approval ids, message ts)."""
    job = seed_job(api.db)
    for i in range(n):
        seed_scored_application(api.db, job, name=f"Candidate {i}", score=90.0 - i)
    body = api.client.post(f"/jobs/{job}/shortlist", params={"k": n}).json()
    return [i["approval_id"] for i in body["items"]], body["slack_ts"]


def approval(api: Api, approval_id: str):  # noqa: ANN201
    return api.db.fetchrow("SELECT * FROM approvals WHERE id = $1", approval_id)


def decided_audits(api: Api) -> int:
    return api.db.fetchval("SELECT count(*) FROM audit_log WHERE action = 'approval.decided'")


@pytest.mark.parametrize(
    ("action_id", "status"), [(APPROVE_ACTION, "approved"), (REJECT_ACTION, "rejected")]
)
def test_a_signed_click_records_the_decision_and_queues_the_resume(
    slack_api: Api, action_id: str, status: str
) -> None:
    (first, second), ts = shortlisted(slack_api)

    response = click(slack_api, click_payload(first, action_id=action_id, message_ts=ts))

    assert response.status_code == 200
    row = approval(slack_api, first)
    assert row["status"] == status and row["decided_by"] == f"user:{slack_api.user_id}"
    assert row["decided_at"] is not None
    assert approval(slack_api, second)["status"] == "pending"
    audit = slack_api.db.fetchrow(
        "SELECT actor, payload FROM audit_log WHERE action = 'approval.decided'"
    )
    assert audit["actor"] == f"user:{slack_api.user_id}"
    payload = json.loads(audit["payload"])
    assert (payload["decision"], payload["slack_user_id"]) == (status, SLACK_APPROVER)

    [message] = slack_api.rabbit.messages(APPROVAL_RESUME)
    assert message["body"]["approval_id"] == first
    assert message["body"]["application_id"] == str(row["application_id"])

    # The message is re-rendered: the decided candidate shows the decision, the other keeps
    # its buttons.
    [update] = slack_api.slack.called("chat.update")
    assert (update["channel"], update["ts"]) == (SLACK_CHANNEL, ts)
    actions = [b for b in update["blocks"] if b["type"] == "actions"]
    assert [b["block_id"] for b in actions] == [f"approval:{second}"]
    contexts = [b["elements"][0]["text"] for b in update["blocks"] if b["type"] == "context"]
    assert len(contexts) == 1 and f"<@{SLACK_APPROVER}>" in contexts[0]


def test_bad_signature_is_rejected(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)

    response = click(slack_api, click_payload(first, message_ts=ts), secret="wrong-secret")

    assert response.status_code == 401
    assert approval(slack_api, first)["status"] == "pending"
    assert slack_api.rabbit.messages(APPROVAL_RESUME) == []


def test_tampered_body_is_rejected(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)
    body, headers = signed(click_payload(first, action_id=REJECT_ACTION, message_ts=ts))
    tampered = body.replace(REJECT_ACTION, APPROVE_ACTION)

    response = slack_api.client.post("/slack/events", content=tampered, headers=headers)

    assert response.status_code == 401
    assert approval(slack_api, first)["status"] == "pending"


def test_a_request_older_than_five_minutes_is_rejected(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)

    response = click(
        slack_api, click_payload(first, message_ts=ts), timestamp=int(time.time()) - 6 * 60
    )

    assert response.status_code == 401
    assert approval(slack_api, first)["status"] == "pending"


def test_unsigned_request_is_rejected(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)
    body = urlencode({"payload": json.dumps(click_payload(first, message_ts=ts))})

    response = slack_api.client.post(
        "/slack/events",
        content=body,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )

    assert response.status_code == 401
    assert approval(slack_api, first)["status"] == "pending"


@pytest.mark.parametrize("who", ["no_account", "inactive", "account_not_linked", "bad_value"])
def test_a_click_by_someone_not_linked_and_active_changes_nothing(slack_api: Api, who: str) -> None:
    (first, _), ts = shortlisted(slack_api)
    if who == "inactive":
        create_user(slack_api.db, "gone@example.com", slack_user_id="U0INTRUDER", is_active=False)
    if who == "account_not_linked":
        create_user(slack_api.db, "unlinked@example.com", role="admin")
    value = "not-a-uuid" if who == "bad_value" else first

    response = click(slack_api, click_payload(value, user="U0INTRUDER", message_ts=ts))

    assert response.status_code == 200  # acknowledged, so Slack shows no error
    assert approval(slack_api, first)["status"] == "pending"
    assert slack_api.rabbit.messages(APPROVAL_RESUME) == []
    [note] = slack_api.slack.called("chat.postEphemeral")
    assert note["user"] == "U0INTRUDER" and "not allowed" in note["text"]
    assert slack_api.slack.called("chat.update") == []


@pytest.mark.parametrize("value", [str(uuid.uuid4()), "not-a-uuid"])
def test_an_unknown_approval_is_refused(slack_api: Api, value: str) -> None:
    _, ts = shortlisted(slack_api)

    response = click(slack_api, click_payload(value, message_ts=ts))

    assert response.status_code == 200
    assert decided_audits(slack_api) == 0
    [note] = slack_api.slack.called("chat.postEphemeral")
    assert "not found" in note["text"]


def test_a_button_replayed_from_another_message_is_refused(slack_api: Api) -> None:
    (first, _), _ = shortlisted(slack_api)

    click(slack_api, click_payload(first, message_ts="1700000000.999999"))
    click(slack_api, click_payload(first, channel="C0ELSEWHERE", message_ts="1765900000.000001"))

    assert approval(slack_api, first)["status"] == "pending"
    assert decided_audits(slack_api) == 0


def test_a_double_click_or_a_race_has_one_winner(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)

    click(slack_api, click_payload(first, message_ts=ts))
    click(slack_api, click_payload(first, message_ts=ts))
    click(slack_api, click_payload(first, action_id=REJECT_ACTION, message_ts=ts))

    assert approval(slack_api, first)["status"] == "approved"
    assert decided_audits(slack_api) == 1
    assert len(slack_api.rabbit.messages(APPROVAL_RESUME)) == 1
    notes = [n["text"] for n in slack_api.slack.called("chat.postEphemeral")]
    assert notes == [f"Already approved by <@{SLACK_APPROVER}>."] * 2


def test_a_failed_message_update_still_records_the_decision(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)
    slack_api.slack.fail["chat.update"] = "message_not_found"

    response = click(slack_api, click_payload(first, message_ts=ts))

    assert response.status_code == 200
    assert approval(slack_api, first)["status"] == "approved"
    assert len(slack_api.rabbit.messages(APPROVAL_RESUME)) == 1


def test_without_slack_configured_the_callback_is_503(api: Api) -> None:
    response = api.client.post("/slack/events", content="payload={}")

    assert response.status_code == 503


def test_a_linked_admin_can_decide_too(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)
    admin = create_user(slack_api.db, "boss@example.com", role="admin", slack_user_id="U0BOSS")

    click(slack_api, click_payload(first, user="U0BOSS", message_ts=ts))

    assert approval(slack_api, first)["decided_by"] == f"user:{admin}"


def test_deactivating_a_user_stops_their_clicks_at_once(slack_api: Api) -> None:
    (first, _), ts = shortlisted(slack_api)
    slack_api.db.execute(
        "UPDATE users SET is_active = false WHERE slack_user_id = $1", SLACK_APPROVER
    )

    click(slack_api, click_payload(first, message_ts=ts))

    assert approval(slack_api, first)["status"] == "pending"
    [note] = slack_api.slack.called("chat.postEphemeral")
    assert "not allowed" in note["text"]


def test_decisions_from_before_phase_4_still_render(slack_api: Api) -> None:
    (first, second), ts = shortlisted(slack_api)
    slack_api.db.execute(
        "UPDATE approvals SET status = 'approved', decided_by = 'slack:U0OLD', decided_at = now()"
        " WHERE id = $1::uuid",
        first,
    )

    click(slack_api, click_payload(second, message_ts=ts))

    [update] = slack_api.slack.called("chat.update")
    contexts = [b["elements"][0]["text"] for b in update["blocks"] if b["type"] == "context"]
    assert any("<@U0OLD>" in c for c in contexts)
    assert any(f"<@{SLACK_APPROVER}>" in c for c in contexts)
