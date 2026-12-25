"""Tests for T38: Grafana login config, no passwords, and team RLS isolation."""

import json
import os
import uuid
from decimal import Decimal
from pathlib import Path

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import BudgetPeriod, RequestLog, Team

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = REPO_ROOT / "backend"


def _ensure_test_db() -> str:
    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    test_url = normalize_database_url(derive_test_database_url(raw_url))
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", test_url)
    command.upgrade(cfg, "head")
    return test_url


def test_acc_10_dashboard_requires_login_and_has_no_passwords() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert 'GF_AUTH_ANONYMOUS_ENABLED: "false"' in compose
    assert 'GF_AUTH_DISABLE_LOGIN_FORM: "false"' in compose
    assert "GRAFANA_ADMIN_PASSWORD" in compose
    assert "DASHBOARD_DB_PASSWORD:?" in compose
    assert "dashboard-db-init:" in compose
    grafana_section = compose.split("  grafana:", maxsplit=1)[1].split(
        "\nvolumes:", maxsplit=1
    )[0]
    assert "POSTGRES_PASSWORD" not in grafana_section

    ds_yaml = (
        REPO_ROOT / "dashboard/provisioning/datasources/postgres.yaml"
    ).read_text(encoding="utf-8")
    assert "user: gateway_grafana" in ds_yaml
    assert "$DASHBOARD_DB_PASSWORD" in ds_yaml
    assert "$POSTGRES_PASSWORD" not in ds_yaml
    assert "change-me" not in ds_yaml

    dash_json = (REPO_ROOT / "dashboard/dashboards/gatewise-overview.json").read_text(
        encoding="utf-8"
    )
    for view in (
        "v_dashboard_spend",
        "v_dashboard_usage",
        "v_dashboard_latency",
        "v_dashboard_failures",
        "v_dashboard_cache",
    ):
        assert view in dash_json

    dash = json.loads(dash_json)
    panels = {p["id"]: p for p in dash["panels"]}
    for pid in (1, 2, 3, 4, 5):
        assert "$__timeFilter(" in panels[pid]["targets"][0]["rawSql"], (
            f"panel {pid} missing $__timeFilter"
        )
    assert panels[1]["fieldConfig"]["overrides"][0]["matcher"]["options"] == "team_name"
    p1_cols = {ov["matcher"]["options"] for ov in panels[1]["fieldConfig"]["overrides"]}
    assert "budget_limit_bdt" in p1_cols
    assert panels[3]["fieldConfig"]["defaults"]["unit"] == "ms"
    steps = panels[3]["fieldConfig"]["defaults"]["thresholds"]["steps"]
    assert all(s["color"] != "red" for s in steps)
    p4_cols = {ov["matcher"]["options"] for ov in panels[4]["fieldConfig"]["overrides"]}
    assert "total" in p4_cols
    assert "of all requests" in panels[5]["title"]
    assert panels[5]["fieldConfig"]["defaults"]["unit"] == "percent"


@pytest.mark.integration
def test_acc_12_log_08_readonly_role_and_team_rls_isolation() -> None:
    test_url = _ensure_test_db()
    engine = create_engine(test_url)

    team_a_id = uuid.uuid4()
    team_b_id = uuid.uuid4()
    req_a = f"dash-a-{uuid.uuid4()}"
    req_b = f"dash-b-{uuid.uuid4()}"

    try:
        with Session(engine) as session:
            session.add_all(
                [
                    Team(
                        id=team_a_id,
                        name=f"dash-a-{uuid.uuid4().hex[:6]}",
                        budget_limit_bdt=Decimal("100.000000"),
                        allowed_providers=["mock"],
                        allowed_models=["mock-model"],
                    ),
                    Team(
                        id=team_b_id,
                        name=f"dash-b-{uuid.uuid4().hex[:6]}",
                        budget_limit_bdt=Decimal("200.000000"),
                        allowed_providers=["mock"],
                        allowed_models=["mock-model"],
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    BudgetPeriod(
                        id=uuid.uuid4(),
                        team_id=team_a_id,
                        period_key="2026-12",
                        spent_bdt=Decimal("10.000000"),
                        reserved_bdt=Decimal("0"),
                    ),
                    BudgetPeriod(
                        id=uuid.uuid4(),
                        team_id=team_b_id,
                        period_key="2026-12",
                        spent_bdt=Decimal("25.000000"),
                        reserved_bdt=Decimal("0"),
                    ),
                    RequestLog(
                        id=uuid.uuid4(),
                        request_id=req_a,
                        team_id=team_a_id,
                        model="mock-model",
                        prompt_tokens=3,
                        completion_tokens=2,
                        latency_ms=15,
                        cost_bdt=Decimal("0.010000"),
                        cache_status="miss",
                        status_code=200,
                    ),
                    RequestLog(
                        id=uuid.uuid4(),
                        request_id=req_b,
                        team_id=team_b_id,
                        model="mock-model",
                        prompt_tokens=4,
                        completion_tokens=2,
                        latency_ms=25,
                        cost_bdt=Decimal("0.020000"),
                        cache_status="hit",
                        status_code=200,
                    ),
                ]
            )
            session.commit()

        # Query as Team A under read-only role: Team A only, no api_keys.
        with Session(engine) as ro_session:
            ro_session.execute(text("SET LOCAL ROLE gateway_dashboard_ro"))
            ro_session.execute(text(f"SET LOCAL app.team_id = '{team_a_id}'"))
            spend_rows = (
                ro_session.execute(text("SELECT team_id FROM v_dashboard_spend"))
                .scalars()
                .all()
            )
            assert spend_rows == [team_a_id]

            usage_rows = (
                ro_session.execute(text("SELECT team_id FROM v_dashboard_usage"))
                .scalars()
                .all()
            )
            assert set(usage_rows) == {team_a_id}

            with pytest.raises(ProgrammingError):
                ro_session.execute(text("SELECT id FROM api_keys"))
            ro_session.rollback()

        # Query as Team B under read-only role: must see Team B only.
        with Session(engine) as ro_session_b:
            ro_session_b.execute(text("SET LOCAL ROLE gateway_dashboard_ro"))
            ro_session_b.execute(text(f"SET LOCAL app.team_id = '{team_b_id}'"))
            spend_rows_b = (
                ro_session_b.execute(text("SELECT team_id FROM v_dashboard_spend"))
                .scalars()
                .all()
            )
            assert spend_rows_b == [team_b_id]
            ro_session_b.rollback()
    finally:
        with Session(engine) as session:
            for tid in (team_a_id, team_b_id):
                session.execute(
                    text("DELETE FROM request_logs WHERE team_id = :tid"),
                    {"tid": tid},
                )
                team_obj = session.get(Team, tid)
                if team_obj is not None:
                    session.delete(team_obj)
            session.commit()
        engine.dispose()


@pytest.mark.integration
def test_acc_12_log_08_grafana_login_role_is_readonly_and_reads_all_views() -> None:
    test_url = _ensure_test_db()
    engine = create_engine(test_url)

    team_a_id = uuid.uuid4()
    team_b_id = uuid.uuid4()
    req_a = f"graf-a-{uuid.uuid4()}"
    req_b = f"graf-b-{uuid.uuid4()}"

    try:
        with Session(engine) as session:
            role_row = session.execute(
                text(
                    "SELECT rolsuper, rolcreaterole, rolcreatedb, rolcanlogin, "
                    "rolreplication, rolbypassrls, rolinherit, rolconfig "
                    "FROM pg_roles WHERE rolname = 'gateway_grafana'"
                )
            ).one()
            assert role_row.rolsuper is False
            assert role_row.rolcreaterole is False
            assert role_row.rolcreatedb is False
            assert role_row.rolreplication is False
            assert role_row.rolbypassrls is False
            assert role_row.rolinherit is True
            assert "app.team_id=all" in (role_row.rolconfig or [])

            memberships = (
                session.execute(
                    text(
                        "SELECT r.rolname "
                        "FROM pg_auth_members m "
                        "JOIN pg_roles u ON u.oid = m.member "
                        "JOIN pg_roles r ON r.oid = m.roleid "
                        "WHERE u.rolname = 'gateway_grafana'"
                    )
                )
                .scalars()
                .all()
            )
            assert memberships == ["gateway_dashboard_ro"]

            direct_grants = (
                session.execute(
                    text(
                        "SELECT table_name FROM information_schema.role_table_grants "
                        "WHERE grantee = 'gateway_grafana'"
                    )
                )
                .scalars()
                .all()
            )
            assert direct_grants == []

            session.add_all(
                [
                    Team(
                        id=team_a_id,
                        name=f"graf-a-{uuid.uuid4().hex[:6]}",
                        budget_limit_bdt=Decimal("100.000000"),
                        allowed_providers=["mock"],
                        allowed_models=["mock-model"],
                    ),
                    Team(
                        id=team_b_id,
                        name=f"graf-b-{uuid.uuid4().hex[:6]}",
                        budget_limit_bdt=Decimal("200.000000"),
                        allowed_providers=["mock"],
                        allowed_models=["mock-model"],
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    BudgetPeriod(
                        id=uuid.uuid4(),
                        team_id=team_a_id,
                        period_key="2026-12",
                        spent_bdt=Decimal("10.000000"),
                        reserved_bdt=Decimal("0"),
                    ),
                    BudgetPeriod(
                        id=uuid.uuid4(),
                        team_id=team_b_id,
                        period_key="2026-12",
                        spent_bdt=Decimal("25.000000"),
                        reserved_bdt=Decimal("0"),
                    ),
                    RequestLog(
                        id=uuid.uuid4(),
                        request_id=req_a,
                        team_id=team_a_id,
                        model="mock-model",
                        prompt_tokens=3,
                        completion_tokens=2,
                        latency_ms=15,
                        cost_bdt=Decimal("0.010000"),
                        cache_status="miss",
                        status_code=500,
                        reject_reason="internal_error",
                    ),
                    RequestLog(
                        id=uuid.uuid4(),
                        request_id=req_b,
                        team_id=team_b_id,
                        model="mock-model",
                        prompt_tokens=4,
                        completion_tokens=2,
                        latency_ms=25,
                        cost_bdt=Decimal("0.020000"),
                        cache_status="hit",
                        status_code=200,
                    ),
                ]
            )
            session.commit()

        # Verify RLS is enforced, api_keys and writes fail, and all 5 views read data.
        with Session(engine) as graf_session:
            graf_session.execute(text("SET LOCAL ROLE gateway_grafana"))
            # Without app.team_id, RLS hides rows (proves rolbypassrls is inactive).
            assert (
                graf_session.execute(
                    text(
                        "SELECT COUNT(*) FROM v_dashboard_spend "
                        "WHERE team_id IN (:ta, :tb)"
                    ),
                    {"ta": team_a_id, "tb": team_b_id},
                ).scalar_one()
                == 0
            )

            graf_session.execute(text("SET LOCAL app.team_id = 'all'"))
            for view_name in (
                "v_dashboard_spend",
                "v_dashboard_usage",
                "v_dashboard_latency",
                "v_dashboard_failures",
                "v_dashboard_cache",
            ):
                count = graf_session.execute(
                    text(f"SELECT COUNT(*) FROM {view_name}")
                ).scalar_one()
                assert count >= 1

            spend_teams = set(
                graf_session.execute(
                    text(
                        "SELECT team_id FROM v_dashboard_spend "
                        "WHERE team_id IN (:ta, :tb)"
                    ),
                    {"ta": team_a_id, "tb": team_b_id},
                )
                .scalars()
                .all()
            )
            assert spend_teams == {team_a_id, team_b_id}

            for bad_sql in (
                "SELECT id FROM api_keys",
                "INSERT INTO teams (id, name, budget_limit_bdt, "
                "allowed_providers, allowed_models) "
                "VALUES ('00000000-0000-0000-0000-000000000099', 'x', 1, '[]', '[]')",
                "UPDATE teams SET name = 'x'",
                "DELETE FROM request_logs",
                "CREATE TABLE public.should_fail (id int)",
            ):
                graf_session.execute(text("SAVEPOINT sp_ro_check"))
                with pytest.raises(ProgrammingError):
                    graf_session.execute(text(bad_sql))
                graf_session.execute(text("ROLLBACK TO SAVEPOINT sp_ro_check"))
            graf_session.rollback()

        dash_pw = os.environ.get("DASHBOARD_DB_PASSWORD", "")
        if dash_pw:
            from urllib.parse import urlsplit

            with Session(engine) as session:
                can_login = session.execute(
                    text(
                        "SELECT rolcanlogin FROM pg_roles "
                        "WHERE rolname = 'gateway_grafana'"
                    )
                ).scalar_one()
                assert can_login is True

            parts = urlsplit(test_url.replace("postgresql+psycopg://", "postgresql://"))
            with psycopg.connect(
                host=parts.hostname or "127.0.0.1",
                port=parts.port or 5432,
                dbname=parts.path.lstrip("/"),
                user="gateway_grafana",
                password=dash_pw,
            ) as conn:
                team_setting = conn.execute("SHOW app.team_id").fetchone()
                assert team_setting is not None and team_setting[0] == "all"
                for view_name in (
                    "v_dashboard_spend",
                    "v_dashboard_usage",
                    "v_dashboard_latency",
                    "v_dashboard_failures",
                    "v_dashboard_cache",
                ):
                    row = conn.execute(
                        sql.SQL("SELECT COUNT(*) FROM {}").format(
                            sql.Identifier(view_name)
                        )
                    ).fetchone()
                    assert row is not None and row[0] >= 1
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute("SELECT id FROM api_keys")
                conn.rollback()
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    conn.execute(
                        "INSERT INTO teams (id, name, budget_limit_bdt, "
                        "allowed_providers, allowed_models) "
                        "VALUES ('00000000-0000-0000-0000-000000000098', "
                        "'x', 1, '[]', '[]')"
                    )
                conn.rollback()
    finally:
        with Session(engine) as session:
            for tid in (team_a_id, team_b_id):
                session.execute(
                    text("DELETE FROM request_logs WHERE team_id = :tid"),
                    {"tid": tid},
                )
                team_obj = session.get(Team, tid)
                if team_obj is not None:
                    session.delete(team_obj)
            session.commit()
        engine.dispose()
