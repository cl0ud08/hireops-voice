"""Phase 2 scoring: per-job requirements and the scored / score_failed stages.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-15

Self-contained (no application imports), like 0002.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

# revision identifiers, used by Alembic.
revision: str = "0003"
down_revision: str | Sequence[str] | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STAGES = ("received", "parsed", "parse_failed")
NEW_STAGES = (*OLD_STAGES, "scored", "score_failed")
CONSTRAINT = "ck_applications_stage_valid"


def _stage_check(stages: tuple[str, ...]) -> None:
    op.drop_constraint(op.f(CONSTRAINT), "applications", type_="check")
    listed = ", ".join(f"'{stage}'" for stage in stages)
    op.create_check_constraint(op.f(CONSTRAINT), "applications", f"stage IN ({listed})")


def upgrade() -> None:
    op.add_column("jobs", sa.Column("requirements", JSONB(), nullable=True))
    op.add_column("jobs", sa.Column("requirements_model", sa.Text(), nullable=True))
    _stage_check(NEW_STAGES)


def downgrade() -> None:
    # Scored applications go back to `parsed` (their score and rationale are kept) so the old
    # constraint holds; re-upgrading and re-scoring restores them.
    op.execute("UPDATE applications SET stage = 'parsed' WHERE stage IN ('scored', 'score_failed')")
    _stage_check(OLD_STAGES)
    op.drop_column("jobs", "requirements_model")
    op.drop_column("jobs", "requirements")
