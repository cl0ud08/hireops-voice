"""POST /jobs/{job_id}/applications: upload a resume PDF and queue it for parsing.

Order: validate -> store file -> one transaction (candidate, application, audit) -> publish.
Publishing happens after commit (no outbox, a recorded MVP trade-off): if it fails, the
application stays in stage `received` and the client gets 503 with its id.
"""

import asyncio
import logging
import uuid

from fastapi import APIRouter, HTTPException, Request, UploadFile
from pydantic import BaseModel
from sqlalchemy import select

from hireops.api.deps import BrokerDep, RecruiterDep, SessionDep, SettingsDep
from hireops.core import storage
from hireops.db import audit
from hireops.db.models import Application, ApplicationStage, Candidate, Job
from hireops.workers.broker import ResumeParseMessage

logger = logging.getLogger(__name__)

router = APIRouter(tags=["applications"])

PDF_MAGIC = b"%PDF-"
ACCEPTED_CONTENT_TYPES = {"application/pdf", "application/octet-stream"}
MULTIPART_OVERHEAD_BYTES = 64 * 1024


class ApplicationAccepted(BaseModel):
    application_id: uuid.UUID
    candidate_id: uuid.UUID
    stage: ApplicationStage


def _reject_oversized_request(request: Request, limit: int) -> None:
    """Cheap early check on Content-Length; the exact limit is enforced when reading the file."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > limit + MULTIPART_OVERHEAD_BYTES:
        raise HTTPException(413, f"File larger than {limit // (1024 * 1024)} MB")


async def _read_pdf(file: UploadFile, limit: int) -> bytes:
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"File larger than {limit // (1024 * 1024)} MB")
    if not data:
        raise HTTPException(400, "Empty file")
    content_type = (file.content_type or "application/octet-stream").split(";")[0].strip()
    if not data.startswith(PDF_MAGIC) or content_type not in ACCEPTED_CONTENT_TYPES:
        raise HTTPException(415, "Only PDF resumes are accepted")
    return data


@router.post(
    "/jobs/{job_id}/applications",
    status_code=202,
    response_model=ApplicationAccepted,
    responses={
        400: {"description": "Empty file"},
        404: {"description": "Job not found"},
        413: {"description": "File too large"},
        415: {"description": "Not a PDF"},
        503: {"description": "Stored, but could not be queued for parsing"},
    },
)
async def upload_application(
    job_id: uuid.UUID,
    file: UploadFile,
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    broker: BrokerDep,
    user: RecruiterDep,
) -> ApplicationAccepted:
    agency_id = user.agency_id
    limit = settings.max_upload_mb * 1024 * 1024
    _reject_oversized_request(request, limit)

    job = await session.scalar(select(Job).where(Job.id == job_id, Job.agency_id == agency_id))
    if job is None:
        raise HTTPException(404, "Job not found")

    data = await _read_pdf(file, limit)
    key = await asyncio.to_thread(storage.save_resume, settings.storage_dir, agency_id, data)

    try:
        candidate = Candidate(agency_id=agency_id, resume_url=key)
        session.add(candidate)
        await session.flush()
        application = Application(agency_id=agency_id, job_id=job.id, candidate_id=candidate.id)
        session.add(application)
        await session.flush()
        audit.record(
            session,
            agency_id=agency_id,
            actor=user.actor,
            action="application.received",
            payload={
                "application_id": str(application.id),
                "candidate_id": str(candidate.id),
                "job_id": str(job.id),
                "storage_key": key,
                "size_bytes": len(data),
            },
        )
        await session.commit()
    except BaseException:
        await asyncio.to_thread(storage.delete, settings.storage_dir, key)
        raise

    accepted = ApplicationAccepted(
        application_id=application.id, candidate_id=candidate.id, stage=ApplicationStage.RECEIVED
    )
    try:
        await broker.publish_resume_parse(
            ResumeParseMessage(
                application_id=application.id,
                candidate_id=candidate.id,
                agency_id=agency_id,
                storage_key=key,
            )
        )
    except Exception as exc:
        logger.warning(
            "could not queue application %s for parsing (%s)", application.id, type(exc).__name__
        )
        raise HTTPException(
            503,
            {
                "message": "Resume stored but not queued for parsing; it stays in stage 'received'",
                "application_id": str(application.id),
            },
        ) from None
    return accepted
