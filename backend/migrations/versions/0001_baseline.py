"""Baseline: enable the pgvector extension. No domain tables (SPEC §3).

Revision ID: 0001
Revises:
Create Date: 2026-12-15

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0001"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Enable pgvector (used for candidate embeddings from Phase 1)."""
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")


def downgrade() -> None:
    """Drop pgvector. Later migrations that use `vector` columns are downgraded first."""
    op.execute("DROP EXTENSION IF EXISTS vector")
