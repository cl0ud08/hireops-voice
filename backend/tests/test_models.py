"""Database constraints and types, exercised through the ORM on the migrated test database."""

import uuid
from collections.abc import AsyncIterator

import pytest
from conftest import Db
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from hireops.core.config import Settings
from hireops.db.models import (
    DEFAULT_AGENCY_ID,
    EMBEDDING_DIMENSIONS,
    Application,
    ApplicationStage,
    Candidate,
    Job,
)
from hireops.db.session import create_engine, create_sessionmaker

pytestmark = pytest.mark.anyio


@pytest.fixture
async def session(test_settings: Settings, db: Db) -> AsyncIterator[AsyncSession]:
    # `db` empties the domain tables before each test.
    engine = create_engine(test_settings.database_url)
    try:
        async with create_sessionmaker(engine)() as session:
            yield session
    finally:
        await engine.dispose()


def _job() -> Job:
    return Job(agency_id=DEFAULT_AGENCY_ID, title="Backend Engineer", jd_text="Python, Postgres")


def _candidate(**fields) -> Candidate:
    return Candidate(agency_id=DEFAULT_AGENCY_ID, resume_url="resumes/x.pdf", **fields)


async def test_embedding_round_trips_through_asyncpg(session: AsyncSession) -> None:
    vector = [i / EMBEDDING_DIMENSIONS for i in range(EMBEDDING_DIMENSIONS)]
    candidate = _candidate(embedding=vector, embedding_model="text-embedding-3-small")
    session.add(candidate)
    await session.commit()
    session.expunge_all()

    stored = await session.scalar(select(Candidate).where(Candidate.id == candidate.id))

    assert stored is not None
    assert len(stored.embedding) == EMBEDDING_DIMENSIONS
    assert list(stored.embedding) == pytest.approx(vector, abs=1e-6)
    assert stored.embedding_model == "text-embedding-3-small"


async def test_embedding_with_wrong_dimensions_is_rejected(session: AsyncSession) -> None:
    session.add(_candidate(embedding=[0.1, 0.2, 0.3]))

    with pytest.raises(Exception, match="expected 1536 dimensions"):
        await session.commit()


async def test_job_list_columns_default_to_empty(session: AsyncSession) -> None:
    job = _job()
    session.add(job)
    await session.commit()
    await session.refresh(job)

    assert (job.must_haves, job.nice_to_haves, job.screening_questions) == ([], [], [])


async def test_application_defaults_and_constraints(session: AsyncSession) -> None:
    job, candidate = _job(), _candidate()
    session.add_all([job, candidate])
    await session.flush()
    application = Application(agency_id=DEFAULT_AGENCY_ID, job_id=job.id, candidate_id=candidate.id)
    session.add(application)
    await session.commit()
    await session.refresh(application)

    assert application.stage == ApplicationStage.RECEIVED
    assert application.created_at is not None and application.updated_at is not None

    # The same candidate cannot apply to the same job twice.
    session.add(Application(agency_id=DEFAULT_AGENCY_ID, job_id=job.id, candidate_id=candidate.id))
    with pytest.raises(IntegrityError, match="uq_applications_job_id_candidate_id"):
        await session.commit()


async def test_unknown_stage_is_rejected(session: AsyncSession) -> None:
    job, candidate = _job(), _candidate()
    session.add_all([job, candidate])
    await session.flush()
    session.add(
        Application(
            agency_id=DEFAULT_AGENCY_ID, job_id=job.id, candidate_id=candidate.id, stage="hired"
        )
    )

    with pytest.raises(IntegrityError, match="ck_applications_stage_valid"):
        await session.commit()


async def test_rows_require_an_existing_agency(session: AsyncSession) -> None:
    session.add(Job(agency_id=uuid.uuid4(), title="t", jd_text="d"))

    with pytest.raises(IntegrityError, match="fk_jobs_agency_id_agencies"):
        await session.commit()
