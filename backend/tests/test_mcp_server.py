"""The MCP ATS server over real Streamable HTTP: tools, schemas, validation, gating, audit.

A real server (uvicorn, free port) and the SDK's own client with a bearer token. The approval
rules themselves are tested in test_ats_service.py; here they are checked end to end.
"""

import json
import uuid
from collections.abc import Iterator

import pytest
from approval_helpers import seed_job, seed_scored_application
from conftest import Db, create_user
from mcp_helpers import AGENT, McpServer, running_mcp_server
from test_ats_service import SCORECARD, propose

from hireops.core.config import Settings
from hireops.mcp_ats.schemas import AddNoteArgs, AddScorecardArgs, ScorecardIn

TOOLS = {"list_jobs", "get_application", "update_stage", "add_scorecard", "add_note"}
WRITES = {"update_stage", "add_scorecard", "add_note"}


@pytest.fixture(scope="module")
def mcp_server(test_settings: Settings) -> Iterator[McpServer]:
    with running_mcp_server(test_settings) as server:
        yield server


def _text(result) -> str:  # noqa: ANN001
    return " ".join(getattr(c, "text", "") for c in result.content)


def _audit_actions(db: Db) -> list[str]:
    return [r["action"] for r in db.fetch("SELECT action FROM audit_log ORDER BY id")]


def test_lists_five_typed_tools(mcp_server: McpServer, db: Db) -> None:
    tools = {t.name: t for t in mcp_server.list_tools(mcp_server.agent_token())}

    assert set(tools) == TOOLS
    for name in TOOLS:
        assert tools[name].output_schema is not None, name
        assert tools[name].description
    for name in WRITES:
        assert "approval_id" in tools[name].input_schema["required"], name
        assert tools[name].annotations.read_only_hint is False
        assert tools[name].annotations.idempotent_hint is True
    for name in TOOLS - WRITES:
        assert tools[name].annotations.read_only_hint is True
    note = tools["add_note"].input_schema["properties"]["body"]
    assert note["maxLength"] == 2000
    stage = tools["update_stage"].input_schema["properties"]["to_stage"]
    assert stage.get("enum") == ["not_selected"] or stage.get("const") == "not_selected"


def test_reads_return_structured_content(mcp_server: McpServer, db: Db) -> None:
    job = seed_job(db)
    application = seed_scored_application(db, job, stage="call_approved")
    token = mcp_server.agent_token()

    jobs = mcp_server.call(token, "list_jobs", {})
    detail = mcp_server.call(token, "get_application", {"application_id": application})

    assert not jobs.is_error and jobs.structured_content["total"] == 1
    assert jobs.structured_content["jobs"][0]["applications_by_stage"] == {"call_approved": 1}
    assert not detail.is_error and detail.structured_content["stage"] == "call_approved"
    assert detail.structured_content["candidate_name"] == "Asha Nair"
    assert "email" not in json.dumps(detail.structured_content)


def test_unknown_application_is_a_tool_error(mcp_server: McpServer, db: Db) -> None:
    result = mcp_server.call(
        mcp_server.agent_token(), "get_application", {"application_id": str(uuid.uuid4())}
    )

    assert result.is_error and "application_not_found" in _text(result)


def _valid_note(application: str) -> dict:
    return {"application_id": application, "body": "ok", "approval_id": str(uuid.uuid4())}


@pytest.mark.parametrize(
    ("tool", "changes"),
    [
        ("add_note", {"body": ""}),
        ("add_note", {"body": "   "}),
        ("add_note", {"body": "x" * 2001}),
        ("add_note", {"application_id": "not-a-uuid"}),
        ("add_note", {"approval_id": None}),
        # Unknown top-level arguments are ignored by the SDK; nested models forbid them.
        ("add_scorecard", {"scorecard": {**SCORECARD, "extra": 1}}),
        ("update_stage", {"to_stage": "hired"}),
        ("add_scorecard", {"scorecard": {**SCORECARD, "overall": 3.25}}),
        (
            "add_scorecard",
            {
                "scorecard": {
                    **SCORECARD,
                    "items": [{"criterion": "x", "rating": 6, "evidence": "y"}],
                }
            },
        ),
    ],
)
def test_invalid_arguments_are_refused_before_any_write(
    mcp_server: McpServer, db: Db, tool: str, changes: dict
) -> None:
    application = seed_scored_application(db, seed_job(db), stage="call_approved")
    base = {
        "add_note": _valid_note(application),
        "update_stage": {
            "application_id": application,
            "to_stage": "not_selected",
            "approval_id": str(uuid.uuid4()),
        },
        "add_scorecard": {
            "application_id": application,
            "scorecard": SCORECARD,
            "approval_id": str(uuid.uuid4()),
        },
    }[tool]
    arguments = {k: v for k, v in (base | changes).items() if v is not None}

    result = mcp_server.call(mcp_server.agent_token(), tool, arguments)

    assert result.is_error
    assert db.fetchval("SELECT count(*) FROM notes") == 0
    assert db.fetchval("SELECT stage FROM applications") == "call_approved"
    assert _audit_actions(db) == []


def test_write_without_approval_is_refused_and_audited(mcp_server: McpServer, db: Db) -> None:
    application = seed_scored_application(db, seed_job(db), stage="call_approved")
    args = AddNoteArgs(application_id=application, body="Strong SQL.")
    approval = propose(db, application, "add_note", args, "pending")

    result = mcp_server.call(
        mcp_server.agent_token(),
        "add_note",
        {"application_id": application, "body": "Strong SQL.", "approval_id": approval},
    )

    assert result.is_error and "approval_pending:" in _text(result)
    assert db.fetchval("SELECT count(*) FROM notes") == 0
    assert _audit_actions(db) == ["ats.write_refused"]


def test_approved_writes_by_recruiter_and_agent(mcp_server: McpServer, db: Db) -> None:
    application = seed_scored_application(db, seed_job(db), stage="call_approved")
    user_id = create_user(db, "asha@agency.in")
    note = AddNoteArgs(application_id=application, body="Strong SQL.")
    note_approval = propose(db, application, "add_note", note, "approved")
    card = AddScorecardArgs(
        application_id=application, scorecard=ScorecardIn.model_validate(SCORECARD)
    )
    card_approval = propose(db, application, "add_scorecard", card, "approved")
    note_call = {"application_id": application, "body": "Strong SQL.", "approval_id": note_approval}

    by_recruiter = mcp_server.call(mcp_server.user_token(user_id), "add_note", note_call)
    retried = mcp_server.call(mcp_server.user_token(user_id), "add_note", note_call)
    by_agent = mcp_server.call(
        mcp_server.agent_token(),
        "add_scorecard",
        {"application_id": application, "scorecard": SCORECARD, "approval_id": card_approval},
    )

    assert (
        not by_recruiter.is_error and retried.structured_content == by_recruiter.structured_content
    )
    assert not by_agent.is_error and by_agent.structured_content["stage"] == "screened"
    assert db.fetchval("SELECT count(*) FROM notes") == 1
    rows = db.fetch("SELECT action, actor FROM audit_log ORDER BY id")
    assert [(r["action"], r["actor"]) for r in rows] == [
        ("ats.add_note", f"user:{user_id}"),
        ("ats.add_scorecard", AGENT),
    ]
