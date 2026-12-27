"""The ATS service behind the MCP tools: agency-scoped reads, and the approval gate on writes.

Real Postgres. Approvals are inserted and decided directly here, as the Slack callback would;
the callback has its own tests.
"""

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from approval_helpers import AGENCY, decide, seed_job, seed_scored_application
from conftest import Db
from pydantic import ValidationError

from hireops.core.config import Settings
from hireops.db.session import create_engine, create_sessionmaker
from hireops.mcp_ats import service
from hireops.mcp_ats.schemas import (
    AddNoteArgs,
    AddScorecardArgs,
    ScorecardIn,
    UpdateStageArgs,
    WriteArgs,
    write_payload,
)
from hireops.mcp_ats.service import AtsError, Principal, Refusal

AGENT = Principal(actor="agent:screening_pipeline", agency_id=uuid.UUID(AGENCY))
RECRUITER = Principal(actor=f"user:{uuid.uuid4()}", agency_id=uuid.UUID(AGENCY))
SCORECARD = {
    "items": [
        {"criterion": "Python experience", "rating": 4, "evidence": "Built Django APIs"},
        {"criterion": "Notice period", "rating": 3, "evidence": "Two months"},
    ],
    "overall": 3.5,
    "recommendation": "advance",
}


def run(settings: Settings, call: Callable[[Any], Awaitable[Any]]) -> Any:
    """Run `call(sessionmaker)` on a fresh engine."""

    async def go() -> Any:
        engine = create_engine(settings.database_url)
        try:
            return await call(create_sessionmaker(engine))
        finally:
            await engine.dispose()

    return asyncio.run(go())


def propose(db: Db, application_id: str, tool: str, args: WriteArgs, status: str) -> str:
    """An ats_write approval for this exact call, decided as `status` (or left pending)."""
    approval_id = db.fetchval(
        "INSERT INTO approvals (agency_id, application_id, action, payload)"
        " VALUES ($1, $2, 'ats_write', $3::jsonb) RETURNING id::text",
        AGENCY,
        application_id,
        json.dumps(write_payload(tool, args)),
    )
    if status != "pending":
        decide(db, approval_id, status)
    return approval_id


def application(db: Db, stage: str = "call_approved") -> str:
    return seed_scored_application(db, seed_job(db), stage=stage)


def scorecard_args(application_id: str, **changes: Any) -> AddScorecardArgs:
    return AddScorecardArgs(
        application_id=application_id, scorecard=ScorecardIn.model_validate(SCORECARD | changes)
    )


def add_scorecard(settings: Settings, args: AddScorecardArgs, approval_id: str, who=AGENT):  # noqa: ANN001, ANN201
    return run(settings, lambda sm: service.add_scorecard(sm, who, args, uuid.UUID(approval_id)))


def add_note(settings: Settings, args: AddNoteArgs, approval_id: str, who=AGENT):  # noqa: ANN001, ANN201
    return run(settings, lambda sm: service.add_note(sm, who, args, uuid.UUID(approval_id)))


def update_stage(settings: Settings, args: UpdateStageArgs, approval_id: str, who=AGENT):  # noqa: ANN001, ANN201
    return run(settings, lambda sm: service.update_stage(sm, who, args, uuid.UUID(approval_id)))


def audit(db: Db, action: str) -> list[dict]:
    rows = db.fetch("SELECT actor, payload FROM audit_log WHERE action = $1 ORDER BY id", action)
    return [{"actor": r["actor"], **json.loads(r["payload"])} for r in rows]


def stage(db: Db, application_id: str) -> str:
    return db.fetchval("SELECT stage FROM applications WHERE id = $1", application_id)


def executed(db: Db, approval_id: str) -> bool:
    return db.fetchval("SELECT executed_at IS NOT NULL FROM approvals WHERE id = $1", approval_id)


@pytest.fixture
def other_agency(db: Db) -> Iterator[Principal]:
    """A second agency (the MVP seeds one); removed again afterwards."""
    agency_id = uuid.uuid4()
    db.execute("INSERT INTO agencies (id, name) VALUES ($1, 'Other Agency')", agency_id)
    yield Principal(actor=f"user:{uuid.uuid4()}", agency_id=agency_id)
    db.execute("DELETE FROM audit_log WHERE agency_id = $1", agency_id)
    db.execute("DELETE FROM jobs WHERE agency_id = $1", agency_id)
    db.execute("DELETE FROM agencies WHERE id = $1", agency_id)


# --- reads -------------------------------------------------------------------------------------


def test_list_jobs_counts_stages_and_pages(db: Db, test_settings: Settings) -> None:
    first = seed_job(db, "Data Engineer")
    second = seed_job(db, "Backend Engineer")
    seed_scored_application(db, first, name="A", stage="scored")
    seed_scored_application(db, first, name="B", stage="scored")
    seed_scored_application(db, first, name="C", stage="call_approved")

    page = run(test_settings, lambda sm: service.list_jobs(sm, RECRUITER, limit=1))
    rest = run(test_settings, lambda sm: service.list_jobs(sm, RECRUITER, limit=1, offset=1))

    assert page.total == 2 and page.next_offset == 1 and rest.next_offset is None
    by_id = {job.job_id: job for job in page.jobs + rest.jobs}
    assert by_id[uuid.UUID(first)].applications_by_stage == {"scored": 2, "call_approved": 1}
    assert by_id[uuid.UUID(second)].applications_by_stage == {}


@pytest.mark.parametrize(("limit", "offset"), [(0, 0), (101, 0), (10, -1)])
def test_list_jobs_rejects_bad_paging(test_settings: Settings, limit: int, offset: int) -> None:
    with pytest.raises(ValueError, match="limit must be"):
        run(test_settings, lambda sm: service.list_jobs(sm, RECRUITER, limit=limit, offset=offset))


def test_reads_are_scoped_to_the_agency(
    db: Db, test_settings: Settings, other_agency: Principal
) -> None:
    application_id = application(db)

    jobs = run(test_settings, lambda sm: service.list_jobs(sm, other_agency))
    with pytest.raises(AtsError) as exc:
        run(
            test_settings,
            lambda sm: service.get_application(sm, other_agency, uuid.UUID(application_id)),
        )

    assert jobs.total == 0 and jobs.jobs == []
    assert exc.value.reason == Refusal.APPLICATION_NOT_FOUND


def test_get_application_shows_ats_data_but_no_contact_details(
    db: Db, test_settings: Settings
) -> None:
    application_id = application(db)
    db.execute(
        "UPDATE candidates SET email = 'asha@example.in', phone = '+91 98450 12345',"
        " resume_text = 'SECRET RESUME TEXT'"
    )
    db.execute(
        "UPDATE applications SET rationale = $1::jsonb",
        json.dumps(
            {
                "summary": "Good fit.",
                "requirements": [
                    {
                        "id": "R1",
                        "text": "Python",
                        "kind": "must",
                        "verdict": "met",
                        "evidence": ["Built Django APIs"],
                        "reason": "Shown.",
                        "evidence_rejected": False,
                    }
                ],
            }
        ),
    )
    args = scorecard_args(application_id)
    add_scorecard(
        test_settings, args, propose(db, application_id, "add_scorecard", args, "approved")
    )
    note = AddNoteArgs(application_id=application_id, body="Call went well.")
    add_note(test_settings, note, propose(db, application_id, "add_note", note, "approved"))

    detail = run(
        test_settings,
        lambda sm: service.get_application(sm, RECRUITER, uuid.UUID(application_id)),
    )

    assert detail.candidate_name == "Asha Nair" and detail.job_title.startswith("Backend")
    assert detail.stage == "screened" and detail.score_summary == "Good fit."
    assert detail.requirements[0].evidence == ["Built Django APIs"]
    assert detail.scorecard is not None and detail.scorecard.overall == 3.5
    assert [n.body for n in detail.notes] == ["Call went well."]
    assert [(a.tool, a.status, a.executed) for a in detail.approvals] == [
        ("add_scorecard", "approved", True),
        ("add_note", "approved", True),
    ]
    dumped = detail.model_dump_json()
    for secret in ("asha@example.in", "98450", "SECRET RESUME TEXT"):
        assert secret not in dumped


def test_get_unknown_application(test_settings: Settings, db: Db) -> None:
    with pytest.raises(AtsError) as exc:
        run(test_settings, lambda sm: service.get_application(sm, RECRUITER, uuid.uuid4()))

    assert exc.value.reason == Refusal.APPLICATION_NOT_FOUND


# --- approved writes ---------------------------------------------------------------------------


def test_approved_scorecard_is_written_once_and_audited(db: Db, test_settings: Settings) -> None:
    application_id = application(db)
    args = scorecard_args(application_id)
    approval_id = propose(db, application_id, "add_scorecard", args, "approved")

    result = add_scorecard(test_settings, args, approval_id)

    assert result.stage == "screened" and str(result.approval_id) == approval_id
    row = db.fetchrow("SELECT * FROM scorecards")
    assert row["overall"] == 3.5 and row["recommendation"] == "advance"
    assert row["created_by"] == AGENT.actor and str(row["approval_id"]) == approval_id
    assert json.loads(row["items"])[0]["criterion"] == "Python experience"
    assert stage(db, application_id) == "screened"
    approval = db.fetchrow("SELECT executed_at, result FROM approvals WHERE id = $1", approval_id)
    assert approval["executed_at"] is not None
    assert json.loads(approval["result"])["scorecard_id"] == str(result.scorecard_id)
    [entry] = audit(db, "ats.add_scorecard")
    assert entry["actor"] == AGENT.actor
    assert entry["approval_id"] == approval_id and entry["application_id"] == application_id
    assert entry["approved_by"].startswith("user:") and entry["via"] == "mcp"
    assert entry["to_stage"] == "screened" and len(entry["arguments_sha256"]) == 64
    assert "Django" not in json.dumps(entry)  # ids only, no scorecard content


def test_retry_with_the_same_approval_returns_the_stored_result(
    db: Db, test_settings: Settings
) -> None:
    application_id = application(db)
    args = scorecard_args(application_id)
    approval_id = propose(db, application_id, "add_scorecard", args, "approved")

    first = add_scorecard(test_settings, args, approval_id)
    again = add_scorecard(test_settings, args, approval_id)

    assert again == first
    assert db.fetchval("SELECT count(*) FROM scorecards") == 1
    assert len(audit(db, "ats.add_scorecard")) == 1


def test_concurrent_identical_calls_write_once(db: Db, test_settings: Settings) -> None:
    application_id = application(db)
    args = AddNoteArgs(application_id=application_id, body="Prefers remote work.")
    approval_id = uuid.UUID(propose(db, application_id, "add_note", args, "approved"))

    async def many(sm):  # noqa: ANN001, ANN202
        return await asyncio.gather(
            *(service.add_note(sm, AGENT, args, approval_id) for _ in range(5))
        )

    results = run(test_settings, many)

    assert len({r.note_id for r in results}) == 1
    assert db.fetchval("SELECT count(*) FROM notes") == 1
    assert len(audit(db, "ats.add_note")) == 1


def test_recruiter_calls_are_gated_and_audited_the_same_way(
    db: Db, test_settings: Settings
) -> None:
    application_id = application(db)
    args = UpdateStageArgs(application_id=application_id, to_stage="not_selected")
    approval_id = propose(db, application_id, "update_stage", args, "approved")

    result = update_stage(test_settings, args, approval_id, who=RECRUITER)

    assert (result.from_stage, result.to_stage) == ("call_approved", "not_selected")
    assert stage(db, application_id) == "not_selected"
    [entry] = audit(db, "ats.update_stage")
    assert entry["actor"] == RECRUITER.actor
    assert (entry["from_stage"], entry["to_stage"]) == ("call_approved", "not_selected")


def test_note_text_stays_out_of_the_audit_log(db: Db, test_settings: Settings) -> None:
    application_id = application(db, stage="scored")  # notes need no particular stage
    args = AddNoteArgs(application_id=application_id, body="  Asked about relocation.  ")
    approval_id = propose(db, application_id, "add_note", args, "approved")

    add_note(test_settings, args, approval_id)

    assert db.fetchval("SELECT body FROM notes") == "Asked about relocation."
    assert "relocation" not in json.dumps(audit(db, "ats.add_note"))


def test_a_failure_after_the_write_rolls_everything_back(
    db: Db, test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    application_id = application(db)
    args = AddNoteArgs(application_id=application_id, body="Will be rolled back.")
    approval_id = propose(db, application_id, "add_note", args, "approved")

    def broken_audit(*_: Any, **__: Any) -> None:
        raise RuntimeError("audit store down")

    monkeypatch.setattr(service.audit, "record", broken_audit)
    with pytest.raises(RuntimeError):
        add_note(test_settings, args, approval_id)

    assert db.fetchval("SELECT count(*) FROM notes") == 0
    assert not executed(db, approval_id)


# --- refused writes ----------------------------------------------------------------------------


def _note_args(application_id: str, body: str = "Strong SQL.") -> AddNoteArgs:
    return AddNoteArgs(application_id=application_id, body=body)


def _refusal_cases() -> list[tuple[str, Callable[[Db, str], str], Refusal]]:
    def unknown(db: Db, app: str) -> str:
        return str(uuid.uuid4())

    def pending(db: Db, app: str) -> str:
        return propose(db, app, "add_note", _note_args(app), "pending")

    def rejected(db: Db, app: str) -> str:
        return propose(db, app, "add_note", _note_args(app), "rejected")

    def call_approval(db: Db, app: str) -> str:
        approval = db.fetchval(
            "INSERT INTO approvals (agency_id, application_id, action) VALUES ($1, $2, 'call')"
            " RETURNING id::text",
            AGENCY,
            app,
        )
        decide(db, approval, "approved")
        return approval

    def other_application(db: Db, app: str) -> str:
        other = seed_scored_application(db, seed_job(db), name="Ravi", stage="call_approved")
        return propose(db, other, "add_note", _note_args(other), "approved")

    def other_tool(db: Db, app: str) -> str:
        args = UpdateStageArgs(application_id=app, to_stage="not_selected")
        return propose(db, app, "update_stage", args, "approved")

    def other_arguments(db: Db, app: str) -> str:
        return propose(db, app, "add_note", _note_args(app, "Weak SQL."), "approved")

    return [
        ("unknown approval", unknown, Refusal.APPROVAL_NOT_FOUND),
        ("pending", pending, Refusal.APPROVAL_PENDING),
        ("rejected", rejected, Refusal.APPROVAL_REJECTED),
        ("call approval", call_approval, Refusal.APPROVAL_NOT_ATS_WRITE),
        ("other application", other_application, Refusal.APPROVAL_FOR_OTHER_APPLICATION),
        ("other tool", other_tool, Refusal.APPROVAL_FOR_OTHER_TOOL),
        ("other arguments", other_arguments, Refusal.ARGUMENTS_DIFFER),
    ]


@pytest.mark.parametrize(
    ("make_approval", "reason"),
    [(make, reason) for _, make, reason in _refusal_cases()],
    ids=[name for name, _, _ in _refusal_cases()],
)
def test_write_without_a_matching_approval_is_refused(
    db: Db, test_settings: Settings, make_approval: Callable[[Db, str], str], reason: Refusal
) -> None:
    application_id = application(db)
    approval_id = make_approval(db, application_id)

    with pytest.raises(AtsError) as exc:
        add_note(test_settings, _note_args(application_id), approval_id)

    assert exc.value.reason == reason
    assert db.fetchval("SELECT count(*) FROM notes") == 0
    assert db.fetchval("SELECT count(*) FROM approvals WHERE executed_at IS NOT NULL") == 0
    [entry] = audit(db, "ats.write_refused")
    assert entry["reason"] == reason.value and entry["tool"] == "add_note"
    assert entry["approval_id"] == approval_id and entry["actor"] == AGENT.actor
    assert "SQL" not in json.dumps(entry)


def test_another_agencys_approval_is_not_found(
    db: Db, test_settings: Settings, other_agency: Principal
) -> None:
    application_id = application(db)
    args = _note_args(application_id)
    approval_id = propose(db, application_id, "add_note", args, "approved")

    with pytest.raises(AtsError) as exc:
        add_note(test_settings, args, approval_id, who=other_agency)

    assert exc.value.reason == Refusal.APPROVAL_NOT_FOUND
    assert not executed(db, approval_id)


def test_a_used_approval_cannot_authorize_a_different_call(db: Db, test_settings: Settings) -> None:
    application_id = application(db)
    approval_id = propose(db, application_id, "add_note", _note_args(application_id), "approved")
    add_note(test_settings, _note_args(application_id), approval_id)

    with pytest.raises(AtsError) as exc:
        add_note(test_settings, _note_args(application_id, "Something else."), approval_id)

    assert exc.value.reason == Refusal.ARGUMENTS_DIFFER
    assert db.fetchval("SELECT count(*) FROM notes") == 1


@pytest.mark.parametrize("current", ["scored", "awaiting_call_approval", "not_selected"])
def test_stage_change_outside_the_transition_table_is_refused(
    db: Db, test_settings: Settings, current: str
) -> None:
    application_id = application(db, stage=current)
    args = UpdateStageArgs(application_id=application_id, to_stage="not_selected")
    approval_id = propose(db, application_id, "update_stage", args, "approved")

    with pytest.raises(AtsError) as exc:
        update_stage(test_settings, args, approval_id)

    assert exc.value.reason == Refusal.INVALID_STAGE
    assert "call_approved, screened" in str(exc.value)
    assert stage(db, application_id) == current and not executed(db, approval_id)


def test_scorecard_needs_call_approved_and_only_one_per_application(
    db: Db, test_settings: Settings
) -> None:
    early = application(db, stage="scored")
    args = scorecard_args(early)
    with pytest.raises(AtsError) as exc:
        add_scorecard(test_settings, args, propose(db, early, "add_scorecard", args, "approved"))
    assert exc.value.reason == Refusal.INVALID_STAGE

    application_id = application(db)
    first = scorecard_args(application_id)
    add_scorecard(
        test_settings, first, propose(db, application_id, "add_scorecard", first, "approved")
    )
    second = scorecard_args(application_id, overall=2.0)
    with pytest.raises(AtsError) as exc:
        add_scorecard(
            test_settings, second, propose(db, application_id, "add_scorecard", second, "approved")
        )
    assert exc.value.reason == Refusal.SCORECARD_EXISTS
    assert db.fetchval("SELECT count(*) FROM scorecards") == 1


# --- input validation --------------------------------------------------------------------------

APP = str(uuid.uuid4())


@pytest.mark.parametrize(
    ("model", "data"),
    [
        (ScorecardIn, SCORECARD | {"overall": 3.25}),
        (ScorecardIn, SCORECARD | {"overall": 0.9}),
        (ScorecardIn, SCORECARD | {"recommendation": "maybe"}),
        (ScorecardIn, SCORECARD | {"items": []}),
        (ScorecardIn, SCORECARD | {"items": [SCORECARD["items"][0]] * 21}),
        (ScorecardIn, SCORECARD | {"items": [{**SCORECARD["items"][0], "rating": 6}]}),
        (ScorecardIn, SCORECARD | {"items": [{**SCORECARD["items"][0], "evidence": "  "}]}),
        (ScorecardIn, SCORECARD | {"extra": 1}),
        (AddNoteArgs, {"application_id": APP, "body": ""}),
        (AddNoteArgs, {"application_id": APP, "body": "x" * 2001}),
        (AddNoteArgs, {"application_id": "not-a-uuid", "body": "x"}),
        (UpdateStageArgs, {"application_id": APP, "to_stage": "screened"}),
        (UpdateStageArgs, {"application_id": APP, "to_stage": "hired"}),
    ],
)
def test_invalid_inputs_are_rejected(model: type, data: dict) -> None:
    with pytest.raises(ValidationError):
        model.model_validate(data)


def test_payload_is_bound_to_the_tool_and_normalized_arguments() -> None:
    args = AddNoteArgs(application_id=APP, body="  padded  ")

    assert write_payload("add_note", args) == {
        "tool": "add_note",
        "arguments": {"application_id": APP, "body": "padded"},
    }
    with pytest.raises(TypeError):
        write_payload("update_stage", args)
