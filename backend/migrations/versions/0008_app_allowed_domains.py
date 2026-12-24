"""Add allowed_domains to apps table.

Revision ID: 0008_app_allowed_domains
Revises: 0007_audit_and_alerts
Create Date: 2026-12-25
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008_app_allowed_domains"
down_revision: str | Sequence[str] | None = "0007_audit_and_alerts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add per-app allowed_domains JSON column (default empty list)."""
    op.add_column(
        "apps",
        sa.Column(
            "allowed_domains",
            sa.JSON(),
            nullable=False,
            server_default="[]",
        ),
    )


def downgrade() -> None:
    """Remove allowed_domains from apps table."""
    op.drop_column("apps", "allowed_domains")
