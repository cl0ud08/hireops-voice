"""Shared arrangements for the Phase 3 approval tests: scored applications and the pipeline."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from conftest import Db
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from hireops.agent.checkpoint import open_checkpointer
from hireops.agent.pipeline import Pipeline
from hireops.db.models import DEFAULT_AGENCY_ID
from hireops.db.session import create_engine, create_sessionmaker

AGENCY = str(DEFAULT_AGENCY_ID)


def seed_job(db: Db, title: str = "Backend Engineer (Python)") -> str:
    return db.fetchval(
        "INSERT INTO jobs (agency_id, title, jd_text, must_haves)"
        " VALUES ($1, $2, 'Build APIs', '[\"Python\"]'::jsonb) RETURNING id::text",
        AGENCY,
        title,
    )


def seed_scored_application(
    db: Db,
    job_id: str,
    *,
    name: str = "Asha Nair",
    score: float = 80.0,
    stage: str = "scored",
    missing: tuple[str, ...] = (),
) -> str:
    candidate_id = db.fetchval(
        "INSERT INTO candidates (agency_id, resume_url, resume_text, name, profile)"
        " VALUES ($1, 'k', 'resume', $2, $3::jsonb) RETURNING id::text",
        AGENCY,
        name,
        json.dumps({"current_title": "Software Engineer"}),
    )
    summary = "4/5 must-haves met; 1/2 nice-haves met." + (
        f" Missing must-haves: {', '.join(missing)}." if missing else ""
    )
    return db.fetchval(
        "INSERT INTO applications (agency_id, job_id, candidate_id, stage, score, rationale)"
        " VALUES ($1, $2, $3, $4, $5, $6::jsonb) RETURNING id::text",
        AGENCY,
        job_id,
        candidate_id,
        stage,
        score,
        json.dumps({"score": score, "summary": summary, "requirements": []}),
    )


def decide(
    db: Db, approval_id: str, status: str, actor: str = "user:00000000-0000-4000-8000-00000000d00d"
) -> None:
    """What the Slack callback records (tests of the graph alone use this directly)."""
    db.execute(
        "UPDATE approvals SET status = $2, decided_by = $3, decided_at = now()"
        " WHERE id = $1 AND status = 'pending'",
        approval_id,
        status,
        actor,
    )


@dataclass
class PipelineEnv:
    pipeline: Pipeline
    sessionmaker: async_sessionmaker[AsyncSession]


@asynccontextmanager
async def pipeline_env(database_url: str) -> AsyncIterator[PipelineEnv]:
    """A fresh engine, checkpointer and graph: opening a second one is a 'restart'."""
    engine = create_engine(database_url)
    try:
        async with open_checkpointer(database_url) as checkpointer:
            sessionmaker = create_sessionmaker(engine)
            yield PipelineEnv(Pipeline(checkpointer, sessionmaker), sessionmaker)
    finally:
        await engine.dispose()
