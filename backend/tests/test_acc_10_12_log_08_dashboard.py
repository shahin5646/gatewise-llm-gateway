"""Tests for T38: Grafana login config, no passwords, and team RLS isolation."""

import json
import uuid
from decimal import Decimal
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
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

    ds_yaml = (
        REPO_ROOT / "dashboard/provisioning/datasources/postgres.yaml"
    ).read_text(encoding="utf-8")
    assert "$POSTGRES_PASSWORD" in ds_yaml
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
