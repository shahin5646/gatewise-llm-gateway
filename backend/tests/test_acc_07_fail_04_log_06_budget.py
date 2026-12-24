"""Tests for atomic budget reservation, Dhaka-time reset, and parallel safety."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit, urlunsplit

import httpx
import psycopg
import pytest
from alembic import command
from alembic.config import Config
from psycopg import sql
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.budget import (
    compute_cost_bdt,
    dhaka_period_key,
    estimate_input_tokens,
    reserve_budget,
)
from app.config import (
    Settings,
    assert_test_database_url,
    derive_test_database_url,
    get_settings,
    normalize_database_url,
)
from app.db.models import ApiKey, App, BudgetPeriod, BudgetReservation, Team
from app.errors import GatewayError
from app.main import create_app
from app.pipeline import ChatCompletionRequest, ChatMessage, run_chat_pipeline
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult
from app.replies import inject_canary_system_message

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _ensure_test_db() -> str:
    test_url = assert_test_database_url(
        derive_test_database_url(get_settings().database_url)
    )
    parts = urlsplit(test_url)
    test_db_name = parts.path.lstrip("/")
    admin_url = urlunsplit(
        ("postgresql", parts.netloc, "/postgres", parts.query, parts.fragment)
    )
    with psycopg.connect(admin_url, autocommit=True) as conn:
        row = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            (test_db_name,),
        ).fetchone()
        if row is None:
            conn.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(test_db_name))
            )
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", test_url)
    command.upgrade(cfg, "head")
    return test_url


def test_log_06_dhaka_period_resets_at_midnight_dhaka_time() -> None:
    before_midnight_dhaka = datetime(2026, 12, 31, 17, 59, 59, tzinfo=UTC)
    at_midnight_dhaka = datetime(2026, 12, 31, 18, 0, 0, tzinfo=UTC)

    assert dhaka_period_key(before_midnight_dhaka) == "2026-12"
    assert dhaka_period_key(at_midnight_dhaka) == "2027-01"


def test_acc_07_sub_paisa_decimal_precision() -> None:
    # 1 input token + 2 output tokens at USD 1/2 per 1M and fake rate 100.00
    cost = compute_cost_bdt(1, 2, Decimal("100.00"))
    assert isinstance(cost, Decimal)
    assert cost == Decimal("0.000500")
    assert cost < Decimal("0.01")


def test_acc_07_upper_bound_estimate_for_bangla_system_history() -> None:
    rate = Decimal("100.00")
    messages = [
        {"role": "system", "content": "আপনি একজন সহায়ক সহকারী।"},
        {"role": "assistant", "content": "Previous reply in Banglish: refund hobe."},
        {"role": "user", "content": "আমার টাকা ফেরত দিন।"},
    ]
    est_tokens = estimate_input_tokens(messages)
    word_tokens = sum(max(1, len(m["content"].split())) for m in messages)
    assert est_tokens > word_tokens

    reserved = compute_cost_bdt(est_tokens, 1024, rate)
    settled = compute_cost_bdt(word_tokens, 2, rate)
    assert settled <= reserved


@pytest.mark.anyio
async def test_acc_07_missing_exchange_rate_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dummy_auth = AuthenticatedApp(
        team=Team(
            id=uuid.uuid4(),
            name="t",
            budget_limit_bdt=Decimal("100"),
            allowed_providers=["mock"],
            allowed_models=["mock-model"],
        ),
        app=App(id=uuid.uuid4(), team_id=uuid.uuid4(), name="a"),
        api_key=ApiKey(id=uuid.uuid4(), app_id=uuid.uuid4(), key_hash="h"),
    )
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=dummy_auth)
    )
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )

    with pytest.raises(GatewayError) as exc_info:
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Hi")],
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=None),
            session=AsyncMock(add=MagicMock()),
        )
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "check_unavailable"


@pytest.mark.anyio
async def test_acc_07_bad_reply_settles_billed_cost_and_provider_error_settles_reserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rate = Decimal("100.00")
    dummy_auth = AuthenticatedApp(
        team=Team(
            id=uuid.uuid4(),
            name="t",
            budget_limit_bdt=Decimal("100"),
            allowed_providers=["mock"],
            allowed_models=["mock-model"],
        ),
        app=App(id=uuid.uuid4(), team_id=uuid.uuid4(), name="a"),
        api_key=ApiKey(id=uuid.uuid4(), app_id=uuid.uuid4(), key_hash="h"),
    )
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=dummy_auth)
    )
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )

    reserved_bdt = Decimal("0.050000")
    fake_res = AsyncMock(reserved_bdt=reserved_bdt)
    monkeypatch.setattr(pipeline, "reserve_budget", AsyncMock(return_value=fake_res))
    settled: list[Decimal] = []

    async def _capture_settle(_session: object, _res: object, billed: Decimal) -> None:
        settled.append(billed)

    monkeypatch.setattr(pipeline, "settle_reservation", _capture_settle)

    # 1. Provider returned usage, then 502 bad_reply -> must settle billed cost, not 0
    monkeypatch.setattr(
        provider_adapter,
        "call_mock_provider",
        AsyncMock(
            return_value=MockProviderResult(
                model="mock-model",
                content="Broken <<PHONE_deadbeef_1>>",
                prompt_tokens=10,
                completion_tokens=5,
            )
        ),
    )
    with pytest.raises(GatewayError) as bad_err:
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Hi")],
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=rate),
            session=AsyncMock(add=MagicMock()),
        )
    assert bad_err.value.status_code == 502
    assert settled[-1] == compute_cost_bdt(10, 5, rate)

    # 2. Provider failed with unknown usage -> must settle full reserved amount
    monkeypatch.setattr(
        provider_adapter,
        "call_mock_provider",
        AsyncMock(side_effect=RuntimeError("provider_disconnect")),
    )
    with pytest.raises(RuntimeError):
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Hi")],
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=rate),
            session=AsyncMock(add=MagicMock()),
        )
    assert settled[-1] == reserved_bdt


@pytest.mark.integration
@pytest.mark.anyio
async def test_acc_07_fail_04_50_parallel_requests_cannot_overspend() -> None:
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    fake_rate = Decimal("100.00")
    # Input "hi" has est_input_tokens = 2 + 4 = 6; max_output_tokens = 100.
    # Budget allows at most 5 parallel reservations, never 6+.
    est_input = estimate_input_tokens(
        inject_canary_system_message([{"role": "user", "content": "hi"}], "0" * 16)
    )
    estimate_per_req = compute_cost_bdt(est_input, 100, fake_rate)
    budget_limit = estimate_per_req * 5

    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        usd_to_bdt_rate=fake_rate,
        max_output_tokens=100,
        rate_limit_per_minute=200,
        max_retries=0,
    )
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_name = f"race-team-{uuid.uuid4().hex[:8]}"

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as async_client:
            team_resp = await async_client.post(
                "/admin/teams",
                json={
                    "name": team_name,
                    "budget_limit_bdt": str(budget_limit),
                    "allowed_providers": ["mock"],
                    "allowed_models": ["mock-model"],
                },
                headers=admin_headers,
            )
            team_id = team_resp.json()["id"]
            app_resp = await async_client.post(
                "/admin/apps",
                json={"team_id": team_id, "name": "race-app"},
                headers=admin_headers,
            )
            app_id = app_resp.json()["id"]
            key_resp = await async_client.post(
                "/admin/keys", json={"app_id": app_id}, headers=admin_headers
            )
            raw_key = key_resp.json()["api_key"]

            tasks = [
                async_client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "auto",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 100,
                    },
                    headers={"Authorization": f"Bearer {raw_key}"},
                )
                for _ in range(50)
            ]
            responses = await asyncio.gather(*tasks)
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()

    statuses = [r.status_code for r in responses]
    count_200 = statuses.count(200)
    count_402 = statuses.count(402)
    print(f"50-request parallel result: 200={count_200}, 402={count_402}")
    assert count_200 >= 5
    assert count_402 > 0
    assert count_200 + count_402 == 50

    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            period = session.scalar(
                select(BudgetPeriod).where(BudgetPeriod.team_id == uuid.UUID(team_id))
            )
            assert period is not None
            assert period.reserved_bdt == Decimal("0")
            assert period.spent_bdt <= budget_limit

            team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
            if team is not None:
                session.delete(team)
                session.commit()
    finally:
        engine.dispose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_acc_07_abandoned_reservation_released_via_admin() -> None:
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    app = create_app(Settings(database_url=test_url, admin_token=admin_token))
    async_engine = create_async_engine(normalize_database_url(test_url))
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)

    team_id = uuid.uuid4()
    try:
        async with session_factory() as session:
            team = Team(
                id=team_id,
                name=f"abandoned-{uuid.uuid4().hex[:8]}",
                budget_limit_bdt=Decimal("10.000000"),
                allowed_providers=["mock"],
                allowed_models=["mock-model"],
            )
            session.add(team)
            await session.commit()

            stale_time = datetime.now(UTC) - timedelta(hours=1)
            reservation = await reserve_budget(
                session, team, str(uuid.uuid4()), Decimal("1.250000"), at_utc=stale_time
            )
            reservation.created_at = stale_time
            await session.commit()

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as async_client:
            resp = await async_client.post(
                "/admin/budgets/release-abandoned?max_age_minutes=10",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
            assert resp.status_code == 200
            assert resp.json()["released"] >= 1

        async with session_factory() as session:
            period = await session.scalar(
                select(BudgetPeriod).where(BudgetPeriod.team_id == team_id)
            )
            assert period is not None
            assert period.reserved_bdt == Decimal("0")

            team_row = await session.get(Team, team_id)
            if team_row is not None:
                await session.delete(team_row)
                await session.commit()
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()
        await async_engine.dispose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_acc_07_log_insert_failure_never_loses_money(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_url = _ensure_test_db()
    async_engine = create_async_engine(normalize_database_url(test_url))
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)

    team_id = uuid.uuid4()
    app_id = uuid.uuid4()
    key_id = uuid.uuid4()
    req_id = str(uuid.uuid4())
    try:
        async with session_factory() as session:
            team = Team(
                id=team_id,
                name=f"log-fail-{uuid.uuid4().hex[:8]}",
                budget_limit_bdt=Decimal("100.000000"),
                allowed_providers=["mock"],
                allowed_models=["mock-model"],
            )
            app_row = App(id=app_id, team_id=team_id, name="log-fail-app")
            key_row = ApiKey(
                id=key_id,
                app_id=app_id,
                key_hash="logfail_hash_" + uuid.uuid4().hex,
            )
            session.add(team)
            await session.flush()
            session.add(app_row)
            await session.flush()
            session.add(key_row)
            await session.commit()

            dummy_auth = AuthenticatedApp(team=team, app=app_row, api_key=key_row)
            monkeypatch.setattr(
                pipeline, "authenticate_app_key", AsyncMock(return_value=dummy_auth)
            )
            monkeypatch.setattr(
                pipeline, "acquire_request_id", AsyncMock(return_value=None)
            )
            monkeypatch.setattr(
                pipeline, "enforce_rate_limit", AsyncMock(return_value=None)
            )
            monkeypatch.setattr(
                pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
            )
            monkeypatch.setattr(
                pipeline, "release_failed_request_id", AsyncMock(return_value=None)
            )
            monkeypatch.setattr(
                pipeline,
                "record_request_log",
                AsyncMock(side_effect=RuntimeError("simulated-log-insert-failure")),
            )

            resp = await run_chat_pipeline(
                auth_header="Bearer gw_dummy",
                payload=ChatCompletionRequest(
                    model="auto",
                    messages=[ChatMessage(role="user", content="Hi")],
                    max_tokens=16,
                ),
                request_id=req_id,
                body_bytes=32,
                settings=Settings(
                    database_url=test_url, usd_to_bdt_rate=Decimal("124.96")
                ),
                session=session,
                redis_client=AsyncMock(
                    exists=AsyncMock(return_value=0),
                    get=AsyncMock(return_value=None),
                ),
            )
            assert resp.choices[0].message.content == "mock-reply: ok"

        async with session_factory() as check_session:
            reservation = await check_session.scalar(
                select(BudgetReservation).where(BudgetReservation.request_id == req_id)
            )
            assert reservation is not None
            assert reservation.status == "settled"
            period = await check_session.scalar(
                select(BudgetPeriod).where(BudgetPeriod.team_id == team_id)
            )
            assert period is not None
            assert period.reserved_bdt == Decimal("0")
            assert period.spent_bdt > Decimal("0")

            team_row = await check_session.get(Team, team_id)
            if team_row is not None:
                await check_session.delete(team_row)
                await check_session.commit()
    finally:
        await async_engine.dispose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_acc_07_fail_04_50_parallel_requests_cannot_overspend_with_retry() -> (
    None
):
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    fake_rate = Decimal("100.00")
    est_input = estimate_input_tokens(
        inject_canary_system_message([{"role": "user", "content": "hi"}], "0" * 16)
    )
    estimate_per_req = compute_cost_bdt(est_input, 100, fake_rate)
    budget_limit = estimate_per_req * 5

    # With MAX_RETRIES=1, each request reserves 2x single-attempt cost (<= 2 at once).
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        usd_to_bdt_rate=fake_rate,
        max_output_tokens=100,
        rate_limit_per_minute=200,
        max_retries=1,
    )
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_name = f"race-retry-{uuid.uuid4().hex[:8]}"

    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as async_client:
            team_resp = await async_client.post(
                "/admin/teams",
                json={
                    "name": team_name,
                    "budget_limit_bdt": str(budget_limit),
                    "allowed_providers": ["mock"],
                    "allowed_models": ["mock-model"],
                },
                headers=admin_headers,
            )
            team_id = team_resp.json()["id"]
            app_resp = await async_client.post(
                "/admin/apps",
                json={"team_id": team_id, "name": "race-retry-app"},
                headers=admin_headers,
            )
            app_id = app_resp.json()["id"]
            raw_key = (
                await async_client.post(
                    "/admin/keys", json={"app_id": app_id}, headers=admin_headers
                )
            ).json()["api_key"]

            tasks = [
                async_client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "auto",
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 100,
                    },
                    headers={"Authorization": f"Bearer {raw_key}"},
                )
                for _ in range(50)
            ]
            responses = await asyncio.gather(*tasks)
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()

    statuses = [r.status_code for r in responses]
    count_200 = statuses.count(200)
    count_402 = statuses.count(402)
    assert count_200 >= 2
    assert count_402 > 0
    assert count_200 + count_402 == 50

    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            period = session.scalar(
                select(BudgetPeriod).where(BudgetPeriod.team_id == uuid.UUID(team_id))
            )
            assert period is not None
            assert period.reserved_bdt == Decimal("0")
            assert period.spent_bdt <= budget_limit

            team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
            if team is not None:
                session.delete(team)
                session.commit()
    finally:
        engine.dispose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_acc_07_hidden_prompt_tokens_cannot_exceed_budget_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_url = _ensure_test_db()
    rate = Decimal("100.00")
    budget_limit = Decimal("0.000600")
    team_id = uuid.uuid4()
    app_id = uuid.uuid4()
    key_id = uuid.uuid4()

    sync_engine = create_engine(test_url)
    try:
        with Session(sync_engine) as sync_session:
            sync_session.add(
                Team(
                    id=team_id,
                    name=f"groq-limit-{team_id.hex[:8]}",
                    budget_limit_bdt=budget_limit,
                    allowed_providers=["groq"],
                    allowed_models=["openai/gpt-oss-20b"],
                )
            )
            sync_session.flush()
            sync_session.add(App(id=app_id, team_id=team_id, name="a"))
            sync_session.flush()
            sync_session.add(ApiKey(id=key_id, app_id=app_id, key_hash=key_id.hex))
            sync_session.commit()
    finally:
        sync_engine.dispose()

    async_engine = create_async_engine(test_url)
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)
    try:
        async with session_factory() as async_session:
            team_obj = await async_session.get(Team, team_id)
            app_obj = await async_session.get(App, app_id)
            key_obj = await async_session.get(ApiKey, key_id)
            assert team_obj is not None and app_obj is not None and key_obj is not None
            dummy_auth = AuthenticatedApp(team=team_obj, app=app_obj, api_key=key_obj)

            monkeypatch.setattr(
                pipeline, "authenticate_app_key", AsyncMock(return_value=dummy_auth)
            )
            monkeypatch.setattr(
                pipeline, "acquire_request_id", AsyncMock(return_value=None)
            )
            monkeypatch.setattr(
                pipeline, "enforce_rate_limit", AsyncMock(return_value=None)
            )
            monkeypatch.setattr(
                pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
            )
            monkeypatch.setattr(
                pipeline, "release_failed_request_id", AsyncMock(return_value=None)
            )

            orig_call_provider = provider_adapter.call_provider

            def _groq_more_input_tokens(_request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {"message": {"content": "ok"}, "finish_reason": "stop"}
                        ],
                        "usage": {"prompt_tokens": 155, "completion_tokens": 1},
                    },
                )

            async def _call_with_transport(
                requested_model: str,
                messages: list[dict[str, str]],
                t: Team,
                settings: Settings,
                **kwargs: object,
            ) -> provider_adapter.ProviderCallResult:
                return await orig_call_provider(
                    requested_model,
                    messages,
                    t,
                    settings,
                    transport=httpx.MockTransport(_groq_more_input_tokens),
                    attempts_out=kwargs.get("attempts_out"),  # type: ignore[arg-type]
                    allow_model_switch=bool(kwargs.get("allow_model_switch", False)),
                    max_tokens=kwargs.get("max_tokens"),  # type: ignore[arg-type]
                )

            monkeypatch.setattr(pipeline, "call_provider", _call_with_transport)

            try:
                await run_chat_pipeline(
                    auth_header="Bearer gw_dummy",
                    payload=ChatCompletionRequest(
                        model="openai/gpt-oss-20b",
                        messages=[
                            ChatMessage(
                                role="user",
                                content=(
                                    "What is the standard send-money fee "
                                    "in Kolpona Pay?"
                                ),
                            )
                        ],
                        max_tokens=1,
                    ),
                    request_id=str(uuid.uuid4()),
                    body_bytes=64,
                    settings=Settings(
                        database_url=test_url,
                        usd_to_bdt_rate=rate,
                        groq_api_key="gsk_test_key",
                        max_retries=0,
                    ),
                    session=async_session,
                )
            except GatewayError as exc:
                assert exc.status_code == 402

        sync_check = create_engine(test_url)
        try:
            with Session(sync_check) as s:
                period = s.scalar(
                    select(BudgetPeriod).where(BudgetPeriod.team_id == team_id)
                )
                if period is not None:
                    assert period.spent_bdt <= budget_limit
                team_row = s.get(Team, team_id)
                if team_row is not None:
                    s.delete(team_row)
                    s.commit()
        finally:
            sync_check.dispose()
    finally:
        await async_engine.dispose()
