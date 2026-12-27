"""The development CLI that proposes ATS writes (Phase 5, D8)."""

import json
import uuid
from pathlib import Path

import pytest
from approval_helpers import seed_job, seed_scored_application
from conftest import SLACK_CHANNEL, Db, slack_settings
from test_ats_service import SCORECARD

from hireops.cli import ats as cli
from hireops.core.config import Settings


@pytest.fixture
def settings(test_settings: Settings, fake_slack) -> Settings:  # noqa: ANN001
    return slack_settings(test_settings, fake_slack.base_url)


def _args_file(tmp_path: Path, data: object) -> str:
    path = tmp_path / "args.json"
    path.write_text(json.dumps(data))
    return str(path)


def _propose(settings: Settings, application: str, tool: str, args_path: str) -> int:
    argv = ["propose", "--application", application, "--tool", tool, "--args", args_path]
    return cli.main(argv, settings=settings)


def test_propose_creates_a_pending_approval_and_posts_it(
    db: Db,
    settings: Settings,
    fake_slack,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,  # noqa: ANN001
) -> None:
    application = seed_scored_application(db, seed_job(db), stage="call_approved")

    code = _propose(
        settings, application, "add_scorecard", _args_file(tmp_path, {"scorecard": SCORECARD})
    )

    assert code == 0
    approval = db.fetchrow("SELECT id, status, payload, slack_channel FROM approvals")
    assert f"approval {approval['id']}" in capsys.readouterr().out
    assert approval["status"] == "pending" and approval["slack_channel"] == SLACK_CHANNEL
    assert json.loads(approval["payload"])["tool"] == "add_scorecard"
    assert len(fake_slack.called("chat.postMessage")) == 1
    assert db.fetchval("SELECT count(*) FROM scorecards") == 0  # nothing written yet
    actor = db.fetchval("SELECT actor FROM audit_log WHERE action = 'approval.requested'")
    assert actor == "cli:ats"


@pytest.mark.parametrize(
    ("tool", "data", "error"),
    [
        ("add_note", {"body": ""}, "invalid add_note arguments"),
        ("add_note", {"body": "x", "approval_id": str(uuid.uuid4())}, "leave application_id"),
        ("update_stage", {"to_stage": "hired"}, "invalid update_stage arguments"),
        ("add_scorecard", {"scorecard": {**SCORECARD, "overall": 7}}, "invalid add_scorecard"),
        ("add_note", ["not", "an", "object"], "must hold a JSON object"),
    ],
)
def test_invalid_arguments_create_nothing(
    db: Db,
    settings: Settings,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,
    tool: str,
    data: object,
    error: str,
) -> None:
    application = seed_scored_application(db, seed_job(db), stage="call_approved")

    assert _propose(settings, application, tool, _args_file(tmp_path, data)) == 1

    assert error in capsys.readouterr().err
    assert db.fetchval("SELECT count(*) FROM approvals") == 0


def test_unknown_application(db: Db, settings: Settings, tmp_path: Path, capsys) -> None:  # noqa: ANN001
    code = _propose(settings, str(uuid.uuid4()), "add_note", _args_file(tmp_path, {"body": "x"}))

    assert code == 1 and "no application" in capsys.readouterr().err


def test_refused_in_production(
    db: Db, settings: Settings, tmp_path: Path, capsys: pytest.CaptureFixture
) -> None:
    application = seed_scored_application(db, seed_job(db), stage="call_approved")
    production = settings.model_copy(update={"environment": "production"})

    assert _propose(production, application, "add_note", _args_file(tmp_path, {"body": "x"})) == 1

    assert "development only" in capsys.readouterr().err
    assert db.fetchval("SELECT count(*) FROM approvals") == 0


def test_needs_slack(db: Db, test_settings: Settings, tmp_path: Path, capsys) -> None:  # noqa: ANN001
    application = seed_scored_application(db, seed_job(db), stage="call_approved")

    assert (
        _propose(test_settings, application, "add_note", _args_file(tmp_path, {"body": "x"})) == 1
    )

    assert "Slack is not configured" in capsys.readouterr().err


def test_failed_post_names_the_approval_and_repost_sends_it(
    db: Db,
    settings: Settings,
    fake_slack,
    tmp_path: Path,
    capsys: pytest.CaptureFixture,  # noqa: ANN001
) -> None:
    application = seed_scored_application(db, seed_job(db), stage="call_approved")
    fake_slack.fail["chat.postMessage"] = "not_in_channel"

    assert _propose(settings, application, "add_note", _args_file(tmp_path, {"body": "x"})) == 1
    approval = str(db.fetchval("SELECT id FROM approvals"))
    err = capsys.readouterr().err
    assert "not_in_channel" in err and f"repost --approval {approval}" in err
    assert db.fetchval("SELECT slack_ts FROM approvals") is None

    del fake_slack.fail["chat.postMessage"]
    assert cli.main(["repost", "--approval", approval], settings=settings) == 0
    assert db.fetchval("SELECT slack_ts FROM approvals") is not None
    assert cli.main(["repost", "--approval", approval], settings=settings) == 0  # no second post
    assert len([c for c in fake_slack.called("chat.postMessage")]) == 2  # failed one + repost
