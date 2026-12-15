"""Intake tables (SPEC §3, Phase 1): agencies, jobs, candidates, applications, audit_log.

Seeds the single MVP agency. Self-contained on purpose: it does not import application models,
so later model changes cannot alter what this migration does.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-15

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from pgvector.sqlalchemy import VECTOR
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Must equal hireops.db.models.DEFAULT_AGENCY_ID (checked by tests).
DEFAULT_AGENCY_ID = "00000000-0000-4000-8000-000000000001"
DEFAULT_AGENCY_NAME = "Default Agency"

STAGES = ("received", "parsed", "parse_failed")


def _id() -> sa.Column:
    return sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False)


def _created_at() -> sa.Column:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
    )


def _agency_id() -> list:
    return [sa.Column("agency_id", sa.UUID(), nullable=False)]


def _jsonb(name: str, default: str) -> sa.Column:
    return sa.Column(
        name,
        postgresql.JSONB(astext_type=sa.Text()),
        server_default=sa.text(f"'{default}'::jsonb"),
        nullable=False,
    )


def upgrade() -> None:
    op.create_table(
        "agencies",
        _id(),
        sa.Column("name", sa.Text(), nullable=False),
        _created_at(),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agencies")),
    )

    op.create_table(
        "audit_log",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        *_agency_id(),
        sa.Column("actor", sa.Text(), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        _jsonb("payload", "{}"),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["agency_id"], ["agencies.id"], name=op.f("fk_audit_log_agency_id_agencies")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_audit_log")),
    )
    op.create_index(
        op.f("ix_audit_log_agency_id_created_at"), "audit_log", ["agency_id", "created_at"]
    )

    op.create_table(
        "candidates",
        _id(),
        *_agency_id(),
        sa.Column("name", sa.Text(), nullable=True),
        sa.Column("email", sa.Text(), nullable=True),
        sa.Column("phone", sa.Text(), nullable=True),
        sa.Column("resume_url", sa.Text(), nullable=False),
        sa.Column("resume_text", sa.Text(), nullable=True),
        sa.Column("profile", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("embedding", VECTOR(dim=1536), nullable=True),
        sa.Column("embedding_model", sa.Text(), nullable=True),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["agency_id"], ["agencies.id"], name=op.f("fk_candidates_agency_id_agencies")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_candidates")),
    )
    op.create_index(op.f("ix_candidates_agency_id"), "candidates", ["agency_id"])

    op.create_table(
        "jobs",
        _id(),
        *_agency_id(),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("jd_text", sa.Text(), nullable=False),
        _jsonb("must_haves", "[]"),
        _jsonb("nice_to_haves", "[]"),
        _jsonb("screening_questions", "[]"),
        sa.Column("created_by", sa.Text(), nullable=True),
        _created_at(),
        sa.ForeignKeyConstraint(
            ["agency_id"], ["agencies.id"], name=op.f("fk_jobs_agency_id_agencies")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_jobs")),
    )
    op.create_index(op.f("ix_jobs_agency_id"), "jobs", ["agency_id"])

    stages = ", ".join(f"'{stage}'" for stage in STAGES)
    op.create_table(
        "applications",
        _id(),
        *_agency_id(),
        sa.Column("job_id", sa.UUID(), nullable=False),
        sa.Column("candidate_id", sa.UUID(), nullable=False),
        sa.Column("stage", sa.Text(), server_default="received", nullable=False),
        sa.Column("score", sa.Float(), nullable=True),
        sa.Column("rationale", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        _created_at(),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(f"stage IN ({stages})", name=op.f("ck_applications_stage_valid")),
        sa.ForeignKeyConstraint(
            ["agency_id"], ["agencies.id"], name=op.f("fk_applications_agency_id_agencies")
        ),
        sa.ForeignKeyConstraint(
            ["candidate_id"],
            ["candidates.id"],
            name=op.f("fk_applications_candidate_id_candidates"),
        ),
        sa.ForeignKeyConstraint(["job_id"], ["jobs.id"], name=op.f("fk_applications_job_id_jobs")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_applications")),
        sa.UniqueConstraint(
            "job_id", "candidate_id", name=op.f("uq_applications_job_id_candidate_id")
        ),
    )
    op.create_index(op.f("ix_applications_agency_id"), "applications", ["agency_id"])
    op.create_index(op.f("ix_applications_candidate_id"), "applications", ["candidate_id"])

    # Single agency for the MVP (multi-agency onboarding is out of scope).
    op.execute(
        sa.text("INSERT INTO agencies (id, name) VALUES (CAST(:id AS uuid), :name)").bindparams(
            id=DEFAULT_AGENCY_ID, name=DEFAULT_AGENCY_NAME
        )
    )


def downgrade() -> None:
    # Reverse dependency order; dropping a table drops its indexes and constraints.
    # The vector extension belongs to 0001 and is left in place.
    op.drop_table("applications")
    op.drop_table("jobs")
    op.drop_table("candidates")
    op.drop_table("audit_log")
    op.drop_table("agencies")
