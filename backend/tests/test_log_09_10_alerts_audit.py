"""Tests for T39: alerts (LOG-09) and audit log (LOG-10)."""

import asyncio
import sys
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.alerts import evaluate_alerts
from app.budget import dhaka_period_key
from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import (
    AlertEvent,
    AuditLog,
    BudgetPeriod,
    ProviderAttempt,
    RequestLog,
    Team,
)
from app.main import create_app

BACKEND_DIR = Path(__file__).resolve().parents[1]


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


@pytest.mark.integration
@pytest.mark.anyio
async def test_log_10_budget_change_and_key_actions_recorded_in_audit_log() -> None:
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    settings = Settings(database_url=test_url, admin_token=admin_token)
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_id: str | None = None
    raw_key = ""

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            team_id = (
                await client.post(
                    "/admin/teams",
                    json={
                        "name": f"aud-{uuid.uuid4().hex[:8]}",
                        "budget_limit_bdt": "100.000000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                    headers=admin_headers,
                )
            ).json()["id"]

            patch_resp = await client.patch(
                f"/admin/teams/{team_id}/budget",
                json={"budget_limit_bdt": "250.000000"},
                headers=admin_headers,
            )
            assert patch_resp.status_code == 200
            assert Decimal(patch_resp.json()["budget_limit_bdt"]) == Decimal(
                "250.000000"
            )

            app_id = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_id, "name": "aud-app"},
                    headers=admin_headers,
                )
            ).json()["id"]
            key_data = (
                await client.post(
                    "/admin/keys", json={"app_id": app_id}, headers=admin_headers
                )
            ).json()
            raw_key = key_data["api_key"]
            key_id = key_data["id"]

            rev_resp = await client.post(
                f"/admin/keys/{key_id}/revoke", headers=admin_headers
            )
            assert rev_resp.status_code == 200
    finally:
        eng = getattr(app.state, "db_engine", None)
        if eng is not None:
            await eng.dispose()

    assert team_id is not None
    async_engine = create_async_engine(normalize_database_url(test_url))
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            budget_audit = await session.scalar(
                select(AuditLog).where(
                    AuditLog.target_id == team_id,
                    AuditLog.action == "team_budget_updated",
                )
            )
            assert budget_audit is not None
            assert budget_audit.detail["old_budget_bdt"] == "100.000000"
            assert budget_audit.detail["new_budget_bdt"] == "250.000000"

            key_audit = await session.scalar(
                select(AuditLog).where(
                    AuditLog.target_id == key_id,
                    AuditLog.action == "key_revoked",
                )
            )
            assert key_audit is not None
            assert raw_key not in str(key_audit.detail)

            team_obj = await session.get(Team, uuid.UUID(team_id))
            if team_obj is not None:
                await session.delete(team_obj)
            await session.commit()
    finally:
        await async_engine.dispose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_log_09_alerts_just_below_and_at_threshold_and_once_per_month() -> None:
    if sys.platform == "win32" and not isinstance(
        asyncio.get_event_loop_policy(), asyncio.WindowsSelectorEventLoopPolicy
    ):
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    test_url = _ensure_test_db()
    settings = Settings(
        database_url=test_url,
        budget_alert_percent=80,
        error_rate_alert_percent=5,
        provider_failure_alert_count=5,
    )
    async_engine = create_async_engine(normalize_database_url(test_url))
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)

    now_utc = datetime(2030, 1, 15, 12, 0, tzinfo=UTC)
    period_key = dhaka_period_key(now_utc)
    team_id = uuid.uuid4()
    prov_name = f"prov-alert-{uuid.uuid4().hex[:6]}"
    created_req_ids: list[str] = []

    try:
        async with session_factory() as session:
            team = Team(
                id=team_id,
                name=f"alrt-{uuid.uuid4().hex[:6]}",
                budget_limit_bdt=Decimal("100.000000"),
                allowed_providers=["mock"],
                allowed_models=["mock-model"],
            )
            session.add(team)
            await session.flush()

            # 1. Budget alert: 79.99 -> no alert; 80.00 -> fires once.
            period = BudgetPeriod(
                id=uuid.uuid4(),
                team_id=team_id,
                period_key=period_key,
                spent_bdt=Decimal("50.000000"),
                reserved_bdt=Decimal("29.990000"),
            )
            session.add(period)
            await session.commit()

            below_alerts = await evaluate_alerts(session, settings, now_utc=now_utc)
            assert not any(
                a.alert_type == "budget_nearly_used" and team.name in a.scope
                for a in below_alerts
            )

            period.reserved_bdt = Decimal("30.000000")
            await session.commit()

            at_alerts = await evaluate_alerts(session, settings, now_utc=now_utc)
            budget_hits = [
                a
                for a in at_alerts
                if a.alert_type == "budget_nearly_used" and team.name in a.scope
            ]
            assert len(budget_hits) == 1

            # Second evaluation in same month must NOT fire again.
            repeat_alerts = await evaluate_alerts(session, settings, now_utc=now_utc)
            assert not any(
                a.alert_type == "budget_nearly_used" and team.name in a.scope
                for a in repeat_alerts
            )

            # 2. Error rate: 19 requests (even with 500s) -> below 20 min, no alert.
            #    20 requests with 401/402/429 rejections -> ignored, no alert.
            #    20 requests with 1 x 503 (5%) -> fires high_error_rate.
            for idx in range(19):
                rid = f"err-{uuid.uuid4()}"
                created_req_ids.append(rid)
                session.add(
                    RequestLog(
                        id=uuid.uuid4(),
                        request_id=rid,
                        team_id=team_id,
                        model="mock-model",
                        prompt_tokens=1,
                        completion_tokens=1,
                        latency_ms=5,
                        cost_bdt=Decimal("0"),
                        cache_status="miss",
                        status_code=401 if idx < 17 else 500,
                        created_at=now_utc,
                    )
                )
            await session.commit()
            assert not any(
                a.alert_type == "high_error_rate"
                for a in await evaluate_alerts(session, settings, now_utc=now_utc)
            )

            # Add 1 more 429 (now 20 reqs, 2/20 = 10% -> fires; wait: reset those 2 500s
            # to 402 first so we test 20 reqs with 0 5xx -> 0 alerts, then 1 503 -> 5%).
            all_logs = (
                await session.scalars(
                    select(RequestLog).where(RequestLog.team_id == team_id)
                )
            ).all()
            for row in all_logs:
                row.status_code = 402
            rid20 = f"err-{uuid.uuid4()}"
            created_req_ids.append(rid20)
            session.add(
                RequestLog(
                    id=uuid.uuid4(),
                    request_id=rid20,
                    team_id=team_id,
                    model="mock-model",
                    prompt_tokens=1,
                    completion_tokens=1,
                    latency_ms=5,
                    cost_bdt=Decimal("0"),
                    cache_status="miss",
                    status_code=429,
                    created_at=now_utc,
                )
            )
            await session.commit()
            assert not any(
                a.alert_type == "high_error_rate"
                for a in await evaluate_alerts(session, settings, now_utc=now_utc)
            )

            # Flip 1 of the 20 requests to 503 (1/20 = 5% >= 5%) -> fires!
            all_logs[0].status_code = 503
            await session.commit()
            err_alerts = await evaluate_alerts(session, settings, now_utc=now_utc)
            assert any(a.alert_type == "high_error_rate" for a in err_alerts)

            # 3. Provider failures: 4 failures -> no alert; 5th failure -> fires.
            log_row = all_logs[0]
            for idx in range(4):
                session.add(
                    ProviderAttempt(
                        id=uuid.uuid4(),
                        request_log_id=log_row.id,
                        request_id=log_row.request_id,
                        provider=prov_name,
                        model="mock-model",
                        attempt_number=idx + 1,
                        outcome="retryable_status",
                        status_code=503,
                        created_at=now_utc,
                    )
                )
            await session.commit()
            assert not any(
                a.alert_type == "provider_failures" and a.scope == prov_name
                for a in await evaluate_alerts(session, settings, now_utc=now_utc)
            )

            session.add(
                ProviderAttempt(
                    id=uuid.uuid4(),
                    request_log_id=log_row.id,
                    request_id=log_row.request_id,
                    provider=prov_name,
                    model="mock-model",
                    attempt_number=5,
                    outcome="timeout",
                    created_at=now_utc,
                )
            )
            await session.commit()
            prov_alerts = await evaluate_alerts(session, settings, now_utc=now_utc)
            assert any(
                a.alert_type == "provider_failures" and a.scope == prov_name
                for a in prov_alerts
            )
    finally:
        async with session_factory() as session:
            for rid in created_req_ids:
                r = await session.scalar(
                    select(RequestLog).where(RequestLog.request_id == rid)
                )
                if r is not None:
                    await session.delete(r)
            team_obj = await session.get(Team, team_id)
            if team_obj is not None:
                await session.delete(team_obj)
            await session.execute(
                delete(AlertEvent).where(
                    AlertEvent.scope_key == f"{team_id}:{period_key}"
                )
            )
            await session.commit()
        await async_engine.dispose()
