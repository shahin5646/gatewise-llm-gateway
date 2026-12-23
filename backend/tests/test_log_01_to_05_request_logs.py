"""Tests for T25: request, attempt, and rejection logs with BDT cost, no text."""

import logging
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import ApiKey, App, ProviderAttempt, RequestLog, Team
from app.errors import GatewayError
from app.main import create_app
from app.pipeline import ChatCompletionRequest, ChatMessage, run_chat_pipeline
from app.providers import adapter as provider_adapter
from app.providers.adapter import AttemptRecord, ProviderSpec, call_provider
from app.providers.mock import MockProviderResult


def _ensure_test_db() -> str:
    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    return normalize_database_url(derive_test_database_url(raw_url))


def test_log_02_tables_have_no_prompt_or_reply_text_columns() -> None:
    forbidden = {
        "prompt",
        "reply",
        "content",
        "message",
        "messages",
        "api_key",
        "mapping",
    }
    req_cols = set(RequestLog.__table__.columns.keys())
    att_cols = set(ProviderAttempt.__table__.columns.keys())
    assert forbidden.isdisjoint(req_cols)
    assert forbidden.isdisjoint(att_cols)


@pytest.mark.anyio
async def test_log_03_attempts_recorded_even_when_all_providers_fail() -> None:
    team = Team(
        id=uuid.uuid4(),
        name="t",
        budget_limit_bdt=Decimal("100"),
        allowed_providers=["mock"],
        allowed_models=["mock-model"],
    )
    spec = ProviderSpec(
        provider="mock",
        pinned_model="mock-model",
        endpoint_url="https://mock.internal/v1/chat",
    )
    attempts: list[AttemptRecord] = []

    def _always_503(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "down"})

    with pytest.raises(GatewayError) as exc_info:
        await call_provider(
            "mock-model",
            [{"role": "user", "content": "hi"}],
            team,
            Settings(max_retries=1, provider_timeout_seconds=5.0),
            transport=httpx.MockTransport(_always_503),
            spec_override=spec,
            attempts_out=attempts,
        )
    assert exc_info.value.status_code == 503
    assert len(attempts) == 2
    assert [a.attempt for a in attempts] == [1, 2]
    assert all(a.outcome == "retryable_status" for a in attempts)
    assert all(a.status_code == 503 for a in attempts)


@pytest.mark.integration
@pytest.mark.anyio
async def test_log_01_to_05_every_request_has_row_with_bdt_cost_and_rates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        usd_to_bdt_rate=Decimal("100.00"),
    )
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_name = f"logtest-{uuid.uuid4().hex[:8]}"
    team_id: str | None = None

    req_ok = str(uuid.uuid4())
    req_401 = str(uuid.uuid4())
    req_400 = str(uuid.uuid4())
    req_502 = str(uuid.uuid4())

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
                    json={"team_id": team_id, "name": "log-app"},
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

            # 1. Valid request (200)
            ok_resp = await async_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "Hello"}],
                },
                headers={
                    "Authorization": f"Bearer {raw_key}",
                    "X-Request-ID": req_ok,
                },
            )
            assert ok_resp.status_code == 200

            # 2. Invalid key (401)
            auth_fail = await async_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "Hello"}],
                },
                headers={
                    "Authorization": "Bearer gw_invalid_key",
                    "X-Request-ID": req_401,
                },
            )
            assert auth_fail.status_code == 401

            # 3. Secret detected (400)
            secret_fail = await async_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "My PIN is 0000"}],
                },
                headers={
                    "Authorization": f"Bearer {raw_key}",
                    "X-Request-ID": req_400,
                },
            )
            assert secret_fail.status_code == 400

            # 4. Bad reply (502)
            monkeypatch.setattr(
                provider_adapter,
                "call_mock_provider",
                AsyncMock(
                    return_value=MockProviderResult(
                        model="mock-model",
                        content="Cut off",
                        prompt_tokens=4,
                        completion_tokens=2,
                        finish_reason="length",
                    )
                ),
            )
            bad_reply = await async_client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "Hello"}],
                },
                headers={
                    "Authorization": f"Bearer {raw_key}",
                    "X-Request-ID": req_502,
                },
            )
            assert bad_reply.status_code == 502
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()

    assert team_id is not None
    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            row_ok = session.scalar(
                select(RequestLog).where(RequestLog.request_id == req_ok)
            )
            assert row_ok is not None
            assert row_ok.team_id == uuid.UUID(team_id)
            assert row_ok.app_id == uuid.UUID(app_id)
            assert row_ok.model == "mock-model"
            assert row_ok.prompt_tokens > 0
            assert row_ok.completion_tokens > 0
            assert row_ok.latency_ms >= 0
            assert row_ok.cost_bdt > Decimal("0")
            assert row_ok.input_usd_per_1m == Decimal("1.000000")
            assert row_ok.output_usd_per_1m == Decimal("2.000000")
            assert row_ok.usd_to_bdt_rate == Decimal("100.000000")
            assert row_ok.cache_status == "miss"
            assert row_ok.status_code == 200
            assert row_ok.reject_reason is None

            attempts_ok = list(
                session.scalars(
                    select(ProviderAttempt).where(
                        ProviderAttempt.request_log_id == row_ok.id
                    )
                )
            )
            assert len(attempts_ok) == 1
            assert attempts_ok[0].outcome == "success"

            row_401 = session.scalar(
                select(RequestLog).where(RequestLog.request_id == req_401)
            )
            assert row_401 is not None
            assert row_401.team_id is None
            assert row_401.status_code == 401
            assert row_401.reject_reason == "invalid_key"
            assert row_401.cost_bdt == Decimal("0")

            row_400 = session.scalar(
                select(RequestLog).where(RequestLog.request_id == req_400)
            )
            assert row_400 is not None
            assert row_400.team_id == uuid.UUID(team_id)
            assert row_400.status_code == 400
            assert row_400.reject_reason == "secret_detected"
            assert row_400.cost_bdt == Decimal("0")

            row_502 = session.scalar(
                select(RequestLog).where(RequestLog.request_id == req_502)
            )
            assert row_502 is not None
            assert row_502.status_code == 502
            assert row_502.reject_reason == "bad_reply"
            assert row_502.cost_bdt > Decimal("0")

            team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
            if team is not None:
                session.delete(team)
                session.commit()
    finally:
        engine.dispose()


@pytest.mark.anyio
async def test_log_write_failure_logs_error_and_returns_200(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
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
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(pipeline, "reserve_budget", AsyncMock(return_value=AsyncMock()))
    monkeypatch.setattr(pipeline, "settle_reservation", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline,
        "record_request_log",
        AsyncMock(side_effect=RuntimeError("sensitive-db-msg")),
    )

    req_id = str(uuid.uuid4())
    with caplog.at_level(logging.ERROR):
        resp = await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Hi")],
            ),
            request_id=req_id,
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(add=MagicMock()),
        )

    assert resp.choices[0].message.content == "mock-reply: ok"
    assert req_id in caplog.text
    assert "RuntimeError" in caplog.text
    assert "sensitive-db-msg" not in caplog.text
