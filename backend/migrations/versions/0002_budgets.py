"""Add team budget limits, budget_periods, and budget_reservations.

Revision ID: 0002_budgets
Revises: 0001_teams_apps_keys
Create Date: 2026-12-23
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_budgets"
down_revision: str | Sequence[str] | None = "0001_teams_apps_keys"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add budget columns and tables (ACC-07, FAIL-04, LOG-06)."""
    op.add_column(
        "teams",
        sa.Column("budget_limit_bdt", sa.Numeric(16, 6), nullable=False),
    )
    op.create_table(
        "budget_periods",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("period_key", sa.String(length=7), nullable=False),
        sa.Column(
            "spent_bdt",
            sa.Numeric(16, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.Column(
            "reserved_bdt",
            sa.Numeric(16, 6),
            server_default=sa.text("0"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "team_id", "period_key", name="uq_budget_periods_team_period"
        ),
    )
    op.create_table(
        "budget_reservations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("team_id", sa.Uuid(), nullable=False),
        sa.Column("period_id", sa.Uuid(), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=False),
        sa.Column("reserved_bdt", sa.Numeric(16, 6), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["period_id"], ["budget_periods.id"], ondelete="CASCADE"
        ),
        sa.ForeignKeyConstraint(["team_id"], ["teams.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    """Remove budget_reservations, budget_periods, and team budget_limit_bdt."""
    op.drop_table("budget_reservations")
    op.drop_table("budget_periods")
    op.drop_column("teams", "budget_limit_bdt")
