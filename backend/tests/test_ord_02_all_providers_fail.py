"""Tests for T24: ORD-02 all-providers-fail, abandoned sweeper, max_age validation."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app.budget import reserve_budget, settle_reservation, sweep_abandoned_reservations
from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import BudgetPeriod, BudgetReservation, Team
from app.errors import GatewayError
from app.limits import acquire_request_id, get_redis_client
from app.limits.checks import RUNNING_TTL_SECONDS
from app.main import create_app
from app.providers import adapter as provider_adapter


def _ensure_test_db() -> str:
    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    return normalize_database_url(derive_test_database_url(raw_url))


def test_t24_rejects_max_age_minutes_zero_negative_or_below_timeout() -> None:
    admin_token = "test-admin-secret"
    app = create_app(
        Settings(
            admin_token=admin_token,
            provider_timeout_seconds=90.0,
            max_retries=0,
        )
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {admin_token}"}

    for bad_minutes in (0, -5, 1):
        resp = client.post(
            f"/admin/budgets/release-abandoned?max_age_minutes={bad_minutes}",
            headers=headers,
        )
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_request"


@pytest.mark.integration
@pytest.mark.anyio
async def test_ord_02_all_providers_fail_returns_503_and_settles_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        usd_to_bdt_rate=Decimal("100"),
    )
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_name = f"ord02-{uuid.uuid4().hex[:8]}"
    team_id: str | None = None

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as async_client:
            team_resp = await async_client.post(
                "/admin/teams",
                json={
                    "name": team_name,
                    "budget_limit_bdt": "100.000000",
                    "allowed_providers": ["mock"],
                    "allowed_models": ["mock-model"],
                },
                headers=admin_headers,
            )
            assert team_resp.status_code == 201
            team_id = team_resp.json()["id"]

            app_id = (
                await async_client.post(
                    "/admin/apps",
                    json={"team_id": team_id, "name": "ord02-app"},
                    headers=admin_headers,
                )
            ).json()["id"]
            raw_key = (
                await async_client.post(
                    "/admin/keys",
                    json={"app_id": app_id},
                    headers=admin_headers,
                )
            ).json()["api_key"]

            req_id = str(uuid.uuid4())
            original_mock = provider_adapter.call_mock_provider
            monkeypatch.setattr(
                provider_adapter,
                "call_mock_provider",
                AsyncMock(
                    side_effect=GatewayError(
                        status_code=503, code="providers_unavailable"
                    )
                ),
            )

            fail_resp = await async_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 50,
                },
                headers={
                    "Authorization": f"Bearer {raw_key}",
                    "X-Request-ID": req_id,
                },
            )
            assert fail_resp.status_code == 503
            assert fail_resp.json()["code"] == "providers_unavailable"
            assert fail_resp.json()["request_id"] == req_id
            assert fail_resp.headers["X-Request-ID"] == req_id

            # Retry with the same X-Request-ID must succeed once provider recovers.
            monkeypatch.setattr(provider_adapter, "call_mock_provider", original_mock)
            retry_resp = await async_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                    "max_tokens": 50,
                },
                headers={
                    "Authorization": f"Bearer {raw_key}",
                    "X-Request-ID": req_id,
                },
            )
            assert retry_resp.status_code == 200
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()

    assert team_id is not None
    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            period = session.scalar(
                select(BudgetPeriod).where(BudgetPeriod.team_id == uuid.UUID(team_id))
            )
            assert period is not None
            assert period.reserved_bdt == Decimal("0")
            assert period.spent_bdt > Decimal("0")

            team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
            if team is not None:
                session.delete(team)
                session.commit()
    finally:
        engine.dispose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_t24_automatic_sweeper_and_lifespan_release_abandoned() -> None:
    test_url = _ensure_test_db()
    settings = Settings(database_url=test_url, admin_token="test-admin-secret")
    async_engine = create_async_engine(normalize_database_url(test_url))
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)

    team_id = uuid.uuid4()
    try:
        async with session_factory() as session:
            team = Team(
                id=team_id,
                name=f"auto-sweep-{uuid.uuid4().hex[:8]}",
                budget_limit_bdt=Decimal("20.000000"),
                allowed_providers=["mock"],
                allowed_models=["mock-model"],
            )
            session.add(team)
            await session.commit()

            stale_time = datetime.now(UTC) - timedelta(hours=1)
            reservation = await reserve_budget(
                session, team, str(uuid.uuid4()), Decimal("1.500000"), at_utc=stale_time
            )
            reservation.created_at = stale_time
            await session.commit()

        released = await sweep_abandoned_reservations(session_factory, settings)
        assert released >= 1

        async with session_factory() as session:
            period = await session.scalar(
                select(BudgetPeriod).where(BudgetPeriod.team_id == team_id)
            )
            assert period is not None
            assert period.reserved_bdt == Decimal("0")

            row = await session.scalar(
                select(BudgetReservation).where(BudgetReservation.team_id == team_id)
            )
            assert row is not None
            assert row.status == "released"

        # Verify FastAPI lifespan starts and stops the background sweeper cleanly.
        with TestClient(create_app(settings)) as client:
            assert client.get("/health").status_code == 200
    finally:
        async with session_factory() as session:
            team_obj = await session.get(Team, team_id)
            if team_obj is not None:
                await session.delete(team_obj)
                await session.commit()
        await async_engine.dispose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_t24_sweeper_120s_slow_request_after_sweep_and_running_id_ttl() -> None:
    test_url = _ensure_test_db()
    settings = Settings(database_url=test_url, admin_token="test-admin-secret")
    async_engine = create_async_engine(normalize_database_url(test_url))
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)

    team_id = uuid.uuid4()
    now_utc = datetime.now(UTC)
    try:
        async with session_factory() as session:
            team = Team(
                id=team_id,
                name=f"slow-sweep-{uuid.uuid4().hex[:8]}",
                budget_limit_bdt=Decimal("20.000000"),
                allowed_providers=["mock"],
                allowed_models=["mock-model"],
            )
            session.add(team)
            await session.commit()

            # 119s old: must NOT be swept; 121s old: MUST be swept.
            res_recent = await reserve_budget(
                session, team, str(uuid.uuid4()), Decimal("1.000000"), at_utc=now_utc
            )
            res_recent.created_at = now_utc - timedelta(seconds=119)

            res_slow = await reserve_budget(
                session, team, str(uuid.uuid4()), Decimal("2.000000"), at_utc=now_utc
            )
            res_slow.created_at = now_utc - timedelta(seconds=121)
            await session.commit()

        released = await sweep_abandoned_reservations(
            session_factory, settings, now_utc=now_utc
        )
        assert released >= 1

        async with session_factory() as session:
            recent_row = await session.get(BudgetReservation, res_recent.id)
            slow_row = await session.get(BudgetReservation, res_slow.id)
            assert recent_row is not None and recent_row.status == "reserved"
            assert slow_row is not None and slow_row.status == "released"

            # Slow request finishes after its reservation was swept, and even a
            # duplicate settle call must record cost once and keep reserved_bdt >= 0.
            billed = Decimal("0.350000")
            await settle_reservation(session, res_slow, billed)
            await settle_reservation(session, res_slow, billed)
            await settle_reservation(session, res_recent, Decimal("0.100000"))

            period = await session.scalar(
                select(BudgetPeriod).where(BudgetPeriod.team_id == team_id)
            )
            assert period is not None
            assert period.reserved_bdt == Decimal("0.000000")
            assert period.spent_bdt == Decimal("0.450000")

        # Verify a crashed "running" request ID has a bounded Redis TTL (300s).
        redis_client = get_redis_client(settings.redis_url)
        try:
            key_id = uuid.uuid4()
            crashed_req_id = str(uuid.uuid4())
            await acquire_request_id(redis_client, key_id, crashed_req_id)
            ttl = await redis_client.ttl(f"req:{key_id}:{crashed_req_id}")
            assert 0 < ttl <= RUNNING_TTL_SECONDS == 300
            await redis_client.delete(f"req:{key_id}:{crashed_req_id}")
        finally:
            await redis_client.aclose()
    finally:
        async with session_factory() as session:
            team_obj = await session.get(Team, team_id)
            if team_obj is not None:
                await session.delete(team_obj)
                await session.commit()
        await async_engine.dispose()
