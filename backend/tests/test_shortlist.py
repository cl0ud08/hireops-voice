"""POST /jobs/{job_id}/shortlist: top-k to Slack, idempotent, failure-safe (fake Slack server)."""

import asyncio

from approval_helpers import seed_job, seed_scored_application
from conftest import SLACK_CHANNEL, Api
from redis.asyncio import Redis

from hireops.integrations.slack import (
    APPROVE_ACTION,
    REJECT_ACTION,
    ShortlistEntry,
    shortlist_message,
)

SCORES = [55.0, 91.0, 72.5, 88.0, 40.0, 79.0, 66.0]  # 7 scored applications


def _seed(api: Api) -> tuple[str, dict[float, str]]:
    job = seed_job(api.db)
    by_score = {
        score: seed_scored_application(api.db, job, name=f"Candidate {score:g}", score=score)
        for score in SCORES
    }
    seed_scored_application(api.db, job, name="Unscored", score=99.0, stage="parsed")
    seed_scored_application(api.db, seed_job(api.db, "Other job"), name="Elsewhere", score=99.5)
    return job, by_score


def _actions(blocks: list[dict]) -> list[dict]:
    return [b for b in blocks if b["type"] == "actions"]


def test_posts_the_top_k_in_score_order(slack_api: Api) -> None:
    job, by_score = _seed(slack_api)

    response = slack_api.client.post(f"/jobs/{job}/shortlist", params={"k": 5})

    assert response.status_code == 200, response.text
    body = response.json()
    top = sorted(SCORES, reverse=True)[:5]
    assert [i["score"] for i in body["items"]] == top
    assert [i["application_id"] for i in body["items"]] == [by_score[s] for s in top]
    assert body["posted"] == 5 and body["slack_channel"] == SLACK_CHANNEL

    [post] = slack_api.slack.called("chat.postMessage")
    assert post["channel"] == SLACK_CHANNEL
    assert "Backend Engineer (Python)" in post["text"]
    actions = _actions(post["blocks"])
    approvals = [i["approval_id"] for i in body["items"]]
    assert [a["block_id"] for a in actions] == [f"approval:{a}" for a in approvals]
    for block, approval in zip(actions, approvals, strict=True):
        approve, reject = block["elements"]
        assert (approve["action_id"], approve["style"], approve["value"]) == (
            APPROVE_ACTION,
            "primary",
            approval,
        )
        assert "confirm" in approve
        assert (reject["action_id"], reject["style"], reject["value"]) == (
            REJECT_ACTION,
            "danger",
            approval,
        )

    rows = slack_api.db.fetch("SELECT status, slack_channel, slack_ts FROM approvals")
    assert len(rows) == 5
    assert {(r["status"], r["slack_channel"], r["slack_ts"]) for r in rows} == {
        ("pending", SLACK_CHANNEL, body["slack_ts"])
    }
    stages = slack_api.db.fetch("SELECT stage FROM applications WHERE stage <> 'scored'")
    assert sorted(r["stage"] for r in stages) == ["awaiting_call_approval"] * 5 + ["parsed"]
    assert (
        slack_api.db.fetchval("SELECT count(*) FROM audit_log WHERE action = 'shortlist.posted'")
        == 1
    )


def test_calling_again_posts_nothing_new_and_a_larger_k_extends(slack_api: Api) -> None:
    job, by_score = _seed(slack_api)
    first = slack_api.client.post(f"/jobs/{job}/shortlist").json()

    again = slack_api.client.post(f"/jobs/{job}/shortlist").json()

    assert again["posted"] == 0 and again["slack_ts"] is None
    assert [i["approval_id"] for i in again["items"]] == [i["approval_id"] for i in first["items"]]
    assert len(slack_api.slack.called("chat.postMessage")) == 1
    assert slack_api.db.fetchval("SELECT count(*) FROM approvals") == 5

    extended = slack_api.client.post(f"/jobs/{job}/shortlist", params={"k": 6}).json()

    assert extended["posted"] == 1
    sixth = sorted(SCORES, reverse=True)[5]
    [_, post] = slack_api.slack.called("chat.postMessage")
    assert [a["block_id"] for a in _actions(post["blocks"])] == [
        f"approval:{i['approval_id']}"
        for i in extended["items"]
        if i["application_id"] == by_score[sixth]
    ]


def test_a_failed_post_keeps_the_approvals_and_a_retry_posts_them(slack_api: Api) -> None:
    job, _ = _seed(slack_api)
    slack_api.slack.fail["chat.postMessage"] = "channel_not_found"

    failed = slack_api.client.post(f"/jobs/{job}/shortlist")

    assert failed.status_code == 502
    assert "call again" in failed.json()["detail"]
    rows = slack_api.db.fetch("SELECT status, slack_ts FROM approvals")
    assert len(rows) == 5 and {(r["status"], r["slack_ts"]) for r in rows} == {("pending", None)}

    del slack_api.slack.fail["chat.postMessage"]
    retried = slack_api.client.post(f"/jobs/{job}/shortlist").json()

    assert retried["posted"] == 5
    assert slack_api.db.fetchval("SELECT count(*) FROM approvals WHERE slack_ts IS NULL") == 0


def test_no_scored_applications_posts_nothing(slack_api: Api) -> None:
    job = seed_job(slack_api.db)
    seed_scored_application(slack_api.db, job, stage="parsed")

    body = slack_api.client.post(f"/jobs/{job}/shortlist").json()

    assert body["items"] == [] and body["posted"] == 0
    assert slack_api.slack.called("chat.postMessage") == []


def test_unknown_job_is_404(slack_api: Api) -> None:
    response = slack_api.client.post("/jobs/00000000-0000-4000-8000-00000000dead/shortlist")

    assert response.status_code == 404


def test_k_is_bounded(slack_api: Api) -> None:
    job = seed_job(slack_api.db)

    for k in (0, 21):
        assert slack_api.client.post(f"/jobs/{job}/shortlist", params={"k": k}).status_code == 422


def test_a_concurrent_shortlist_for_the_same_job_is_refused(slack_api: Api) -> None:
    job, _ = _seed(slack_api)

    async def hold_lock() -> None:
        redis = Redis.from_url(slack_api.settings.redis_url)
        await redis.set(f"hireops:shortlist:{job}", "held", ex=30)
        await redis.aclose()

    async def release_lock() -> None:
        redis = Redis.from_url(slack_api.settings.redis_url)
        await redis.delete(f"hireops:shortlist:{job}")
        await redis.aclose()

    asyncio.run(hold_lock())
    try:
        response = slack_api.client.post(f"/jobs/{job}/shortlist")
    finally:
        asyncio.run(release_lock())

    assert response.status_code == 409
    assert slack_api.slack.called("chat.postMessage") == []


def test_without_slack_configured_the_endpoint_is_503(api: Api) -> None:
    job = seed_job(api.db)

    response = api.client.post(f"/jobs/{job}/shortlist")

    assert response.status_code == 503
    assert "SLACK_SETUP" in response.json()["detail"]


# --- message rendering -----------------------------------------------------------------------


def _entry(**overrides) -> ShortlistEntry:
    values = {
        "approval_id": "a1",
        "application_id": "p1",
        "candidate_name": "Asha Nair",
        "current_title": "Software Engineer",
        "score": 80.0,
        "summary": "4/5 must-haves met.",
        "status": "pending",
        "decided_by": None,
    } | overrides
    return ShortlistEntry(**values)


def test_message_escapes_slack_control_characters() -> None:
    _, blocks = shortlist_message("R&D <Lead>", [_entry(candidate_name="<!channel> & co")])

    rendered = str(blocks)
    assert "<!channel>" not in rendered
    assert "&lt;!channel&gt; &amp; co" in rendered
    assert "R&amp;D &lt;Lead&gt;" in rendered


def test_decided_entries_show_the_decision_instead_of_buttons() -> None:
    _, blocks = shortlist_message(
        "Backend",
        [
            _entry(status="approved", decided_by="slack:U0APPROVER"),
            _entry(approval_id="a2", status="rejected", decided_by="slack:U0OTHER"),
            _entry(approval_id="a3"),
        ],
    )

    assert len(_actions(blocks)) == 1
    contexts = [b["elements"][0]["text"] for b in blocks if b["type"] == "context"]
    assert contexts == ["✅ Call approved by <@U0APPROVER>", "❌ Rejected by <@U0OTHER>"]
