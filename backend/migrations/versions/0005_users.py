"""Phase 4 auth: the users table (recruiter and admin accounts, linked Slack member ids).

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-18

Emails are stored lowercased (a check constraint enforces it), so a plain unique constraint
makes them unique regardless of letter case. `slack_user_id` links a Slack member to an
account for approvals (SPEC §3, amended 2026-12-18); Postgres lets several rows hold NULL
under a unique constraint, so unlinked users don't collide.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

# revision identifiers, used by Alembic.
revision: str = "0005"
down_revision: str | Sequence[str] | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("id", UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()")),
        sa.Column("agency_id", UUID(as_uuid=True), nullable=False),
        sa.Column("email", sa.Text(), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("slack_user_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_users")),
        sa.ForeignKeyConstraint(
            ["agency_id"], ["agencies.id"], name=op.f("fk_users_agency_id_agencies")
        ),
        sa.UniqueConstraint("email", name=op.f("uq_users_email")),
        sa.UniqueConstraint("slack_user_id", name=op.f("uq_users_slack_user_id")),
        sa.CheckConstraint("role IN ('admin', 'recruiter')", name=op.f("ck_users_role_valid")),
        sa.CheckConstraint("email = lower(email)", name=op.f("ck_users_email_lowercase")),
        sa.CheckConstraint(
            "slack_user_id ~ '^[UW][A-Z0-9]{2,}$'", name=op.f("ck_users_slack_user_id_format")
        ),
    )
    op.create_index(op.f("ix_users_agency_id"), "users", ["agency_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_users_agency_id"), table_name="users")
    op.drop_table("users")
