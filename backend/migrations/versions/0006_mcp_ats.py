"""Phase 5 MCP ATS: scorecards, notes, `ats_write` approvals and the screened stages.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-27

An `ats_write` approval authorizes exactly one MCP write tool call: `payload` holds the tool
and its arguments; `executed_at` and `result` are set together when the approved call runs, so
an approval can't be used twice and a repeated identical call returns the stored result.
Scorecards (one per application) and notes each reference the approval their write used.

Downgrade deletes scorecards, notes and `ats_write` approvals, and moves applications in
`screened` or `not_selected` back to `call_approved` (the stage both are reached from).
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB, UUID

# revision identifiers, used by Alembic.
revision: str = "0006"
down_revision: str | Sequence[str] | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STAGES = (
    "received",
    "parsed",
    "parse_failed",
    "scored",
    "score_failed",
    "awaiting_call_approval",
    "call_approved",
    "call_rejected",
)
NEW_STAGES = (*OLD_STAGES, "screened", "not_selected")
STAGE_CONSTRAINT = "ck_applications_stage_valid"
ACTION_CONSTRAINT = "ck_approvals_action_valid"


def _check(table: str, name: str, column: str, values: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(name), table, type_="check")
    listed = ", ".join(f"'{value}'" for value in values)
    op.create_check_constraint(op.f(name), table, f"{column} IN ({listed})")


def _references(table: str) -> list[sa.Constraint]:
    return [
        sa.PrimaryKeyConstraint("id", name=op.f(f"pk_{table}")),
        sa.ForeignKeyConstraint(
            ["agency_id"], ["agencies.id"], name=op.f(f"fk_{table}_agency_id_agencies")
        ),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["applications.id"],
            name=op.f(f"fk_{table}_application_id_applications"),
        ),
        sa.ForeignKeyConstraint(
            ["approval_id"], ["approvals.id"], name=op.f(f"fk_{table}_approval_id_approvals")
        ),
        sa.UniqueConstraint("approval_id", name=op.f(f"uq_{table}_approval_id")),
    ]


def _common_columns() -> list[sa.Column]:
    return [
        sa.Column("id", UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()")),
        sa.Column("agency_id", UUID(as_uuid=True), nullable=False),
        sa.Column("application_id", UUID(as_uuid=True), nullable=False),
    ]


def _trailing_columns() -> list[sa.Column]:
    return [
        sa.Column("created_by", sa.Text(), nullable=False),
        sa.Column("approval_id", UUID(as_uuid=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    ]


def upgrade() -> None:
    _check("applications", STAGE_CONSTRAINT, "stage", NEW_STAGES)
    _check("approvals", ACTION_CONSTRAINT, "action", ("call", "ats_write"))
    op.add_column("approvals", sa.Column("payload", JSONB(), nullable=True))
    op.add_column("approvals", sa.Column("executed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("approvals", sa.Column("result", JSONB(), nullable=True))
    op.create_check_constraint(
        op.f("ck_approvals_payload_for_ats_write"),
        "approvals",
        "(action = 'ats_write') = (payload IS NOT NULL)",
    )
    op.create_check_constraint(
        op.f("ck_approvals_execution_complete"),
        "approvals",
        "(executed_at IS NULL AND result IS NULL)"
        " OR (executed_at IS NOT NULL AND result IS NOT NULL AND status = 'approved')",
    )

    op.create_table(
        "scorecards",
        *_common_columns(),
        sa.Column("items", JSONB(), nullable=False),
        sa.Column("overall", sa.Float(), nullable=False),
        sa.Column("recommendation", sa.Text(), nullable=False),
        *_trailing_columns(),
        *_references("scorecards"),
        sa.UniqueConstraint("application_id", name=op.f("uq_scorecards_application_id")),
        sa.CheckConstraint(
            "overall >= 1 AND overall <= 5", name=op.f("ck_scorecards_overall_range")
        ),
        sa.CheckConstraint(
            "recommendation IN ('advance', 'hold', 'reject')",
            name=op.f("ck_scorecards_recommendation_valid"),
        ),
        sa.CheckConstraint("jsonb_typeof(items) = 'array'", name=op.f("ck_scorecards_items_array")),
    )
    op.create_index(op.f("ix_scorecards_agency_id"), "scorecards", ["agency_id"])

    op.create_table(
        "notes",
        *_common_columns(),
        sa.Column("body", sa.Text(), nullable=False),
        *_trailing_columns(),
        *_references("notes"),
        sa.CheckConstraint(
            "char_length(body) BETWEEN 1 AND 2000", name=op.f("ck_notes_body_length")
        ),
    )
    op.create_index(op.f("ix_notes_agency_id"), "notes", ["agency_id"])
    op.create_index(op.f("ix_notes_application_id"), "notes", ["application_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_notes_application_id"), table_name="notes")
    op.drop_index(op.f("ix_notes_agency_id"), table_name="notes")
    op.drop_table("notes")
    op.drop_index(op.f("ix_scorecards_agency_id"), table_name="scorecards")
    op.drop_table("scorecards")

    op.execute("DELETE FROM approvals WHERE action = 'ats_write'")
    op.drop_constraint(op.f("ck_approvals_execution_complete"), "approvals", type_="check")
    op.drop_constraint(op.f("ck_approvals_payload_for_ats_write"), "approvals", type_="check")
    op.drop_column("approvals", "result")
    op.drop_column("approvals", "executed_at")
    op.drop_column("approvals", "payload")
    _check("approvals", ACTION_CONSTRAINT, "action", ("call",))

    op.execute(
        "UPDATE applications SET stage = 'call_approved'"
        " WHERE stage IN ('screened', 'not_selected')"
    )
    _check("applications", STAGE_CONSTRAINT, "stage", OLD_STAGES)
