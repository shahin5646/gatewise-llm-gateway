"""Create read-only Grafana login role inheriting gateway_dashboard_ro.

Revision ID: 0010_grafana_login_role
Revises: 0009_app_approved_numbers
Create Date: 2026-12-26
"""

import os
from collections.abc import Sequence

from alembic import op

revision: str = "0010_grafana_login_role"
down_revision: str | Sequence[str] | None = "0009_app_approved_numbers"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create gateway_grafana login role with only gateway_dashboard_ro (ACC-12)."""
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_roles WHERE rolname = 'gateway_grafana'
            ) THEN
                CREATE ROLE gateway_grafana
                    NOLOGIN
                    NOSUPERUSER
                    NOCREATEDB
                    NOCREATEROLE
                    NOREPLICATION
                    NOBYPASSRLS
                    INHERIT;
            END IF;
        END
        $$;
        """
    )
    op.execute("GRANT gateway_dashboard_ro TO gateway_grafana;")
    op.execute("ALTER ROLE gateway_grafana SET app.team_id = 'all';")

    dash_pw = os.environ.get("DASHBOARD_DB_PASSWORD", "")
    if dash_pw:
        op.get_bind().exec_driver_sql(
            "SELECT set_config('app.dash_pw', %s, true)",
            (dash_pw,),
        )
        op.execute(
            """
            DO $$
            BEGIN
                EXECUTE format(
                    'ALTER ROLE gateway_grafana WITH LOGIN PASSWORD %L',
                    current_setting('app.dash_pw', true)
                );
            END
            $$;
            """
        )
        op.execute("SELECT set_config('app.dash_pw', '', true);")


def downgrade() -> None:
    """Revoke dashboard role membership and reset session team setting."""
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM pg_roles WHERE rolname = 'gateway_grafana'
            ) THEN
                IF EXISTS (
                    SELECT 1 FROM pg_roles WHERE rolname = 'gateway_dashboard_ro'
                ) THEN
                    REVOKE gateway_dashboard_ro FROM gateway_grafana;
                END IF;
                ALTER ROLE gateway_grafana RESET app.team_id;
            END IF;
        END
        $$;
        """
    )
