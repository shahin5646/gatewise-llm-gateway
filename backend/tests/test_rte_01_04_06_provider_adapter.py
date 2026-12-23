"""Tests for T22 provider adapter: TLS, allowlists, pinned models, retry & timeout."""

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.budget import compute_cost_bdt, estimate_input_tokens
from app.config import Settings
from app.db.models import ApiKey, App, Team
from app.errors import GatewayError
from app.main import create_app
from app.pipeline import ChatCompletionRequest, ChatMessage, run_chat_pipeline
from app.providers.adapter import (
    ProviderSpec,
    call_provider,
    resolve_provider_spec,
    validate_provider_url,
)


def _dummy_team(
    *,
    allowed_providers: list[str] | None = None,
    allowed_models: list[str] | None = None,
) -> Team:
    return Team(
        id=uuid.uuid4(),
        name="t",
        budget_limit_bdt=Decimal("100.000000"),
        allowed_providers=(
            ["mock"] if allowed_providers is None else allowed_providers
        ),
        allowed_models=(["mock-model"] if allowed_models is None else allowed_models),
    )


def test_rte_01_admin_requires_valid_non_empty_allowlists() -> None:
    admin_token = "test-admin-secret"
    app = create_app(Settings(admin_token=admin_token))
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {admin_token}"}

    bad_payloads: list[dict[str, object]] = [
        {"name": "t1", "budget_limit_bdt": "100"},
        {
            "name": "t2",
            "budget_limit_bdt": "100",
            "allowed_providers": [],
            "allowed_models": ["mock-model"],
        },
        {
            "name": "t3",
            "budget_limit_bdt": "100",
            "allowed_providers": ["mock"],
            "allowed_models": [],
        },
        {
            "name": "t4",
            "budget_limit_bdt": "100",
            "allowed_providers": ["unknown-provider"],
            "allowed_models": ["mock-model"],
        },
        {
            "name": "t5",
            "budget_limit_bdt": "100",
            "allowed_providers": ["mock"],
            "allowed_models": ["unpinned-latest"],
        },
    ]
    for payload in bad_payloads:
        resp = client.post("/admin/teams", json=payload, headers=headers)
        assert resp.status_code == 400
        assert resp.json()["code"] == "invalid_request"


@pytest.mark.anyio
async def test_rte_01_06_disallowed_model_or_provider_rejected_at_zero_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mismatch_team = _dummy_team(
        allowed_providers=["openai"],
        allowed_models=["mock-model"],
    )
    for requested in ("mock-model", "auto", "gpt-4o"):
        with pytest.raises(GatewayError) as exc_info:
            resolve_provider_spec(requested, mismatch_team)
        assert exc_info.value.status_code == 400
        assert exc_info.value.code == "model_not_allowed"

    dummy_auth = AuthenticatedApp(
        team=_dummy_team(),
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
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(return_value=AsyncMock(reserved_bdt=Decimal("0.050000"))),
    )
    settled: list[Decimal] = []

    async def _capture_settle(_session: object, _res: object, billed: Decimal) -> None:
        settled.append(billed)

    monkeypatch.setattr(pipeline, "settle_reservation", _capture_settle)

    with pytest.raises(GatewayError) as exc_info:
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="gpt-4o",
                messages=[ChatMessage(role="user", content="Hi")],
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(add=MagicMock()),
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "model_not_allowed"
    assert settled == [Decimal("0")]


def test_acc_04_tls_requires_https_for_remote_endpoints() -> None:
    with pytest.raises(GatewayError) as exc_info:
        validate_provider_url("http://api.example.com/v1/chat")
    assert exc_info.value.status_code == 503
    assert exc_info.value.code == "providers_unavailable"

    assert (
        validate_provider_url("https://api.example.com/v1/chat")
        == "https://api.example.com/v1/chat"
    )
    assert (
        validate_provider_url("http://127.0.0.1:11434/v1/chat")
        == "http://127.0.0.1:11434/v1/chat"
    )


@pytest.mark.anyio
async def test_rte_04_retries_capped_and_only_for_transient_failures() -> None:
    team = _dummy_team()
    settings = Settings(provider_timeout_seconds=5.0, max_retries=1)
    spec = ProviderSpec(
        provider="mock",
        pinned_model="mock-model",
        endpoint_url="https://mock.internal/v1/chat",
    )
    messages = [{"role": "user", "content": "hi"}]

    # 1. Timeout then 200 -> 2 attempts, succeeds
    calls_timeout = 0

    def _timeout_then_ok(request: httpx.Request) -> httpx.Response:
        nonlocal calls_timeout
        calls_timeout += 1
        if calls_timeout == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(
            200,
            json={"content": "ok", "prompt_tokens": 2, "completion_tokens": 1},
        )

    res_timeout = await call_provider(
        "mock-model",
        messages,
        team,
        settings,
        transport=httpx.MockTransport(_timeout_then_ok),
        spec_override=spec,
    )
    assert len(res_timeout.attempts) == 2
    assert res_timeout.attempts[0].outcome == "timeout"
    assert res_timeout.attempts[1].outcome == "success"

    # 2. 429 then 200 -> 2 attempts, succeeds
    calls_429 = 0

    def _429_then_ok(_request: httpx.Request) -> httpx.Response:
        nonlocal calls_429
        calls_429 += 1
        if calls_429 == 1:
            return httpx.Response(429, json={"error": "rate_limited"})
        return httpx.Response(
            200,
            json={"content": "ok", "prompt_tokens": 2, "completion_tokens": 1},
        )

    res_429 = await call_provider(
        "mock-model",
        messages,
        team,
        settings,
        transport=httpx.MockTransport(_429_then_ok),
        spec_override=spec,
    )
    assert len(res_429.attempts) == 2
    assert res_429.attempts[0].status_code == 429

    # 3. Connection error twice -> capped at 2 attempts, raises 503
    calls_conn = 0

    def _conn_error(request: httpx.Request) -> httpx.Response:
        nonlocal calls_conn
        calls_conn += 1
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(GatewayError) as exc_conn:
        await call_provider(
            "mock-model",
            messages,
            team,
            settings,
            transport=httpx.MockTransport(_conn_error),
            spec_override=spec,
        )
    assert exc_conn.value.status_code == 503
    assert calls_conn == 2

    # 4. 5xx three times -> capped at 2 attempts, raises 503
    calls_5xx = 0

    def _always_503(_request: httpx.Request) -> httpx.Response:
        nonlocal calls_5xx
        calls_5xx += 1
        return httpx.Response(503, json={"error": "down"})

    with pytest.raises(GatewayError):
        await call_provider(
            "mock-model",
            messages,
            team,
            settings,
            transport=httpx.MockTransport(_always_503),
            spec_override=spec,
        )
    assert calls_5xx == 2

    # 5. Non-retryable 4xx (400, 401, 403, 404) -> 1 attempt only, NO retry
    for status in (400, 401, 403, 404):
        calls_4xx = 0

        def _non_retryable(
            _request: httpx.Request, code: int = status
        ) -> httpx.Response:
            nonlocal calls_4xx
            calls_4xx += 1
            return httpx.Response(code, json={"error": "bad"})

        with pytest.raises(GatewayError) as exc_4xx:
            await call_provider(
                "mock-model",
                messages,
                team,
                settings,
                transport=httpx.MockTransport(_non_retryable),
                spec_override=spec,
            )
        assert exc_4xx.value.status_code == 503
        assert calls_4xx == 1


@pytest.mark.anyio
async def test_acc_07_rte_04_budget_reservation_includes_all_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rate = Decimal("100.00")
    dummy_auth = AuthenticatedApp(
        team=_dummy_team(),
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

    reserved_amounts: list[Decimal] = []

    async def _capture_reserve(
        _session: object, _team: object, _req_id: str, est: Decimal
    ) -> AsyncMock:
        reserved_amounts.append(est)
        return AsyncMock(reserved_bdt=est)

    monkeypatch.setattr(pipeline, "reserve_budget", _capture_reserve)
    monkeypatch.setattr(pipeline, "settle_reservation", AsyncMock(return_value=None))

    await run_chat_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            messages=[ChatMessage(role="user", content="Hi")],
            max_tokens=100,
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=rate, max_retries=1),
        session=AsyncMock(add=MagicMock()),
    )

    expected_single = compute_cost_bdt(
        estimate_input_tokens([{"role": "user", "content": "Hi"}]),
        100,
        rate,
    )
    assert reserved_amounts == [expected_single * 2]
