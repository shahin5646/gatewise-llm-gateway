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
from app.providers import adapter as provider_adapter
from app.providers.adapter import (
    ProviderSpec,
    call_provider,
    resolve_provider_spec,
    validate_provider_url,
)
from app.providers.mock import MockProviderResult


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


@pytest.mark.anyio
async def test_rte_04_total_timeout_stops_second_attempt() -> None:
    import asyncio

    team = _dummy_team()
    settings = Settings(
        provider_timeout_seconds=0.2,
        provider_total_timeout_seconds=0.12,
        max_retries=1,
    )
    seen = 0

    class _SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            nonlocal seen
            seen += 1
            await asyncio.sleep(0.15)
            return httpx.Response(503, json={"error": "slow_503"})

    attempts: list[provider_adapter.AttemptRecord] = []
    with pytest.raises(GatewayError) as exc_info:
        await call_provider(
            "mock-model",
            [{"role": "user", "content": "hi"}],
            team,
            settings,
            transport=_SlowTransport(),
            spec_override=ProviderSpec(
                provider="mock",
                pinned_model="mock-model",
                endpoint_url="https://slow.internal/v1/chat",
            ),
            attempts_out=attempts,
        )
    assert exc_info.value.status_code == 503
    assert seen == 1
    assert len(attempts) == 1


@pytest.mark.anyio
async def test_rte_03_401_403_404_fail_over_to_other_provider_and_400_never(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    team = _dummy_team()
    settings = Settings(provider_timeout_seconds=5.0, max_retries=1)
    failures_recorded: list[str] = []

    async def _rec_failure(_redis: object, provider: str, **_kwargs: object) -> None:
        failures_recorded.append(provider)

    monkeypatch.setattr(provider_adapter, "record_provider_failure", _rec_failure)

    two_candidates = [
        ProviderSpec(
            provider="openai",
            pinned_model="mock-model",
            endpoint_url="https://p1.internal/v1/chat",
        ),
        ProviderSpec(
            provider="anthropic",
            pinned_model="mock-backup",
            endpoint_url="https://p2.internal/v1/chat",
        ),
    ]

    # 1. 401 on single provider: no same-provider retry, counts toward circuit breaker.
    p1_calls = 0

    def _401_only(_req: httpx.Request) -> httpx.Response:
        nonlocal p1_calls
        p1_calls += 1
        return httpx.Response(401, json={"error": "bad_auth"})

    with pytest.raises(GatewayError) as exc_info:
        await call_provider(
            "mock-model",
            [{"role": "user", "content": "hi"}],
            team,
            settings,
            transport=httpx.MockTransport(_401_only),
            candidates_override=[two_candidates[0]],
        )
    assert exc_info.value.status_code == 503
    assert p1_calls == 1
    assert failures_recorded == ["openai"]

    # 2. 403 on p1 -> fails over to p2, counts toward circuit breaker.
    failures_recorded.clear()

    def _403_then_ok(req: httpx.Request) -> httpx.Response:
        if req.url.host == "p1.internal":
            return httpx.Response(403, json={"error": "forbidden"})
        return httpx.Response(
            200, json={"content": "ok", "prompt_tokens": 2, "completion_tokens": 1}
        )

    res_403 = await call_provider(
        "auto",
        [{"role": "user", "content": "hi"}],
        team,
        settings,
        transport=httpx.MockTransport(_403_then_ok),
        candidates_override=two_candidates,
        allow_model_switch=True,
    )
    assert res_403.result.model == "mock-backup"
    assert failures_recorded == ["openai"]

    # 3. 404 on p1 -> fails over to p2, does NOT count toward circuit breaker.
    failures_recorded.clear()

    def _404_then_ok(req: httpx.Request) -> httpx.Response:
        if req.url.host == "p1.internal":
            return httpx.Response(404, json={"error": "not_found"})
        return httpx.Response(
            200, json={"content": "ok", "prompt_tokens": 2, "completion_tokens": 1}
        )

    res_404 = await call_provider(
        "auto",
        [{"role": "user", "content": "hi"}],
        team,
        settings,
        transport=httpx.MockTransport(_404_then_ok),
        candidates_override=two_candidates,
        allow_model_switch=True,
    )
    assert res_404.result.model == "mock-backup"
    assert failures_recorded == []

    # 4. 400 on p1 -> never fails over.
    seen_400: list[str] = []

    def _400_only(req: httpx.Request) -> httpx.Response:
        seen_400.append(req.url.host)
        return httpx.Response(400, json={"error": "bad_request"})

    with pytest.raises(GatewayError) as exc_400:
        await call_provider(
            "auto",
            [{"role": "user", "content": "hi"}],
            team,
            settings,
            transport=httpx.MockTransport(_400_only),
            candidates_override=two_candidates,
            allow_model_switch=True,
        )
    assert exc_400.value.status_code == 503
    assert seen_400 == ["p1.internal"]


@pytest.mark.anyio
async def test_acc_07_rte_04_unknown_usage_read_timeout_vs_connect_error_settlement(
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

    settled: list[Decimal] = []

    async def _cap_reserve(
        _session: object, _team: object, _req_id: str, est: Decimal
    ) -> AsyncMock:
        return AsyncMock(reserved_bdt=est)

    async def _cap_settle(_session: object, _res: object, billed: Decimal) -> None:
        settled.append(billed)

    monkeypatch.setattr(pipeline, "reserve_budget", _cap_reserve)
    monkeypatch.setattr(pipeline, "settle_reservation", _cap_settle)

    backup_res = MockProviderResult(
        model="mock-backup",
        content="ok",
        prompt_tokens=10,
        completion_tokens=5,
    )
    backup_cost = compute_cost_bdt(10, 5, rate)
    est_single = compute_cost_bdt(
        estimate_input_tokens([{"role": "user", "content": "Hi"}]),
        100,
        rate,
    )

    # 1. ReadTimeout on attempt 1 + backup success -> single_attempt_bdt + backup_cost.
    async def _read_timeout_then_ok(
        *_args: object,
        attempts_out: list[provider_adapter.AttemptRecord] | None = None,
        **_kwargs: object,
    ) -> provider_adapter.ProviderCallResult:
        atts = [
            provider_adapter.AttemptRecord(
                provider="mock",
                model="mock-model",
                attempt=1,
                outcome="timeout",
                may_have_reached_provider=True,
            ),
            provider_adapter.AttemptRecord(
                provider="mock-backup",
                model="mock-backup",
                attempt=2,
                outcome="success",
                status_code=200,
                prompt_tokens=10,
                completion_tokens=5,
            ),
        ]
        if attempts_out is not None:
            attempts_out.extend(atts)
        return provider_adapter.ProviderCallResult(result=backup_res, attempts=atts)

    monkeypatch.setattr(pipeline, "call_provider", _read_timeout_then_ok)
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
    assert settled[-1] == min(est_single * 2, est_single + backup_cost)

    # 2. ConnectError on attempt 1 + backup success -> backup_cost only.
    async def _connect_err_then_ok(
        *_args: object,
        attempts_out: list[provider_adapter.AttemptRecord] | None = None,
        **_kwargs: object,
    ) -> provider_adapter.ProviderCallResult:
        atts = [
            provider_adapter.AttemptRecord(
                provider="mock",
                model="mock-model",
                attempt=1,
                outcome="connection_error",
                may_have_reached_provider=False,
            ),
            provider_adapter.AttemptRecord(
                provider="mock-backup",
                model="mock-backup",
                attempt=2,
                outcome="success",
                status_code=200,
                prompt_tokens=10,
                completion_tokens=5,
            ),
        ]
        if attempts_out is not None:
            attempts_out.extend(atts)
        return provider_adapter.ProviderCallResult(result=backup_res, attempts=atts)

    monkeypatch.setattr(pipeline, "call_provider", _connect_err_then_ok)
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
    assert settled[-1] == backup_cost


@pytest.mark.anyio
async def test_acc_07_rte_04_connect_pool_free_vs_read_write_protocol_billed() -> None:
    req = httpx.Request("POST", "https://p.internal/v1/chat")
    spec = ProviderSpec(
        provider="openai",
        pinned_model="mock-model",
        endpoint_url="https://p.internal/v1/chat",
    )

    for exc, expected_billed in [
        (httpx.ConnectError("refused", request=req), False),
        (httpx.ConnectTimeout("connect_to", request=req), False),
        (httpx.PoolTimeout("pool_to", request=req), False),
        (httpx.ReadTimeout("read_to", request=req), True),
        (httpx.WriteTimeout("write_to", request=req), True),
        (httpx.RemoteProtocolError("proto", request=req), True),
    ]:

        class _ExcTransport(httpx.AsyncBaseTransport):
            def __init__(self, err: Exception) -> None:
                self._err = err

            async def handle_async_request(
                self, request: httpx.Request
            ) -> httpx.Response:
                raise self._err

        async with httpx.AsyncClient(transport=_ExcTransport(exc)) as client:
            _res, rec, _retry = await provider_adapter._execute_http_attempt(
                client,
                spec,
                [{"role": "user", "content": "hi"}],
                1,
                timeout_seconds=1.0,
            )
        assert rec.may_have_reached_provider is expected_billed, type(exc).__name__


@pytest.mark.anyio
async def test_acc_07_rte_04_http_5xx_possibly_billed_vs_4xx_429_free() -> None:
    spec = ProviderSpec(
        provider="openai",
        pinned_model="mock-model",
        endpoint_url="https://p.internal/v1/chat",
    )
    for code, expected_billed in [
        (500, True),
        (502, True),
        (503, True),
        (504, True),
        (400, False),
        (401, False),
        (403, False),
        (404, False),
        (429, False),
    ]:
        transport = httpx.MockTransport(
            lambda _r, sc=code: httpx.Response(sc, json={"error": "err"})
        )
        async with httpx.AsyncClient(transport=transport) as client:
            _res, rec, _retry = await provider_adapter._execute_http_attempt(
                client,
                spec,
                [{"role": "user", "content": "hi"}],
                1,
                timeout_seconds=1.0,
            )
        assert rec.may_have_reached_provider is expected_billed, f"status={code}"


@pytest.mark.anyio
async def test_acc_07_rte_04_unknown_usage_charged_when_backup_reply_rejected_502(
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

    settled: list[Decimal] = []

    async def _cap_reserve(
        _session: object, _team: object, _req_id: str, est: Decimal
    ) -> AsyncMock:
        return AsyncMock(reserved_bdt=est)

    async def _cap_settle(_session: object, _res: object, billed: Decimal) -> None:
        settled.append(billed)

    monkeypatch.setattr(pipeline, "reserve_budget", _cap_reserve)
    monkeypatch.setattr(pipeline, "settle_reservation", _cap_settle)

    bad_backup = MockProviderResult(
        model="mock-backup",
        content="Broken <<PHONE_deadbeef_1>>",
        prompt_tokens=10,
        completion_tokens=5,
    )
    backup_cost = compute_cost_bdt(10, 5, rate)
    est_single = compute_cost_bdt(
        estimate_input_tokens([{"role": "user", "content": "Hi"}]),
        100,
        rate,
    )

    async def _timeout_then_bad_reply(
        *_args: object,
        attempts_out: list[provider_adapter.AttemptRecord] | None = None,
        **_kwargs: object,
    ) -> provider_adapter.ProviderCallResult:
        atts = [
            provider_adapter.AttemptRecord(
                provider="mock",
                model="mock-model",
                attempt=1,
                outcome="timeout",
                may_have_reached_provider=True,
            ),
            provider_adapter.AttemptRecord(
                provider="mock-backup",
                model="mock-backup",
                attempt=2,
                outcome="success",
                status_code=200,
                prompt_tokens=10,
                completion_tokens=5,
            ),
        ]
        if attempts_out is not None:
            attempts_out.extend(atts)
        return provider_adapter.ProviderCallResult(result=bad_backup, attempts=atts)

    monkeypatch.setattr(pipeline, "call_provider", _timeout_then_bad_reply)
    with pytest.raises(GatewayError) as exc_info:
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
    assert exc_info.value.status_code == 502
    assert settled[-1] == min(est_single * 2, est_single + backup_cost)


@pytest.mark.anyio
async def test_rte_04_wall_clock_total_timeout_cancels_trickling_response() -> None:
    import asyncio
    import time

    team = _dummy_team()
    settings = Settings(
        provider_timeout_seconds=5.0,
        provider_total_timeout_seconds=0.12,
        max_retries=1,
    )

    class _TricklingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            for _ in range(10):
                await asyncio.sleep(0.04)
            return httpx.Response(
                200,
                json={
                    "content": "too_late",
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                },
            )

    attempts: list[provider_adapter.AttemptRecord] = []
    t0 = time.monotonic()
    with pytest.raises(GatewayError) as exc_info:
        await call_provider(
            "mock-model",
            [{"role": "user", "content": "hi"}],
            team,
            settings,
            transport=_TricklingTransport(),
            spec_override=ProviderSpec(
                provider="openai",
                pinned_model="mock-model",
                endpoint_url="https://trickle.internal/v1/chat",
            ),
            attempts_out=attempts,
        )
    elapsed = time.monotonic() - t0
    assert exc_info.value.status_code == 503
    assert elapsed < 0.35
    assert len(attempts) == 1
    assert attempts[0].outcome == "timeout"
    assert attempts[0].may_have_reached_provider is True


@pytest.mark.anyio
async def test_rte_04_trickle_primary_cancels_and_backup_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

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

    settled: list[Decimal] = []

    async def _cap_reserve(
        _session: object, _team: object, _req_id: str, est: Decimal
    ) -> AsyncMock:
        return AsyncMock(reserved_bdt=est)

    async def _cap_settle(_session: object, _res: object, billed: Decimal) -> None:
        settled.append(billed)

    monkeypatch.setattr(pipeline, "reserve_budget", _cap_reserve)
    monkeypatch.setattr(pipeline, "settle_reservation", _cap_settle)

    class _TricklePrimaryThenBackup(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            if request.url.host == "p1.internal":
                for _ in range(6):
                    await asyncio.sleep(0.04)
                return httpx.Response(
                    200,
                    json={
                        "content": "slow",
                        "prompt_tokens": 1,
                        "completion_tokens": 1,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "content": "backup-ok",
                    "prompt_tokens": 10,
                    "completion_tokens": 5,
                },
            )

    candidates = [
        ProviderSpec(
            provider="openai",
            pinned_model="mock-model",
            endpoint_url="https://p1.internal/v1/chat",
        ),
        ProviderSpec(
            provider="anthropic",
            pinned_model="mock-backup",
            endpoint_url="https://p2.internal/v1/chat",
        ),
    ]
    transport = _TricklePrimaryThenBackup()
    orig_call_provider = provider_adapter.call_provider

    async def _call_with_transport(
        requested_model: str,
        messages: list[dict[str, str]],
        team: Team,
        settings: Settings,
        **kwargs: object,
    ) -> provider_adapter.ProviderCallResult:
        return await orig_call_provider(
            requested_model,
            messages,
            team,
            settings,
            transport=transport,
            candidates_override=candidates,
            attempts_out=kwargs.get("attempts_out"),  # type: ignore[arg-type]
            allow_model_switch=bool(kwargs.get("allow_model_switch", False)),
        )

    monkeypatch.setattr(pipeline, "call_provider", _call_with_transport)

    resp = await run_chat_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            messages=[ChatMessage(role="user", content="Hi")],
            max_tokens=100,
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(
            usd_to_bdt_rate=rate,
            provider_timeout_seconds=0.10,
            provider_total_timeout_seconds=0.40,
            max_retries=1,
        ),
        session=AsyncMock(add=MagicMock()),
    )
    backup_cost = compute_cost_bdt(10, 5, rate)
    est_single = compute_cost_bdt(
        estimate_input_tokens([{"role": "user", "content": "Hi"}]),
        100,
        rate,
    )
    assert resp.model == "mock-backup"
    assert resp.choices[0].message.content == "backup-ok"
    assert settled[-1] == min(est_single * 2, est_single + backup_cost)
