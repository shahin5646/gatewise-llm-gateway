"""Add enforce_approved_numbers and approved_numbers to apps table.

Revision ID: 0009_app_approved_numbers
Revises: 0008_app_allowed_domains
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_app_approved_numbers"
down_revision: str | Sequence[str] | None = "0008_app_allowed_domains"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add per-app approved_numbers columns (REP-03)."""
    op.add_column(
        "apps",
        sa.Column(
            "enforce_approved_numbers",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )
    op.add_column(
        "apps",
        sa.Column(
            "approved_numbers",
            sa.JSON(),
            nullable=False,
            server_default="[]",
        ),
    )


def downgrade() -> None:
    """Drop per-app approved_numbers columns."""
    op.drop_column("apps", "approved_numbers")
    op.drop_column("apps", "enforce_approved_numbers")
