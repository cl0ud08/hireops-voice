"""ORM models (SPEC §3): agencies, users, jobs, candidates, applications, audit_log, approvals.

Every domain table carries `agency_id` (tenant-ready). The MVP runs a single agency,
seeded by migration 0002 with DEFAULT_AGENCY_ID; every user (Phase 4) belongs to it.
"""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from pgvector.sqlalchemy import VECTOR
from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Identity,
    Index,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from hireops.db.base import Base

# Seeded by migration 0002; keep the two in sync (a test checks this).
DEFAULT_AGENCY_ID = uuid.UUID("00000000-0000-4000-8000-000000000001")

EMBEDDING_DIMENSIONS = 1536  # OpenAI text-embedding-3-small


class ApplicationStage(StrEnum):
    RECEIVED = "received"
    PARSED = "parsed"
    PARSE_FAILED = "parse_failed"
    SCORED = "scored"
    SCORE_FAILED = "score_failed"
    AWAITING_CALL_APPROVAL = "awaiting_call_approval"
    CALL_APPROVED = "call_approved"
    CALL_REJECTED = "call_rejected"


class UserRole(StrEnum):
    ADMIN = "admin"  # everything a recruiter can do, plus user management
    RECRUITER = "recruiter"


class ApprovalAction(StrEnum):
    CALL = "call"  # the outbound screening call (SPEC §2 step 5)


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)


def _agency_fk() -> Mapped[uuid.UUID]:
    return mapped_column(UUID(as_uuid=True), ForeignKey("agencies.id"), nullable=False, index=True)


class Agency(Base):
    __tablename__ = "agencies"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = _created_at()


class User(Base):
    """A recruiter or admin account (Phase 4). The email is stored lowercased.

    `slack_user_id` links the account's Slack member id: only an active, linked user's click
    on an approval button counts.
    """

    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("email"),
        UniqueConstraint("slack_user_id"),
        CheckConstraint("role IN ('admin', 'recruiter')", name="role_valid"),
        CheckConstraint("email = lower(email)", name="email_lowercase"),
        CheckConstraint("slack_user_id ~ '^[UW][A-Z0-9]{2,}$'", name="slack_user_id_format"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    agency_id: Mapped[uuid.UUID] = _agency_fk()
    email: Mapped[str] = mapped_column(Text, nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("true"))
    slack_user_id: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[uuid.UUID] = _uuid_pk()
    agency_id: Mapped[uuid.UUID] = _agency_fk()
    title: Mapped[str] = mapped_column(Text, nullable=False)
    jd_text: Mapped[str] = mapped_column(Text, nullable=False)
    must_haves: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    nice_to_haves: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    screening_questions: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb")
    )
    # Requirement list extracted once per job by the scoring agent (None until first scored).
    requirements: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)
    requirements_model: Mapped[str | None] = mapped_column(Text)
    # The creating user as an actor string, `user:<uuid>` (same form as audit_log.actor). Kept as
    # text, not a foreign key: jobs created before Phase 4 hold `api:anonymous`.
    created_by: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()


class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[uuid.UUID] = _uuid_pk()
    agency_id: Mapped[uuid.UUID] = _agency_fk()
    # Filled in by the resume.parse worker.
    name: Mapped[str | None] = mapped_column(Text)
    email: Mapped[str | None] = mapped_column(Text)
    phone: Mapped[str | None] = mapped_column(Text)
    # Storage key of the uploaded resume (local path key in dev, S3 key later).
    resume_url: Mapped[str] = mapped_column(Text, nullable=False)
    # Extracted text; Phase 2 validates evidence quotes against it.
    resume_text: Mapped[str | None] = mapped_column(Text)
    profile: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    embedding: Mapped[list[float] | None] = mapped_column(VECTOR(EMBEDDING_DIMENSIONS))
    embedding_model: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = _created_at()


class Application(Base):
    __tablename__ = "applications"
    __table_args__ = (
        UniqueConstraint("job_id", "candidate_id"),
        CheckConstraint(
            "stage IN ({})".format(", ".join(f"'{s.value}'" for s in ApplicationStage)),
            name="stage_valid",
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    agency_id: Mapped[uuid.UUID] = _agency_fk()
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("jobs.id"), nullable=False
    )
    candidate_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("candidates.id"), nullable=False, index=True
    )
    stage: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=ApplicationStage.RECEIVED.value
    )
    score: Mapped[float | None] = mapped_column(Float)
    rationale: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = _created_at()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index(None, "agency_id", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    agency_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("agencies.id"), nullable=False
    )
    actor: Mapped[str] = mapped_column(Text, nullable=False)
    action: Mapped[str] = mapped_column(Text, nullable=False)
    payload: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = _created_at()


def _in(column: str, values: type[StrEnum]) -> str:
    return "{} IN ({})".format(column, ", ".join(f"'{v.value}'" for v in values))


class Approval(Base):
    """A recruiter decision on one external side effect (SPEC §2: no auto-approve).

    At most one pending approval per application and action. Decided rows record who
    (`slack:<user id>` until Phase 4) and when; the check constraint keeps the two together.
    """

    __tablename__ = "approvals"
    __table_args__ = (
        CheckConstraint(_in("action", ApprovalAction), name="action_valid"),
        CheckConstraint(_in("status", ApprovalStatus), name="status_valid"),
        CheckConstraint(
            "(status = 'pending' AND decided_by IS NULL AND decided_at IS NULL)"
            " OR (status <> 'pending' AND decided_by IS NOT NULL AND decided_at IS NOT NULL)",
            name="decision_complete",
        ),
        Index(
            "uq_approvals_one_pending",
            "application_id",
            "action",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    agency_id: Mapped[uuid.UUID] = _agency_fk()
    application_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("applications.id"), nullable=False, index=True
    )
    action: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(
        Text, nullable=False, server_default=ApprovalStatus.PENDING.value
    )
    requested_at: Mapped[datetime] = _created_at()
    decided_by: Mapped[str | None] = mapped_column(Text)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    slack_channel: Mapped[str | None] = mapped_column(Text)
    slack_ts: Mapped[str | None] = mapped_column(Text)
