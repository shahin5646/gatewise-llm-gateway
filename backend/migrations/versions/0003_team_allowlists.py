"""Add allowed_providers and allowed_models columns to teams.

Revision ID: 0003_team_allowlists
Revises: 0002_budgets
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_team_allowlists"
down_revision: str | Sequence[str] | None = "0002_budgets"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add required team allowlist columns (RTE-01)."""
    op.add_column(
        "teams",
        sa.Column("allowed_providers", sa.JSON(), nullable=False),
    )
    op.add_column(
        "teams",
        sa.Column("allowed_models", sa.JSON(), nullable=False),
    )


def downgrade() -> None:
    """Drop team allowlist columns."""
    op.drop_column("teams", "allowed_models")
    op.drop_column("teams", "allowed_providers")
