"""Create read-only dashboard role, views, and team RLS policies.

Revision ID: 0006_dashboard_ro
Revises: 0005_req_log_injection_status
Create Date: 2026-12-24
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006_dashboard_ro"
down_revision: str | Sequence[str] | None = "0005_req_log_injection_status"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create gateway_dashboard_ro role, safe views, and team RLS (ACC-12, LOG-08)."""
    op.execute(
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_roles WHERE rolname = 'gateway_dashboard_ro'
            ) THEN
                CREATE ROLE gateway_dashboard_ro NOLOGIN;
            END IF;
        END
        $$;
        """
    )

    op.execute(
        """
        CREATE OR REPLACE VIEW v_dashboard_spend WITH (security_invoker = true) AS
        SELECT
            t.id AS team_id,
            t.name AS team_name,
            t.budget_limit_bdt,
            bp.period_key,
            bp.spent_bdt,
            bp.reserved_bdt
        FROM teams t
        JOIN budget_periods bp ON bp.team_id = t.id;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE VIEW v_dashboard_usage WITH (security_invoker = true) AS
        SELECT
            team_id,
            app_id,
            model,
            prompt_tokens,
            completion_tokens,
            created_at
        FROM request_logs;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE VIEW v_dashboard_latency WITH (security_invoker = true) AS
        SELECT
            team_id,
            latency_ms,
            created_at
        FROM request_logs;
        """
    )
    op.execute(
        """
        CREATE OR REPLACE VIEW v_dashboard_failures WITH (security_invoker = true) AS
        SELECT
            team_id,
            status_code,
            reject_reason,
            injection_status,
            created_at
        FROM request_logs
        WHERE status_code >= 400 OR injection_status <> 'clean';
        """
    )
    op.execute(
        """
        CREATE OR REPLACE VIEW v_dashboard_cache WITH (security_invoker = true) AS
        SELECT
            team_id,
            cache_status,
            created_at
        FROM request_logs;
        """
    )

    # Read-only grants: never grant api_keys to dashboard role.
    op.execute(
        "GRANT SELECT ON teams, apps, budget_periods, request_logs, "
        "provider_attempts, v_dashboard_spend, v_dashboard_usage, "
        "v_dashboard_latency, v_dashboard_failures, v_dashboard_cache "
        "TO gateway_dashboard_ro;"
    )

    for tbl, col in (
        ("teams", "id"),
        ("apps", "team_id"),
        ("budget_periods", "team_id"),
        ("request_logs", "team_id"),
    ):
        op.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY;")
        op.execute(
            f"""
            CREATE POLICY {tbl}_team_isolation ON {tbl}
            FOR SELECT TO gateway_dashboard_ro
            USING (
                current_setting('app.team_id', true) = 'all'
                OR {col}::text = current_setting('app.team_id', true)
            );
            """
        )


def downgrade() -> None:
    """Drop dashboard RLS policies, views, and role."""
    for tbl in ("request_logs", "budget_periods", "apps", "teams"):
        op.execute(f"DROP POLICY IF EXISTS {tbl}_team_isolation ON {tbl};")
        op.execute(f"ALTER TABLE {tbl} DISABLE ROW LEVEL SECURITY;")

    for view in (
        "v_dashboard_cache",
        "v_dashboard_failures",
        "v_dashboard_latency",
        "v_dashboard_usage",
        "v_dashboard_spend",
    ):
        op.execute(f"DROP VIEW IF EXISTS {view};")

    op.execute(
        "REVOKE ALL ON teams, apps, budget_periods, request_logs, "
        "provider_attempts FROM gateway_dashboard_ro;"
    )
