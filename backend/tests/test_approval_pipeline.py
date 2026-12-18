"""The checkpointed screening_pipeline graph: interrupt, resume, idempotency, restart.

Real Postgres (app tables and LangGraph's checkpoint tables). Decisions are written straight
to the approvals table here, as the Slack callback would; the callback has its own tests.
"""

import asyncio
import uuid

import pytest
from approval_helpers import decide, pipeline_env, seed_job, seed_scored_application
from conftest import Db
from langgraph.runtime import Runtime

from hireops.agent.checkpoint import CheckpointSchemaError, check_schema, checkpoint_conninfo
from hireops.agent.pipeline import PipelineContext, PipelineError, create_approval
from hireops.core.config import Settings


def _start(settings: Settings, application_id: str) -> str:
    async def run() -> str:
        async with pipeline_env(settings.database_url) as env:
            return await env.pipeline.start(application_id)

    return asyncio.run(run())


def _resume(settings: Settings, application_id: str, approval_id: str) -> bool:
    async def run() -> bool:
        async with pipeline_env(settings.database_url) as env:
            return await env.pipeline.resume(application_id, approval_id)

    return asyncio.run(run())


def _waiting(settings: Settings, application_id: str) -> str | None:
    async def run() -> str | None:
        async with pipeline_env(settings.database_url) as env:
            return await env.pipeline.waiting_for(application_id)

    return asyncio.run(run())


def _stage(db: Db, application_id: str) -> str:
    return db.fetchval("SELECT stage FROM applications WHERE id = $1", application_id)


def _audit_actions(db: Db) -> list[str]:
    return [r["action"] for r in db.fetch("SELECT action FROM audit_log ORDER BY id")]


def test_run_stops_at_the_approval_and_is_saved(db: Db, test_settings: Settings) -> None:
    application = seed_scored_application(db, seed_job(db))

    approval = _start(test_settings, application)

    row = db.fetchrow("SELECT * FROM approvals")
    assert str(row["id"]) == approval and row["status"] == "pending" and row["action"] == "call"
    assert _stage(db, application) == "awaiting_call_approval"
    assert db.fetchval("SELECT count(*) FROM checkpoints WHERE thread_id = $1", application) > 0
    assert _waiting(test_settings, application) == approval  # read back by a new process
    assert _audit_actions(db) == ["approval.requested"]


@pytest.mark.parametrize(
    ("decision", "stage"), [("approved", "call_approved"), ("rejected", "call_rejected")]
)
def test_decision_resumes_to_the_matching_stage(
    db: Db, test_settings: Settings, decision: str, stage: str
) -> None:
    application = seed_scored_application(db, seed_job(db))
    approval = _start(test_settings, application)
    decide(db, approval, decision)

    assert _resume(test_settings, application, approval) is True

    assert _stage(db, application) == stage
    assert _waiting(test_settings, application) is None
    assert _audit_actions(db) == ["approval.requested", "approval.applied"]
    # Resuming again (a redelivered message) does nothing.
    assert _resume(test_settings, application, approval) is False
    assert _audit_actions(db) == ["approval.requested", "approval.applied"]


def test_start_is_idempotent(db: Db, test_settings: Settings) -> None:
    application = seed_scored_application(db, seed_job(db))

    first = _start(test_settings, application)
    second = _start(test_settings, application)

    assert first == second
    assert db.fetchval("SELECT count(*) FROM approvals") == 1


def test_create_approval_reruns_reuse_the_pending_approval(db: Db, test_settings: Settings) -> None:
    """LangGraph re-runs a node after a crash: the node must not create a second approval."""
    application = seed_scored_application(db, seed_job(db))

    async def run_node_twice() -> tuple[dict, dict]:
        async with pipeline_env(test_settings.database_url) as env:
            runtime = Runtime(context=PipelineContext(sessionmaker=env.sessionmaker))
            state = {"application_id": application}
            return await create_approval(state, runtime), await create_approval(state, runtime)

    first, second = asyncio.run(run_node_twice())

    assert first == second
    assert db.fetchval("SELECT count(*) FROM approvals") == 1
    assert _audit_actions(db) == ["approval.requested"]


def test_resume_for_another_approval_changes_nothing(db: Db, test_settings: Settings) -> None:
    application = seed_scored_application(db, seed_job(db))
    approval = _start(test_settings, application)
    decide(db, approval, "approved")

    assert _resume(test_settings, application, str(uuid.uuid4())) is False

    assert _stage(db, application) == "awaiting_call_approval"
    assert _waiting(test_settings, application) == approval


def test_undecided_approval_cannot_be_resumed(db: Db, test_settings: Settings) -> None:
    application = seed_scored_application(db, seed_job(db))
    approval = _start(test_settings, application)

    with pytest.raises(PipelineError, match="not decided"):
        _resume(test_settings, application, approval)

    # Still waiting, and a real decision then resumes it normally.
    assert _waiting(test_settings, application) == approval
    decide(db, approval, "approved")
    assert _resume(test_settings, application, approval) is True
    assert _stage(db, application) == "call_approved"


def test_only_scored_applications_can_start(db: Db, test_settings: Settings) -> None:
    application = seed_scored_application(db, seed_job(db), stage="parsed")

    with pytest.raises(PipelineError, match="not scored"):
        _start(test_settings, application)

    assert db.fetchval("SELECT count(*) FROM approvals") == 0


def test_a_new_checkpointer_resumes_a_thread_started_by_another(
    db: Db, test_settings: Settings
) -> None:
    """In-process restart: the run started, its process 'died', a new one resumes it."""
    application = seed_scored_application(db, seed_job(db))

    async def scenario() -> None:
        async with pipeline_env(test_settings.database_url) as first:
            approval = await first.pipeline.start(application)
        # `first` is closed: engine, pool and graph are gone. (Db helpers run their own
        # event loop, hence the thread.)
        await asyncio.to_thread(decide, db, approval, "approved")
        async with pipeline_env(test_settings.database_url) as second:
            assert await second.pipeline.waiting_for(application) == approval
            assert await second.pipeline.resume(application, approval)

    asyncio.run(scenario())

    assert _stage(db, application) == "call_approved"


def test_checkpointer_refuses_an_outdated_schema(db: Db, test_settings: Settings) -> None:
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    latest = db.fetchval("SELECT max(v) FROM checkpoint_migrations")
    db.execute("DELETE FROM checkpoint_migrations WHERE v = $1", latest)
    try:

        async def check() -> None:
            async with AsyncConnectionPool(
                checkpoint_conninfo(test_settings.database_url),
                kwargs={"autocommit": True, "row_factory": dict_row},
            ) as pool:
                await check_schema(pool)

        with pytest.raises(CheckpointSchemaError, match="alembic upgrade head"):
            asyncio.run(check())
    finally:
        db.execute("INSERT INTO checkpoint_migrations (v) VALUES ($1)", latest)


def test_conninfo_drops_the_asyncpg_driver() -> None:
    assert checkpoint_conninfo("postgresql+asyncpg://u:p@h:5432/d") == "postgresql://u:p@h:5432/d"
