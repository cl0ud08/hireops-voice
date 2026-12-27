"""The ats_write graph: propose -> Slack -> recruiter decision -> agent writes via MCP.

Real Postgres, a real MCP ATS server over HTTP, the fake Slack server, and (in the end-to-end
test) the real Slack callback and approval.resume worker. Approvals are decided directly
(`decide`) in the graph-only tests, as the Slack callback would; approval is mocked only here.
"""

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import asyncpg
import pytest
from approval_helpers import decide, seed_job, seed_scored_application
from conftest import SLACK_CHANNEL, Api, Db, Rabbit, flush_test_redis, slack_settings
from fakes import run_resumer_until
from mcp_helpers import AGENT, McpServer, running_mcp_server
from pydantic import SecretStr
from slack_sdk.web.async_client import AsyncWebClient
from test_ats_service import SCORECARD
from test_slack_callback import click, click_payload

from hireops.agent.ats_client import AtsClient, AtsUnavailable
from hireops.agent.ats_write import AtsWriteError, AtsWritePipeline, propose
from hireops.agent.checkpoint import open_checkpointer
from hireops.core.config import Settings
from hireops.db.session import create_engine, create_sessionmaker
from hireops.integrations.slack import APPROVE_ACTION, REJECT_ACTION
from hireops.mcp_ats.schemas import AddNoteArgs, AddScorecardArgs, ScorecardIn, UpdateStageArgs

PROPOSER = "cli:ats"


@pytest.fixture(scope="module")
def mcp_server(test_settings: Settings) -> Iterator[McpServer]:
    with running_mcp_server(test_settings) as server:
        yield server


@pytest.fixture
def settings(mcp_server: McpServer, fake_slack) -> Settings:  # noqa: ANN001
    return slack_settings(mcp_server.settings, fake_slack.base_url)


@dataclass
class Env:
    pipeline: AtsWritePipeline
    sessionmaker: object
    slack: AsyncWebClient


@asynccontextmanager
async def ats_env(settings: Settings) -> AsyncIterator[Env]:
    """A fresh engine, checkpointer, graph and MCP client: opening another is a 'restart'."""
    engine = create_engine(settings.database_url)
    try:
        async with open_checkpointer(settings.database_url) as checkpointer:
            sessionmaker = create_sessionmaker(engine)
            assert settings.slack_bot_token is not None
            slack = AsyncWebClient(
                token=settings.slack_bot_token.get_secret_value(),
                base_url=settings.slack_api_base_url,
            )
            yield Env(
                AtsWritePipeline(checkpointer, sessionmaker, AtsClient(settings)),
                sessionmaker,
                slack,
            )
    finally:
        await engine.dispose()


def _propose(settings: Settings, tool: str, args) -> str:  # noqa: ANN001
    async def go() -> str:
        async with ats_env(settings) as env:
            approval_id = await propose(
                env.sessionmaker,
                env.pipeline,
                env.slack,
                SLACK_CHANNEL,
                tool=tool,
                args=args,
                actor=PROPOSER,
            )
            return str(approval_id)

    return asyncio.run(go())


def _resume(settings: Settings, approval_id: str) -> bool:
    async def go() -> bool:
        async with ats_env(settings) as env:
            return await env.pipeline.resume(approval_id)

    return asyncio.run(go())


def _waiting(settings: Settings, approval_id: str) -> bool:
    async def go() -> bool:
        async with ats_env(settings) as env:
            return await env.pipeline.waiting(approval_id)

    return asyncio.run(go())


def _finished(db: Db) -> list[dict]:
    rows = db.fetch("SELECT payload FROM audit_log WHERE action = 'ats_write.finished'")
    return [json.loads(r["payload"]) for r in rows]


def _actions(db: Db) -> list[str]:
    return [r["action"] for r in db.fetch("SELECT action FROM audit_log ORDER BY id")]


def _note(application: str, body: str = "Strong SQL; prefers Bengaluru.") -> AddNoteArgs:
    return AddNoteArgs(application_id=application, body=body)


def _application(db: Db, stage: str = "call_approved") -> str:
    return seed_scored_application(db, seed_job(db), stage=stage)


def test_proposal_waits_for_a_recruiter_and_writes_nothing(
    db: Db,
    settings: Settings,
    fake_slack,  # noqa: ANN001
) -> None:
    application = _application(db)

    approval = _propose(settings, "add_note", _note(application))

    row = db.fetchrow("SELECT * FROM approvals WHERE id = $1", approval)
    assert (row["action"], row["status"]) == ("ats_write", "pending")
    assert json.loads(row["payload"]) == {
        "tool": "add_note",
        "arguments": {"application_id": application, "body": "Strong SQL; prefers Bengaluru."},
    }
    assert row["slack_channel"] == SLACK_CHANNEL and row["slack_ts"]
    assert _waiting(settings, approval)
    [post] = fake_slack.called("chat.postMessage")
    rendered = json.dumps(post["blocks"])
    assert "Strong SQL; prefers Bengaluru." in rendered and "Asha Nair" in rendered
    buttons = [b for b in post["blocks"] if b["type"] == "actions"][0]["elements"]
    assert [(b["action_id"], b["value"]) for b in buttons] == [
        (APPROVE_ACTION, approval),
        (REJECT_ACTION, approval),
    ]
    assert db.fetchval("SELECT count(*) FROM notes") == 0
    assert _actions(db) == ["approval.requested", "ats_write.posted"]


def test_scorecard_proposal_shows_every_value(db: Db, settings: Settings, fake_slack) -> None:  # noqa: ANN001
    application = _application(db)
    args = AddScorecardArgs(
        application_id=application, scorecard=ScorecardIn.model_validate(SCORECARD)
    )

    _propose(settings, "add_scorecard", args)

    rendered = json.dumps(fake_slack.called("chat.postMessage")[0]["blocks"])
    for item in SCORECARD["items"]:
        assert item["criterion"] in rendered and item["evidence"] in rendered
    assert "Overall 3.5/5" in rendered and "advance" in rendered


def test_one_pending_write_per_application(db: Db, settings: Settings) -> None:
    application = _application(db)
    _propose(settings, "add_note", _note(application))

    with pytest.raises(AtsWriteError, match="already has a pending ATS write"):
        _propose(settings, "add_note", _note(application, "Another note."))


def test_approved_write_goes_through_mcp_once(db: Db, settings: Settings) -> None:
    application = _application(db)
    approval = _propose(settings, "add_note", _note(application))
    decide(db, approval, "approved")

    assert _resume(settings, approval) is True
    assert _resume(settings, approval) is False  # finished: nothing left to do

    note = db.fetchrow("SELECT body, created_by, approval_id FROM notes")
    assert note["body"] == "Strong SQL; prefers Bengaluru."
    assert note["created_by"] == AGENT and str(note["approval_id"]) == approval
    assert _actions(db)[-2:] == ["ats.add_note", "ats_write.finished"]
    [finished] = _finished(db)
    assert finished["outcome"] == "written" and finished["decision"] == "approved"
    actor = db.fetchval("SELECT actor FROM audit_log WHERE action = 'ats.add_note'")
    assert actor == AGENT


def test_rejected_write_is_never_sent(db: Db, settings: Settings) -> None:
    application = _application(db)
    approval = _propose(settings, "add_note", _note(application))
    decide(db, approval, "rejected")

    assert _resume(settings, approval) is True

    assert db.fetchval("SELECT count(*) FROM notes") == 0
    assert not any(a.startswith("ats.") for a in _actions(db))
    assert _finished(db)[0]["outcome"] == "rejected"


def test_server_refusal_is_recorded_not_retried(db: Db, settings: Settings) -> None:
    application = _application(db)
    args = UpdateStageArgs(application_id=application, to_stage="not_selected")
    approval = _propose(settings, "update_stage", args)
    decide(db, approval, "approved")
    db.execute("UPDATE applications SET stage = 'scored'")  # moved on before the write

    assert _resume(settings, approval) is True
    assert _resume(settings, approval) is False

    assert db.fetchval("SELECT stage FROM applications") == "scored"
    assert db.fetchval("SELECT executed_at FROM approvals WHERE id = $1", approval) is None
    [finished] = _finished(db)
    assert (finished["outcome"], finished["reason"]) == ("refused", "invalid_stage")


def test_write_continues_after_the_mcp_server_was_down(
    db: Db, settings: Settings, test_settings: Settings
) -> None:
    application = _application(db)
    approval = _propose(settings, "add_note", _note(application))
    decide(db, approval, "approved")
    down = settings.model_copy(update={"mcp_resource_url": "http://127.0.0.1:9/mcp"})

    with pytest.raises(AtsUnavailable):
        _resume(down, approval)
    assert db.fetchval("SELECT count(*) FROM notes") == 0
    assert _finished(db) == []

    assert _resume(settings, approval) is True  # a fresh process, server back up
    assert db.fetchval("SELECT count(*) FROM notes") == 1
    assert _finished(db)[0]["outcome"] == "written"


def test_crash_after_the_mcp_call_does_not_write_twice(
    db: Db, settings: Settings, mcp_server: McpServer
) -> None:
    """The MCP call succeeded but the thread never saved it: the repeat is a replay."""
    application = _application(db)
    args = _note(application)
    approval = _propose(settings, "add_note", args)
    decide(db, approval, "approved")
    first = mcp_server.call(
        mcp_server.agent_token(),
        "add_note",
        {"application_id": application, "body": args.body, "approval_id": approval},
    )

    assert _resume(settings, approval) is True

    assert db.fetchval("SELECT count(*) FROM notes") == 1
    assert db.fetchval("SELECT count(*) FROM audit_log WHERE action = 'ats.add_note'") == 1
    assert str(db.fetchval("SELECT id FROM notes")) == first.structured_content["note_id"]


# --- end to end: signed Slack click -> callback -> approval.resume worker -> MCP -------------


@pytest.fixture
def e2e_api(rabbit: Rabbit, db: Db, tmp_path: Path, fake_slack, mcp_server: McpServer):  # noqa: ANN001, ANN201
    """The API with Slack configured, and settings the worker shares (same RabbitMQ topology,
    the running MCP server)."""
    from conftest import FIXTURE_RECRUITER, SLACK_APPROVER
    from fastapi.testclient import TestClient

    from hireops.api.main import create_app

    settings = slack_settings(
        rabbit.settings.model_copy(
            update={
                "storage_dir": tmp_path / "storage",
                "mcp_resource_url": mcp_server.url,
                "mcp_allowed_hosts": mcp_server.settings.mcp_allowed_hosts,
                "mcp_agent_secret": SecretStr(mcp_server.settings.require_mcp_agent_secret()),
            }
        ),
        fake_slack.base_url,
    )
    flush_test_redis(settings)
    with TestClient(create_app(settings)) as client:
        api = Api(client, settings, rabbit, db)
        api.slack = fake_slack
        api.user_id = api.login_as(
            "recruiter", email=FIXTURE_RECRUITER, slack_user_id=SLACK_APPROVER
        )
        yield api


def _finished_for(approval_id: str):  # noqa: ANN202
    async def done(connection: asyncpg.Connection) -> bool:
        return bool(
            await connection.fetchval(
                "SELECT 1 FROM audit_log WHERE action = 'ats_write.finished'"
                " AND payload->>'approval_id' = $1",
                approval_id,
            )
        )

    return done


def test_end_to_end_slack_approval_then_agent_writes_scorecard(e2e_api: Api) -> None:
    db = e2e_api.db
    application = _application(db)
    args = AddScorecardArgs(
        application_id=application, scorecard=ScorecardIn.model_validate(SCORECARD)
    )
    approval = _propose(e2e_api.settings, "add_scorecard", args)
    ts = db.fetchval("SELECT slack_ts FROM approvals WHERE id = $1", approval)

    response = click(e2e_api, click_payload(approval, message_ts=ts))
    assert response.status_code == 200
    asyncio.run(run_resumer_until(e2e_api.settings, _finished_for(approval)))

    assert db.fetchval("SELECT stage FROM applications") == "screened"
    card = db.fetchrow("SELECT overall, created_by FROM scorecards")
    assert (card["overall"], card["created_by"]) == (3.5, AGENT)
    rows = db.fetch("SELECT action, actor FROM audit_log ORDER BY id")
    trail = [(r["action"], r["actor"]) for r in rows if not r["action"].startswith("auth.")]
    assert trail == [
        ("approval.requested", PROPOSER),
        ("ats_write.posted", PROPOSER),
        ("approval.decided", f"user:{e2e_api.user_id}"),
        ("ats.add_scorecard", AGENT),
        ("ats_write.finished", AGENT),
    ]
    update = e2e_api.slack.called("chat.update")[-1]
    assert "Write approved" in json.dumps(update["blocks"])


def test_catch_up_applies_a_decision_made_while_the_worker_was_down(e2e_api: Api) -> None:
    db = e2e_api.db
    application = _application(db)
    approval = _propose(e2e_api.settings, "add_note", _note(application))
    decide(db, approval, "approved")  # recorded, but no approval.resume message was queued

    asyncio.run(run_resumer_until(e2e_api.settings, _finished_for(approval)))

    assert db.fetchval("SELECT count(*) FROM notes") == 1
