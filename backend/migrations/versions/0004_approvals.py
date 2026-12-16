"""Phase 3 approvals: the approvals table, the approval stages, and LangGraph's checkpoint tables.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-16

The checkpoint tables belong to langgraph-checkpoint-postgres. Instead of a separate
`checkpointer.setup()` call at startup, this migration applies the library's own migration
list exactly as `setup()` does (statement by statement, recording each version in
`checkpoint_migrations`), so all schema changes go through Alembic and are tested up and down.
Some of those statements are `CREATE INDEX CONCURRENTLY`, which Postgres refuses inside a
transaction: they run in an autocommit block. The application checks at startup that no newer
library migration is pending (hireops.agent.checkpoint); a library upgrade that adds one needs
a new Alembic migration calling `apply_checkpoint_migrations()` again.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from langgraph.checkpoint.postgres.base import BasePostgresSaver
from sqlalchemy.dialects.postgresql import UUID

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: str | Sequence[str] | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STAGES = ("received", "parsed", "parse_failed", "scored", "score_failed")
NEW_STAGES = (*OLD_STAGES, "awaiting_call_approval", "call_approved", "call_rejected")
STAGE_CONSTRAINT = "ck_applications_stage_valid"
CHECKPOINT_TABLES = (
    "checkpoint_writes",
    "checkpoint_blobs",
    "checkpoints",
    "checkpoint_migrations",
)


def _stage_check(stages: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(STAGE_CONSTRAINT), "applications", type_="check")
    listed = ", ".join(f"'{stage}'" for stage in stages)
    op.create_check_constraint(op.f(STAGE_CONSTRAINT), "applications", f"stage IN ({listed})")


def apply_checkpoint_migrations() -> None:
    """What AsyncPostgresSaver.setup() does, on Alembic's connection (idempotent)."""
    migrations = BasePostgresSaver.MIGRATIONS
    with op.get_context().autocommit_block():
        bind = op.get_bind()
        bind.exec_driver_sql(migrations[0])  # CREATE TABLE IF NOT EXISTS checkpoint_migrations
        current = bind.exec_driver_sql("SELECT max(v) FROM checkpoint_migrations").scalar()
        start = -1 if current is None else current
        for version in range(start + 1, len(migrations)):
            bind.exec_driver_sql(migrations[version])
            bind.execute(
                sa.text("INSERT INTO checkpoint_migrations (v) VALUES (:v)"), {"v": version}
            )


def upgrade() -> None:
    op.create_table(
        "approvals",
        sa.Column("id", UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()")),
        sa.Column("agency_id", UUID(as_uuid=True), nullable=False),
        sa.Column("application_id", UUID(as_uuid=True), nullable=False),
        sa.Column("action", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), server_default="pending", nullable=False),
        sa.Column(
            "requested_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("decided_by", sa.Text(), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("slack_channel", sa.Text(), nullable=True),
        sa.Column("slack_ts", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_approvals")),
        sa.ForeignKeyConstraint(
            ["agency_id"], ["agencies.id"], name=op.f("fk_approvals_agency_id_agencies")
        ),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["applications.id"],
            name=op.f("fk_approvals_application_id_applications"),
        ),
        sa.CheckConstraint("action IN ('call')", name=op.f("ck_approvals_action_valid")),
        sa.CheckConstraint(
            "status IN ('pending', 'approved', 'rejected')", name=op.f("ck_approvals_status_valid")
        ),
        sa.CheckConstraint(
            "(status = 'pending' AND decided_by IS NULL AND decided_at IS NULL)"
            " OR (status <> 'pending' AND decided_by IS NOT NULL AND decided_at IS NOT NULL)",
            name=op.f("ck_approvals_decision_complete"),
        ),
    )
    op.create_index(op.f("ix_approvals_agency_id"), "approvals", ["agency_id"])
    op.create_index(op.f("ix_approvals_application_id"), "approvals", ["application_id"])
    op.create_index(
        "uq_approvals_one_pending",
        "approvals",
        ["application_id", "action"],
        unique=True,
        postgresql_where=sa.text("status = 'pending'"),
    )
    _stage_check(NEW_STAGES)
    apply_checkpoint_migrations()  # commits the statements above first (autocommit block)


def downgrade() -> None:
    for table in CHECKPOINT_TABLES:
        op.drop_table(table)
    # Applications in an approval stage go back to `scored` (score and rationale are kept).
    op.execute(
        "UPDATE applications SET stage = 'scored'"
        " WHERE stage IN ('awaiting_call_approval', 'call_approved', 'call_rejected')"
    )
    _stage_check(OLD_STAGES)
    op.drop_index("uq_approvals_one_pending", table_name="approvals")
    op.drop_index(op.f("ix_approvals_application_id"), table_name="approvals")
    op.drop_index(op.f("ix_approvals_agency_id"), table_name="approvals")
    op.drop_table("approvals")
