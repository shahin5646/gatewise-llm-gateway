"""Add injection_status column to request_logs.

Revision ID: 0005_req_log_injection_status
Revises: 0004_request_logs
Create Date: 2026-12-24
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005_req_log_injection_status"
down_revision: str | Sequence[str] | None = "0004_request_logs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add injection_status to request_logs (INJ-04)."""
    op.add_column(
        "request_logs",
        sa.Column(
            "injection_status",
            sa.String(length=16),
            server_default="clean",
            nullable=False,
        ),
    )


def downgrade() -> None:
    """Drop injection_status from request_logs."""
    op.drop_column("request_logs", "injection_status")
