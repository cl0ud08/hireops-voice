"""POST /jobs: create a job (title, JD text, must-haves, nice-to-haves, screening questions)."""

import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from hireops.api.deps import ANONYMOUS_ACTOR, AgencyDep, SessionDep
from hireops.db import audit
from hireops.db.models import Job

router = APIRouter(tags=["jobs"])

Item = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
ItemList = Annotated[list[Item], Field(max_length=50)]


class JobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    jd_text: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20_000)
    ]
    must_haves: ItemList = []
    nice_to_haves: ItemList = []
    screening_questions: ItemList = []


class JobOut(BaseModel):
    id: uuid.UUID
    title: str
    jd_text: str
    must_haves: list[str]
    nice_to_haves: list[str]
    screening_questions: list[str]
    created_at: datetime


@router.post("/jobs", status_code=201, response_model=JobOut)
async def create_job(body: JobCreate, session: SessionDep, agency_id: AgencyDep) -> Job:
    job = Job(agency_id=agency_id, created_by=ANONYMOUS_ACTOR, **body.model_dump())
    session.add(job)
    await session.flush()
    audit.record(
        session,
        agency_id=agency_id,
        actor=ANONYMOUS_ACTOR,
        action="job.created",
        payload={"job_id": str(job.id)},
    )
    await session.commit()
    await session.refresh(job)
    return job
