"""Phase 4 acceptance: approvals and writes are audited with the user who did them.

One flow through every user-facing write: log in, create a job, upload a resume, shortlist,
approve in Slack, manage a user, log out. Each entry names the right actor, and no payload
holds a password, a session or CSRF token, or a contact detail.
"""

import json
import re
from pathlib import Path

import pytest
from approval_helpers import seed_scored_application
from conftest import SLACK_APPROVER, TEST_PASSWORD, Api, create_user
from test_slack_callback import click, click_payload

from hireops.agent.pipeline import ACTOR as PIPELINE_ACTOR
from scripts.generate_synthetic_data import generate

EMAIL = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+")


@pytest.fixture(scope="module")
def resume(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    out: Path = tmp_path_factory.mktemp("audit-data")
    generate(out, seed=42, count=1)
    return (out / "resumes/resume_01.pdf").read_bytes()


def _entries(api: Api) -> list[tuple[str, str, dict]]:
    rows = api.db.fetch("SELECT actor, action, payload FROM audit_log ORDER BY id")
    return [(r["actor"], r["action"], json.loads(r["payload"])) for r in rows]


def test_every_write_is_audited_with_its_user(slack_api: Api, resume: bytes) -> None:
    recruiter = f"user:{slack_api.user_id}"
    secrets = [
        TEST_PASSWORD,
        "a-long-password",
        slack_api.client.cookies["hireops_session"],
        slack_api.client.cookies["hireops_csrf"],
    ]

    job = slack_api.create_job()
    upload = slack_api.client.post(
        f"/jobs/{job}/applications", files={"file": ("r.pdf", resume, "application/pdf")}
    )
    assert upload.status_code == 202, upload.text
    seed_scored_application(slack_api.db, job, name="Asha Nair", score=91.0)
    shortlist = slack_api.client.post(f"/jobs/{job}/shortlist?k=1")
    assert shortlist.status_code == 200, shortlist.text
    item = shortlist.json()["items"][0]
    click(slack_api, click_payload(item["approval_id"], message_ts=shortlist.json()["slack_ts"]))
    assert slack_api.client.post("/auth/logout").status_code == 204

    admin_id = create_user(slack_api.db, "admin@example.com", role="admin")
    slack_api.login("admin@example.com")
    secrets += [slack_api.client.cookies["hireops_session"]]
    new = slack_api.client.post(
        "/users",
        json={"email": "meena@example.com", "password": "a-long-password", "role": "recruiter"},
    ).json()
    slack_api.client.patch(f"/users/{new['id']}", json={"slack_user_id": "U0MEENA"})
    slack_api.logout_client()
    slack_api.login("admin@example.com", "wrong-password-123")

    admin = f"user:{admin_id}"
    actors = {}
    for actor, action, _ in _entries(slack_api):
        actors.setdefault(action, set()).add(actor)
    assert actors == {
        "auth.login": {recruiter, admin},
        "job.created": {recruiter},
        "application.received": {recruiter},
        "shortlist.requested": {recruiter},
        "approval.requested": {PIPELINE_ACTOR},  # the graph, started by the request above
        "shortlist.posted": {recruiter},
        "approval.decided": {recruiter},  # the linked Slack member's account
        "auth.logout": {recruiter},
        "user.created": {admin},
        "user.updated": {admin},
        "auth.login_failed": {"anonymous"},
    }

    decided = next(p for _, a, p in _entries(slack_api) if a == "approval.decided")
    assert decided["slack_user_id"] == SLACK_APPROVER
    requested = next(p for _, a, p in _entries(slack_api) if a == "shortlist.requested")
    assert requested == {"job_id": job, "k": 1, "approval_ids": [item["approval_id"]]}

    for _, action, payload in _entries(slack_api):
        text = json.dumps(payload)
        assert not EMAIL.search(text), (action, text)  # no email addresses
        assert "Asha" not in text, (action, text)  # no candidate names
        for secret in secrets:
            assert secret not in text, action


def test_a_failed_slack_post_still_records_who_asked(slack_api: Api) -> None:
    job = slack_api.create_job()
    seed_scored_application(slack_api.db, job, name="Asha Nair", score=91.0)
    slack_api.slack.fail["chat.postMessage"] = "not_in_channel"

    response = slack_api.client.post(f"/jobs/{job}/shortlist?k=1")

    assert response.status_code == 502
    actions = {a: actor for actor, a, _ in _entries(slack_api)}
    assert actions["shortlist.requested"] == f"user:{slack_api.user_id}"
    assert "shortlist.posted" not in actions


def test_refused_requests_write_no_audit_beyond_failed_logins(anon_api: Api) -> None:
    anon_api.client.post("/jobs", json={"title": "T", "jd_text": "D"})
    anon_api.login_as("recruiter")
    anon_api.client.post("/users", json={})  # 403: recruiter

    assert [a for _, a, _ in _entries(anon_api)] == ["auth.login"]
