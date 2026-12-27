"""Typed inputs and outputs of the MCP ATS tools (Phase 5).

Inputs forbid unknown fields and are validated before anything touches the database. The
arguments of a write tool (everything except `approval_id`) are what an `ats_write` approval
is bound to: `canonical_arguments()` gives the one JSON form both sides are compared in.
"""

import hashlib
import json
import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from hireops.db.models import NOTE_MAX_LENGTH, ApplicationStage, ScorecardRecommendation


def _text(max_length: int) -> Any:
    return Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=max_length)
    ]


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


# --- write tool arguments ---------------------------------------------------------------------


class ScorecardItem(_Input):
    criterion: _text(200) = Field(description="What was assessed, e.g. a screening question")
    rating: int = Field(ge=1, le=5, description="1 (poor) to 5 (excellent)")
    evidence: _text(1000) = Field(description="What the candidate said or showed")


class ScorecardIn(_Input):
    items: list[ScorecardItem] = Field(min_length=1, max_length=20)
    overall: float = Field(ge=1, le=5, description="1.0 to 5.0, at most one decimal place")
    recommendation: ScorecardRecommendation

    @field_validator("overall")
    @classmethod
    def _one_decimal(cls, value: float) -> float:
        if round(value, 1) != value:
            raise ValueError("overall must have at most one decimal place")
        return value


# Stages a recruiter can move an application to through update_stage (SPEC §3, Phase 5).
StageTarget = Literal["not_selected"]


class UpdateStageArgs(_Input):
    application_id: uuid.UUID
    to_stage: StageTarget


class AddScorecardArgs(_Input):
    application_id: uuid.UUID
    scorecard: ScorecardIn


NoteBody = _text(NOTE_MAX_LENGTH)


class AddNoteArgs(_Input):
    application_id: uuid.UUID
    body: NoteBody


WriteArgs = UpdateStageArgs | AddScorecardArgs | AddNoteArgs

WRITE_TOOLS: dict[str, type[WriteArgs]] = {
    "update_stage": UpdateStageArgs,
    "add_scorecard": AddScorecardArgs,
    "add_note": AddNoteArgs,
}


def canonical_arguments(args: WriteArgs) -> dict[str, Any]:
    return args.model_dump(mode="json")


def arguments_sha256(args: WriteArgs) -> str:
    encoded = json.dumps(canonical_arguments(args), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode()).hexdigest()


def write_payload(tool: str, args: WriteArgs) -> dict[str, Any]:
    """What an `ats_write` approval stores: the one call it authorizes."""
    if not isinstance(args, WRITE_TOOLS[tool]):
        raise TypeError(f"{tool} takes {WRITE_TOOLS[tool].__name__}")
    return {"tool": tool, "arguments": canonical_arguments(args)}


# --- outputs ------------------------------------------------------------------------------------


class JobSummary(BaseModel):
    job_id: uuid.UUID
    title: str
    created_at: datetime
    applications_by_stage: dict[str, int]


class JobList(BaseModel):
    jobs: list[JobSummary]
    total: int
    next_offset: int | None = Field(description="Pass as offset for the next page; null at the end")


class RequirementOut(BaseModel):
    id: str
    text: str
    kind: str
    verdict: str
    evidence: list[str]
    reason: str


class ScorecardOut(BaseModel):
    scorecard_id: uuid.UUID
    items: list[ScorecardItem]
    overall: float
    recommendation: ScorecardRecommendation
    created_by: str
    created_at: datetime


class NoteOut(BaseModel):
    note_id: uuid.UUID
    body: str
    created_by: str
    created_at: datetime


class ApprovalOut(BaseModel):
    approval_id: uuid.UUID
    action: str
    status: str
    tool: str | None = Field(description="For ats_write approvals: the write tool authorized")
    requested_at: datetime
    decided_at: datetime | None
    executed: bool


class ApplicationDetail(BaseModel):
    """No candidate email, phone or resume text: MCP clients may be third-party models."""

    application_id: uuid.UUID
    job_id: uuid.UUID
    job_title: str
    candidate_name: str | None
    stage: ApplicationStage
    score: float | None
    score_summary: str | None
    requirements: list[RequirementOut]
    scorecard: ScorecardOut | None
    notes: list[NoteOut]
    approvals: list[ApprovalOut]


class StageUpdated(BaseModel):
    application_id: uuid.UUID
    from_stage: ApplicationStage
    to_stage: ApplicationStage
    approval_id: uuid.UUID


class ScorecardAdded(BaseModel):
    scorecard_id: uuid.UUID
    application_id: uuid.UUID
    stage: ApplicationStage
    approval_id: uuid.UUID


class NoteAdded(BaseModel):
    note_id: uuid.UUID
    application_id: uuid.UUID
    approval_id: uuid.UUID
