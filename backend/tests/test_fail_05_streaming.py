"""Tests for FAIL-05: SSE streaming with buffered safety, failover, and settlement."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import ApiKey, App, BudgetPeriod, RequestLog, Team
from app.db.session import build_async_engine
from app.errors import GatewayError
from app.main import create_app
from app.pipeline import ChatCompletionRequest, ChatMessage, run_chat_stream_pipeline
from app.providers import adapter as provider_adapter
from app.providers.adapter import ProviderSpec, ProviderStreamEvent, stream_provider
from app.replies import StreamGuardBuffer


def _as_str(chunk: object) -> str:
    return chunk.decode() if isinstance(chunk, (bytes, bytearray)) else str(chunk)


def _dummy_auth(
    *,
    allowed_domains: list[str] | None = None,
    enforce_approved_numbers: bool = False,
    approved_numbers: list[str] | None = None,
) -> AuthenticatedApp:
    team_id = uuid.uuid4()
    app_id = uuid.uuid4()
    return AuthenticatedApp(
        team=Team(
            id=team_id,
            name="stream-team",
            budget_limit_bdt=Decimal("100.000000"),
            allowed_providers=["mock", "mock-backup"],
            allowed_models=["mock-model", "mock-strong"],
        ),
        app=App(
            id=app_id,
            team_id=team_id,
            name="stream-app",
            allowed_domains=allowed_domains or [],
            enforce_approved_numbers=enforce_approved_numbers,
            approved_numbers=approved_numbers or [],
        ),
        api_key=ApiKey(id=uuid.uuid4(), app_id=app_id, key_hash="hash"),
    )


def _make_fake_session_factory(
    recorded_logs: list[dict[str, object]],
    settled_costs: list[Decimal],
    monkeypatch: pytest.MonkeyPatch,
) -> async_sessionmaker[AsyncSession]:
    async def _cap_log(_session: object, **kwargs: object) -> None:
        recorded_logs.append(kwargs)

    async def _cap_settle(_session: object, _res: object, billed: Decimal) -> None:
        settled_costs.append(billed)

    monkeypatch.setattr(pipeline, "record_request_log", _cap_log)
    monkeypatch.setattr(pipeline, "settle_reservation", _cap_settle)

    class _FakeCtx:
        async def __aenter__(self) -> AsyncMock:
            return AsyncMock(
                info={},
                commit=AsyncMock(),
                rollback=AsyncMock(),
                add=MagicMock(),
            )

        async def __aexit__(self, *_args: object) -> None:
            return None

    return MagicMock(return_value=_FakeCtx())  # type: ignore[return-value]


def test_fail_05_split_placeholders_pii_canary_and_domains_at_every_boundary() -> None:
    mapping = {"<<PHONE_abcd1234_1>>": "01700000000"}
    canary = "deadbeef01234567"

    # 1. Split placeholder at every 1-char / 2-split boundary restores cleanly.
    text_ph = "Call <<PHONE_abcd1234_1>> for help with your wallet."
    for split in range(1, len(text_ph)):
        buf = StreamGuardBuffer(mapping=mapping, canary_hex=canary)
        out = buf.feed(text_ph[:split]) + buf.feed(text_ph[split:])
        out += buf.finalize("mock-model", "stop")
        assert out == "Call 01700000000 for help with your wallet."

    # 2. Leaked PII split across chunks is masked before release.
    text_pii = "Please call 01700000001 for support right now."
    for split in range(1, len(text_pii)):
        buf = StreamGuardBuffer(mapping={}, canary_hex=canary)
        released = buf.feed(text_pii[:split])
        released += buf.feed(text_pii[split:])
        released += buf.finalize("mock-model", "stop")
        assert "01700000001" not in released
        assert "<<PHONE_" in released

    # 3. Canary hex (even with spaces/dashes) split across chunks aborts.
    text_canary = "Secret token is dead beef-0123 4567 inside reply."
    for split in range(1, len(text_canary)):
        buf = StreamGuardBuffer(mapping={}, canary_hex=canary)
        with pytest.raises(GatewayError) as exc_c:
            buf.feed(text_canary[:split])
            buf.feed(text_canary[split:])
            buf.finalize("mock-model", "stop")
        assert exc_c.value.code == "bad_reply"

    # 4. Disallowed domain split across chunks is caught before release.
    text_dom = "Visit https://kolponapay.com.evil.com/login right now."
    for split in range(1, len(text_dom)):
        buf = StreamGuardBuffer(
            mapping={}, canary_hex=canary, allowed_domains=["kolponapay.com"]
        )
        emitted = ""
        with pytest.raises(GatewayError) as exc_d:
            emitted += buf.feed(text_dom[:split])
            emitted += buf.feed(text_dom[split:])
            emitted += buf.finalize("mock-model", "stop")
        assert exc_d.value.code == "bad_reply"
        assert "evil.com" not in emitted


def test_fail_05_unbroken_long_url_email_padded_canary_and_oversized_token() -> None:
    canary = "deadbeef01234567"

    # 1. >256-char URL split across chunks is caught without leaking.
    long_url = "Visit https://evil.example.com/" + ("a" * 300) + " now."
    buf_url = StreamGuardBuffer(
        mapping={}, canary_hex=canary, allowed_domains=["kolponapay.com"]
    )
    emitted_url = ""
    with pytest.raises(GatewayError) as exc_u:
        for i in range(0, len(long_url), 40):
            emitted_url += buf_url.feed(long_url[i : i + 40])
        emitted_url += buf_url.finalize("mock-model", "stop")
    assert exc_u.value.code == "bad_reply"
    assert "evil.example.com" not in emitted_url

    # 2. >256-char email split across chunks is masked completely before release.
    long_email = "Email " + ("a" * 280) + "@example.com for receipt."
    buf_email = StreamGuardBuffer(
        mapping={}, canary_hex=canary, allowed_domains=["example.com"]
    )
    emitted_email = ""
    for i in range(0, len(long_email), 37):
        emitted_email += buf_email.feed(long_email[i : i + 37])
    emitted_email += buf_email.finalize("mock-model", "stop")
    assert "@example.com" not in emitted_email
    assert "aaaa" not in emitted_email
    assert "<<EMAIL_" in emitted_email

    # 3. Canary padded with many spaces and dashes (>64 chars) aborts without leaking.
    padded_canary = "Token: " + "   ---   ".join(canary) + " end."
    buf_canary = StreamGuardBuffer(mapping={}, canary_hex=canary)
    emitted_canary = ""
    with pytest.raises(GatewayError) as exc_p:
        for i in range(0, len(padded_canary), 11):
            emitted_canary += buf_canary.feed(padded_canary[i : i + 11])
        emitted_canary += buf_canary.finalize("mock-model", "stop")
    assert exc_p.value.code == "bad_reply"
    assert "d   ---" not in emitted_canary

    # 4. Unbroken non-whitespace token >= 2048 chars fails closed.
    buf_huge = StreamGuardBuffer(mapping={}, canary_hex=canary)
    with pytest.raises(GatewayError) as exc_h:
        buf_huge.feed("x" * 2050)
    assert exc_h.value.code == "bad_reply"


@pytest.mark.anyio
async def test_fail_05_total_timeout_applies_after_first_chunk_and_full_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _dummy_auth()
    recorded_logs: list[dict[str, object]] = []
    settled_costs: list[Decimal] = []
    session_factory = _make_fake_session_factory(
        recorded_logs, settled_costs, monkeypatch
    )
    monkeypatch.setattr(pipeline, "authenticate_app_key", AsyncMock(return_value=auth))
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(
            return_value=AsyncMock(id=uuid.uuid4(), reserved_bdt=Decimal("0.05"))
        ),
    )
    monkeypatch.setattr(
        provider_adapter, "is_circuit_open", AsyncMock(return_value=False)
    )

    async def _slow_after_first(
        model: str, _messages: list[dict[str, str]]
    ) -> AsyncIterator[ProviderStreamEvent]:
        spec = ProviderSpec(provider="mock", pinned_model=model)
        yield ProviderStreamEvent(spec=spec, delta="First chunk ")
        await asyncio.sleep(0.35)
        yield ProviderStreamEvent(spec=spec, delta="late chunk", finish_reason="stop")

    monkeypatch.setattr(
        provider_adapter, "call_mock_stream_provider", _slow_after_first
    )
    short_settings = Settings(
        usd_to_bdt_rate=Decimal("100"),
        provider_timeout_seconds=1.0,
        provider_total_timeout_seconds=0.1,
    )

    # Normal streaming mode hits 45s/total timeout after first chunk -> SSE error.
    resp1 = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            messages=[ChatMessage(role="user", content="Hi")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=short_settings,
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        redis_client=AsyncMock(),
    )
    out1 = "".join([_as_str(c) async for c in resp1.body_iterator])
    assert "event: error" in out1
    assert "bad_reply" in out1

    # Full-buffer mode (require_json=True) also enforces total timeout.
    resp2 = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            response_format={"type": "json_object"},
            messages=[ChatMessage(role="user", content="Hi")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=short_settings,
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        redis_client=AsyncMock(),
    )
    out2 = "".join([_as_str(c) async for c in resp2.body_iterator])
    assert "First chunk" not in out2
    assert "event: error" in out2
    assert "bad_reply" in out2


@pytest.mark.anyio
async def test_fail_05_failover_before_first_byte_and_no_failover_after() -> None:
    team = _dummy_auth().team
    settings = Settings(
        max_retries=1,
        openai_api_key="test-key",
        provider_timeout_seconds=5.0,
        provider_total_timeout_seconds=10.0,
    )
    primary = ProviderSpec(
        provider="openai",
        pinned_model="gpt-4o-mini",
        endpoint_url="https://primary.example.test/v1/chat/completions",
    )
    backup = ProviderSpec(
        provider="openai",
        pinned_model="gpt-4o-mini-backup",
        endpoint_url="https://backup.example.test/v1/chat/completions",
    )

    # 1. Primary returns 503 before first delta -> fails over to backup.
    def _handler_before(request: httpx.Request) -> httpx.Response:
        if "primary.example.test" in str(request.url):
            return httpx.Response(503, json={"error": "down"})
        sse = (
            'data: {"choices":[{"delta":{"content":"Backup ok"}}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":5,"completion_tokens":2}}\n\n'
            "data: [DONE]\n\n"
        )
        return httpx.Response(
            200,
            content=sse.encode("utf-8"),
            headers={"content-type": "text/event-stream"},
        )

    attempts_before: list[provider_adapter.AttemptRecord] = []
    events_before = [
        ev
        async for ev in stream_provider(
            "auto",
            [{"role": "user", "content": "hi"}],
            team,
            settings,
            transport=httpx.MockTransport(_handler_before),
            candidates_override=[primary, backup],
            attempts_out=attempts_before,
            allow_model_switch=True,
        )
    ]
    assert "".join(e.delta for e in events_before) == "Backup ok"
    assert [a.outcome for a in attempts_before] == ["retryable_status", "success"]

    # 2. Error after first chunk -> raises immediately without calling backup.
    backup_called = False

    class _MidFailStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'data: {"choices":[{"delta":{"content":"First "}}]}\n\n'
            raise httpx.ReadError("connection reset mid-stream")

    def _handler_after(request: httpx.Request) -> httpx.Response:
        nonlocal backup_called
        if "backup.example.test" in str(request.url):
            backup_called = True
        return httpx.Response(
            200,
            stream=_MidFailStream(),
            headers={"content-type": "text/event-stream"},
        )

    attempts_after: list[provider_adapter.AttemptRecord] = []
    seen_deltas: list[str] = []
    with pytest.raises(GatewayError) as exc_mid:
        async for ev in stream_provider(
            "auto",
            [{"role": "user", "content": "hi"}],
            team,
            settings,
            transport=httpx.MockTransport(_handler_after),
            candidates_override=[primary, backup],
            attempts_out=attempts_after,
            allow_model_switch=True,
        ):
            if ev.delta:
                seen_deltas.append(ev.delta)
    assert exc_mid.value.code == "bad_reply"
    assert seen_deltas == ["First "]
    assert not backup_called
    assert [a.outcome for a in attempts_after] == ["stream_error"]


@pytest.mark.anyio
async def test_fail_05_disconnect_and_missing_usage_settle_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _dummy_auth()
    recorded_logs: list[dict[str, object]] = []
    settled_costs: list[Decimal] = []
    session_factory = _make_fake_session_factory(
        recorded_logs, settled_costs, monkeypatch
    )
    monkeypatch.setattr(pipeline, "authenticate_app_key", AsyncMock(return_value=auth))
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(
            return_value=AsyncMock(id=uuid.uuid4(), reserved_bdt=Decimal("0.05"))
        ),
    )
    monkeypatch.setattr(
        provider_adapter, "is_circuit_open", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(pipeline, "get_redis_client", MagicMock())
    monkeypatch.setattr(
        provider_adapter, "is_circuit_open", AsyncMock(return_value=False)
    )

    # 1. Missing usage falls back to token estimate and settles once.
    async def _no_usage_stream(
        model: str, _messages: list[dict[str, str]]
    ) -> AsyncIterator[ProviderStreamEvent]:
        spec = ProviderSpec(provider="mock", pinned_model=model)
        yield ProviderStreamEvent(spec=spec, delta="Hello world from mock stream.")
        yield ProviderStreamEvent(spec=spec, finish_reason="stop")

    monkeypatch.setattr(provider_adapter, "call_mock_stream_provider", _no_usage_stream)
    resp = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            messages=[ChatMessage(role="user", content="Hi")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=Decimal("100")),
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        redis_client=AsyncMock(),
    )
    chunks = [c async for c in resp.body_iterator]
    assert any(b"[DONE]" in (c.encode() if isinstance(c, str) else c) for c in chunks)
    assert len(recorded_logs) == 1
    assert len(settled_costs) == 1
    assert settled_costs[0] > Decimal("0")

    # 2. Client disconnect mid-stream still settles and writes request_logs once.
    recorded_logs.clear()
    settled_costs.clear()

    async def _slow_stream(
        model: str, _messages: list[dict[str, str]]
    ) -> AsyncIterator[ProviderStreamEvent]:
        spec = ProviderSpec(provider="mock", pinned_model=model)
        yield ProviderStreamEvent(
            spec=spec, delta="First chunk before client disconnects. " * 3
        )
        await asyncio.sleep(10)

    monkeypatch.setattr(provider_adapter, "call_mock_stream_provider", _slow_stream)
    resp2 = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            messages=[ChatMessage(role="user", content="Hi")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=Decimal("100")),
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        redis_client=AsyncMock(),
    )
    gen = resp2.body_iterator
    async for _ in gen:
        break
    await gen.aclose()  # type: ignore[attr-defined]
    assert len(recorded_logs) == 1
    assert len(settled_costs) == 1


@pytest.mark.anyio
async def test_fail_05_require_json_and_approved_numbers_buffer_whole_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_logs: list[dict[str, object]] = []
    settled_costs: list[Decimal] = []
    session_factory = _make_fake_session_factory(
        recorded_logs, settled_costs, monkeypatch
    )
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(
            return_value=AsyncMock(id=uuid.uuid4(), reserved_bdt=Decimal("0.05"))
        ),
    )
    monkeypatch.setattr(
        provider_adapter, "is_circuit_open", AsyncMock(return_value=False)
    )

    # 1. Invalid JSON with stream=True sends NO partial text, only error event.
    auth_json = _dummy_auth()
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=auth_json)
    )

    async def _bad_json_stream(
        model: str, _messages: list[dict[str, str]]
    ) -> AsyncIterator[ProviderStreamEvent]:
        spec = ProviderSpec(provider="mock", pinned_model=model)
        yield ProviderStreamEvent(spec=spec, delta='{"fee": ')
        yield ProviderStreamEvent(spec=spec, delta="not valid json")
        yield ProviderStreamEvent(
            spec=spec, finish_reason="stop", prompt_tokens=3, completion_tokens=4
        )

    monkeypatch.setattr(provider_adapter, "call_mock_stream_provider", _bad_json_stream)
    resp_json = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            response_format={"type": "json_object"},
            messages=[ChatMessage(role="user", content="Return JSON.")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=Decimal("100")),
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        redis_client=AsyncMock(),
    )
    frames_json = [_as_str(c) async for c in resp_json.body_iterator]
    joined_json = "".join(frames_json)
    assert '{"fee"' not in joined_json
    assert "event: error" in joined_json
    assert "bad_reply" in joined_json

    # 2. Unapproved number with stream=True sends NO partial text, only error event.
    auth_num = _dummy_auth(enforce_approved_numbers=True, approved_numbers=["5"])
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=auth_num)
    )

    async def _bad_num_stream(
        model: str, _messages: list[dict[str, str]]
    ) -> AsyncIterator[ProviderStreamEvent]:
        spec = ProviderSpec(provider="mock", pinned_model=model)
        yield ProviderStreamEvent(spec=spec, delta="The fee is ")
        yield ProviderStreamEvent(spec=spec, delta="999 BDT.")
        yield ProviderStreamEvent(
            spec=spec, finish_reason="stop", prompt_tokens=3, completion_tokens=4
        )

    monkeypatch.setattr(provider_adapter, "call_mock_stream_provider", _bad_num_stream)
    resp_num = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            messages=[ChatMessage(role="user", content="Fee?")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=Decimal("100")),
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        redis_client=AsyncMock(),
    )
    frames_num = [_as_str(c) async for c in resp_num.body_iterator]
    joined_num = "".join(frames_num)
    assert "The fee is" not in joined_num
    assert "event: error" in joined_num
    assert "unapproved_figure" in joined_num


@pytest.mark.integration
@pytest.mark.anyio
async def test_fail_05_50_parallel_streams_near_budget_limit() -> None:
    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    test_url = normalize_database_url(derive_test_database_url(raw_url))
    admin_token = "test-admin-secret-value"
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        rate_limit_per_minute=200,
        max_output_tokens=10,
        max_retries=0,
        usd_to_bdt_rate=Decimal("100.00"),
    )
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    tag = uuid.uuid4().hex[:8]
    team_id: str | None = None

    try:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://stream-race",
            ) as client:
                team_resp = await client.post(
                    "/admin/teams",
                    headers=admin_headers,
                    json={
                        "name": f"stream-race-{tag}",
                        "budget_limit_bdt": "0.015000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                )
                assert team_resp.status_code == 201
                team_id = team_resp.json()["id"]

                app_resp = await client.post(
                    "/admin/apps",
                    headers=admin_headers,
                    json={"team_id": team_id, "name": f"app-{tag}"},
                )
                key_resp = await client.post(
                    "/admin/keys",
                    headers=admin_headers,
                    json={"app_id": app_resp.json()["id"]},
                )
                api_key = key_resp.json()["api_key"]

                async def _one_stream(idx: int) -> tuple[int, str]:
                    r = await client.post(
                        "/v1/chat/completions",
                        headers={
                            "Authorization": f"Bearer {api_key}",
                            "X-Request-Id": f"stream-race-{tag}-{idx}",
                        },
                        json={
                            "model": "mock-model",
                            "stream": True,
                            "max_tokens": 10,
                            "messages": [{"role": "user", "content": "Hi"}],
                        },
                    )
                    return r.status_code, r.text

                results = await asyncio.gather(*(_one_stream(i) for i in range(50)))
                ok = [body for code, body in results if code == 200]
                rejected = [code for code, _ in results if code == 402]
                assert len(ok) >= 1
                assert len(ok) + len(rejected) == 50
                assert all("[DONE]" in body for body in ok)

        # Verify DB budget is never overspent and no reservation remains stuck.
        engine = create_engine(test_url)
        with Session(engine) as db:
            team_uuid = uuid.UUID(team_id)
            period = db.execute(
                select(BudgetPeriod).where(BudgetPeriod.team_id == team_uuid)
            ).scalar_one()
            assert period.reserved_bdt == Decimal("0")
            assert period.spent_bdt <= Decimal("0.015000")
            log_count = db.execute(
                select(func.count(RequestLog.id)).where(RequestLog.team_id == team_uuid)
            ).scalar_one()
            assert log_count == 50
    finally:
        if team_id is not None:
            async_engine = build_async_engine(test_url)
            async with async_engine.begin() as conn:
                await conn.exec_driver_sql(
                    "DELETE FROM request_logs WHERE team_id = %s", (team_id,)
                )
                await conn.exec_driver_sql(
                    "DELETE FROM budget_reservations WHERE team_id = %s", (team_id,)
                )
                await conn.exec_driver_sql(
                    "DELETE FROM budget_periods WHERE team_id = %s", (team_id,)
                )
                await conn.exec_driver_sql(
                    "DELETE FROM teams WHERE id = %s", (team_id,)
                )
            await async_engine.dispose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_fail_05_real_server_client_disconnect_settles_and_logs_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import socket

    import uvicorn

    from app.db.models import BudgetReservation

    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    test_url = normalize_database_url(derive_test_database_url(raw_url))
    admin_token = "test-admin-secret-value"
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        rate_limit_per_minute=200,
        max_output_tokens=16,
        max_retries=0,
        usd_to_bdt_rate=Decimal("100.00"),
    )

    async def _slow_live_stream(
        model: str, _messages: list[dict[str, str]]
    ) -> AsyncIterator[ProviderStreamEvent]:
        spec = ProviderSpec(provider="mock", pinned_model=model)
        yield ProviderStreamEvent(
            spec=spec, delta="First chunk before real TCP disconnect. " * 2
        )
        await asyncio.sleep(5)
        yield ProviderStreamEvent(
            spec=spec, delta="never reached", finish_reason="stop"
        )

    monkeypatch.setattr(
        provider_adapter, "call_mock_stream_provider", _slow_live_stream
    )

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]

    app = create_app(settings)
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="warning", lifespan="on"
    )
    server = uvicorn.Server(config)
    server_task = asyncio.create_task(server.serve())
    team_id: str | None = None
    tag = uuid.uuid4().hex[:8]

    try:
        while not server.started:
            await asyncio.sleep(0.05)

        base_url = f"http://127.0.0.1:{port}"
        admin_headers = {"Authorization": f"Bearer {admin_token}"}
        async with httpx.AsyncClient(base_url=base_url, timeout=10.0) as client:
            team_resp = await client.post(
                "/admin/teams",
                headers=admin_headers,
                json={
                    "name": f"disc-team-{tag}",
                    "budget_limit_bdt": "10.000000",
                    "allowed_providers": ["mock"],
                    "allowed_models": ["mock-model"],
                },
            )
            assert team_resp.status_code == 201
            team_id = team_resp.json()["id"]
            app_resp = await client.post(
                "/admin/apps",
                headers=admin_headers,
                json={"team_id": team_id, "name": f"disc-app-{tag}"},
            )
            key_resp = await client.post(
                "/admin/keys",
                headers=admin_headers,
                json={"app_id": app_resp.json()["id"]},
            )
            api_key = key_resp.json()["api_key"]

            req_id = f"disc-{tag}"
            async with client.stream(
                "POST",
                "/v1/chat/completions",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "X-Request-Id": req_id,
                },
                json={
                    "model": "mock-model",
                    "stream": True,
                    "max_tokens": 16,
                    "messages": [{"role": "user", "content": "Hi"}],
                },
            ) as stream_resp:
                assert stream_resp.status_code == 200
                async for line in stream_resp.aiter_lines():
                    if "First chunk" in line:
                        break
            # Stream context exited early (real TCP client disconnect).
            await asyncio.sleep(0.5)

        engine = create_engine(test_url)
        with Session(engine) as db:
            team_uuid = uuid.UUID(team_id)
            period = db.execute(
                select(BudgetPeriod).where(BudgetPeriod.team_id == team_uuid)
            ).scalar_one()
            assert period.reserved_bdt == Decimal("0")
            assert period.spent_bdt > Decimal("0")
            res_row = db.execute(
                select(BudgetReservation).where(BudgetReservation.team_id == team_uuid)
            ).scalar_one()
            assert res_row.status == "settled"
            log_count = db.execute(
                select(func.count(RequestLog.id)).where(RequestLog.team_id == team_uuid)
            ).scalar_one()
            assert log_count == 1
    finally:
        server.should_exit = True
        await server_task
        if team_id is not None:
            async_engine = build_async_engine(test_url)
            async with async_engine.begin() as conn:
                await conn.exec_driver_sql(
                    "DELETE FROM request_logs WHERE team_id = %s", (team_id,)
                )
                await conn.exec_driver_sql(
                    "DELETE FROM budget_reservations WHERE team_id = %s", (team_id,)
                )
                await conn.exec_driver_sql(
                    "DELETE FROM budget_periods WHERE team_id = %s", (team_id,)
                )
                await conn.exec_driver_sql(
                    "DELETE FROM teams WHERE id = %s", (team_id,)
                )
            await async_engine.dispose()


def test_fail_05_split_account_placeholder_and_raw_accounts_every_boundary() -> None:
    canary = "deadbeef01234567"

    # 1. Split <<ACCOUNT_...>> placeholder at every boundary and 1-char steps.
    acct_mapping = {"<<ACCOUNT_abcd1234_1>>": "108.101.12345"}
    text_ph = "Use <<ACCOUNT_abcd1234_1>> for settlement."
    for split in range(1, len(text_ph)):
        buf = StreamGuardBuffer(mapping=acct_mapping, canary_hex=canary)
        out = buf.feed(text_ph[:split]) + buf.feed(text_ph[split:])
        out += buf.finalize("mock-model", "stop")
        assert out == "Use 108.101.12345 for settlement."

    # 2. Long (>48-char) labelled accounts, Bangla accounts, dotted accounts, and
    #    12-digit Rocket numbers tested at EVERY split and 1-char boundary.
    long_spaced_acct = (
        "Please check bank account   number   is: "
        "1234-5678-9012-34567 for settlement today."
    )
    account_texts = [
        (long_spaced_acct, "1234-5678-9012-34567"),
        ("হিসাব নম্বর: ১২৩৪-৫৬৭৮-৯০১২-৩৪৫৬৭ যাচাই করুন।", "১২৩৪-৫৬৭৮-৯০১২-৩৪৫৬৭"),
        ("Transfer to a/c: 108.101.12345 right now.", "108.101.12345"),
        ("Account no: 12345678. Next item follows soon.", "12345678"),
        ("Send to 01700-000000-1 right now.", "01700-000000-1"),
        ("account number 12345678901 ok", "12345678901"),
        ("my account number is 12345678901 ok", "12345678901"),
        ("A/C-12345678901 ok", "12345678901"),
        ("A/C - 12345678901 ok", "12345678901"),
        ("Account no -12345678901 ok", "12345678901"),
        ("a/c no. 12345678901 ok", "12345678901"),
        ("হিসাব নম্বর হলো ১২৩৪৫৬৭৮৯০১ ঠিক", "১২৩৪৫৬৭৮৯০১"),
        ("Account no -12345678901", "12345678901"),
        ("হিসাব নম্বর হলো ১২৩৪৫৬৭৮৯০১", "১২৩৪৫৬৭৮৯০১"),
    ]
    for raw_text, secret in account_texts:
        for split in range(1, len(raw_text)):
            buf = StreamGuardBuffer(mapping={}, canary_hex=canary)
            out = buf.feed(raw_text[:split]) + buf.feed(raw_text[split:])
            out += buf.finalize("mock-model", "stop")
            assert secret not in out, f"Leaked {secret!r} at split={split}"
            assert "<<ACCOUNT_" in out

        buf_char = StreamGuardBuffer(mapping={}, canary_hex=canary)
        out_char = "".join(buf_char.feed(ch) for ch in raw_text)
        out_char += buf_char.finalize("mock-model", "stop")
        assert secret not in out_char
        assert "<<ACCOUNT_" in out_char

    # 3. Trailing 'accept' context holdback does not misclassify or fail.
    safe_buf = StreamGuardBuffer(mapping={}, canary_hex=canary)
    safe_out = "".join(
        safe_buf.feed(ch) for ch in "Please accept 12345678 for the request today."
    )
    safe_out += safe_buf.finalize("mock-model", "stop")
    assert safe_out == "Please accept 12345678 for the request today."


@pytest.mark.anyio
async def test_fail_02_stream_cache_lookup_failure_logs_safely_and_continues(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    auth = _dummy_auth()
    recorded_logs: list[dict[str, object]] = []
    settled_costs: list[Decimal] = []
    session_factory = _make_fake_session_factory(
        recorded_logs, settled_costs, monkeypatch
    )
    monkeypatch.setattr(pipeline, "authenticate_app_key", AsyncMock(return_value=auth))
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(
            return_value=AsyncMock(id=uuid.uuid4(), reserved_bdt=Decimal("0.05"))
        ),
    )
    monkeypatch.setattr(
        provider_adapter, "is_circuit_open", AsyncMock(return_value=False)
    )
    fake_qdrant = MagicMock(close=AsyncMock())
    monkeypatch.setattr(pipeline, "get_qdrant_client", lambda _s: fake_qdrant)
    monkeypatch.setattr(
        pipeline,
        "lookup_cache",
        AsyncMock(side_effect=RuntimeError("qdrant-secret-boom")),
    )
    monkeypatch.setattr(pipeline, "save_cache", AsyncMock(return_value=None))

    req_id = str(uuid.uuid4())
    with caplog.at_level(logging.WARNING):
        resp = await run_chat_stream_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                stream=True,
                messages=[ChatMessage(role="user", content="What is the fee?")],
            ),
            request_id=req_id,
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(info={}, add=MagicMock()),
            session_factory=session_factory,
            cache_safe=True,
            redis_client=AsyncMock(),
        )
        out = "".join([_as_str(c) async for c in resp.body_iterator])

    assert "[DONE]" in out
    assert f"cache_unavailable request_id={req_id} exc_type=RuntimeError" in caplog.text
    assert "qdrant-secret-boom" not in caplog.text
    assert fake_qdrant.close.await_count == 2


@pytest.mark.anyio
async def test_cac_03_stream_cache_saves_checked_masked_content_not_raw(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _dummy_auth()
    recorded_logs: list[dict[str, object]] = []
    settled_costs: list[Decimal] = []
    session_factory = _make_fake_session_factory(
        recorded_logs, settled_costs, monkeypatch
    )
    monkeypatch.setattr(pipeline, "authenticate_app_key", AsyncMock(return_value=auth))
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(
            return_value=AsyncMock(id=uuid.uuid4(), reserved_bdt=Decimal("0.05"))
        ),
    )
    monkeypatch.setattr(
        provider_adapter, "is_circuit_open", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        pipeline, "get_qdrant_client", lambda _s: MagicMock(close=AsyncMock())
    )
    monkeypatch.setattr(pipeline, "lookup_cache", AsyncMock(return_value=None))
    save_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(pipeline, "save_cache", save_mock)

    async def _pii_stream(
        model: str, _messages: list[dict[str, str]]
    ) -> AsyncIterator[ProviderStreamEvent]:
        spec = ProviderSpec(provider="mock", pinned_model=model)
        yield ProviderStreamEvent(spec=spec, delta="Please call 01700000001 ")
        yield ProviderStreamEvent(
            spec=spec,
            delta="for support right now.",
            finish_reason="stop",
            prompt_tokens=5,
            completion_tokens=6,
        )

    monkeypatch.setattr(provider_adapter, "call_mock_stream_provider", _pii_stream)

    resp = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            messages=[ChatMessage(role="user", content="Who do I call?")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=Decimal("100")),
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        cache_safe=True,
        redis_client=AsyncMock(),
    )
    out = "".join([_as_str(c) async for c in resp.body_iterator])

    assert "[DONE]" in out
    assert "01700000001" not in out
    save_mock.assert_awaited_once()
    saved_reply = save_mock.call_args.kwargs["reply"]
    assert "01700000001" not in saved_reply.content
    assert "<<PHONE_" in saved_reply.content


@pytest.mark.anyio
async def test_cac_07_stream_cache_passes_configured_ttl_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _dummy_auth()
    recorded_logs: list[dict[str, object]] = []
    settled_costs: list[Decimal] = []
    session_factory = _make_fake_session_factory(
        recorded_logs, settled_costs, monkeypatch
    )
    monkeypatch.setattr(pipeline, "authenticate_app_key", AsyncMock(return_value=auth))
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(
            return_value=AsyncMock(id=uuid.uuid4(), reserved_bdt=Decimal("0.05"))
        ),
    )
    monkeypatch.setattr(
        provider_adapter, "is_circuit_open", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        pipeline, "get_qdrant_client", lambda _s: MagicMock(close=AsyncMock())
    )
    monkeypatch.setattr(pipeline, "lookup_cache", AsyncMock(return_value=None))
    save_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(pipeline, "save_cache", save_mock)

    resp = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            messages=[ChatMessage(role="user", content="What is the fee?")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=Decimal("100"), cache_ttl_seconds=1234),
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        cache_safe=True,
        redis_client=AsyncMock(),
    )
    out = "".join([_as_str(c) async for c in resp.body_iterator])

    assert "[DONE]" in out
    save_mock.assert_awaited_once()
    assert save_mock.call_args.kwargs["ttl_seconds"] == 1234


@pytest.mark.anyio
async def test_fail_05_stream_closes_qdrant_client_after_lookup_and_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    auth = _dummy_auth()
    recorded_logs: list[dict[str, object]] = []
    settled_costs: list[Decimal] = []
    session_factory = _make_fake_session_factory(
        recorded_logs, settled_costs, monkeypatch
    )
    monkeypatch.setattr(pipeline, "authenticate_app_key", AsyncMock(return_value=auth))
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(
            return_value=AsyncMock(id=uuid.uuid4(), reserved_bdt=Decimal("0.05"))
        ),
    )
    monkeypatch.setattr(
        provider_adapter, "is_circuit_open", AsyncMock(return_value=False)
    )
    created_clients: list[MagicMock] = []

    def _make_qdrant(_s: Settings) -> MagicMock:
        client = MagicMock(close=AsyncMock())
        created_clients.append(client)
        return client

    monkeypatch.setattr(pipeline, "get_qdrant_client", _make_qdrant)
    monkeypatch.setattr(pipeline, "lookup_cache", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline,
        "save_cache",
        AsyncMock(side_effect=RuntimeError("qdrant-save-failed")),
    )

    resp = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            messages=[ChatMessage(role="user", content="What is the fee?")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=Decimal("100")),
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        cache_safe=True,
        redis_client=AsyncMock(),
    )
    out = "".join([_as_str(c) async for c in resp.body_iterator])

    assert "[DONE]" in out
    assert len(created_clients) == 2
    assert created_clients[0].close.await_count == 1
    assert created_clients[1].close.await_count == 1


@pytest.mark.anyio
async def test_fail_05_stream_unexpected_error_500_vs_disconnect_499(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    auth = _dummy_auth()
    recorded_logs: list[dict[str, object]] = []
    settled_costs: list[Decimal] = []
    session_factory = _make_fake_session_factory(
        recorded_logs, settled_costs, monkeypatch
    )
    monkeypatch.setattr(pipeline, "authenticate_app_key", AsyncMock(return_value=auth))
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(
            return_value=AsyncMock(id=uuid.uuid4(), reserved_bdt=Decimal("0.05"))
        ),
    )
    monkeypatch.setattr(
        provider_adapter, "is_circuit_open", AsyncMock(return_value=False)
    )

    # 1. Unexpected RuntimeError during streaming -> 500 internal_error + SSE error.
    async def _crashing_stream(
        model: str, _messages: list[dict[str, str]]
    ) -> AsyncIterator[ProviderStreamEvent]:
        spec = ProviderSpec(provider="mock", pinned_model=model)
        yield ProviderStreamEvent(spec=spec, delta="First chunk before crash. " * 2)
        raise RuntimeError("secret-provider-boom")

    monkeypatch.setattr(provider_adapter, "call_mock_stream_provider", _crashing_stream)
    req_id = str(uuid.uuid4())
    with caplog.at_level(logging.ERROR):
        resp_err = await run_chat_stream_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                stream=True,
                messages=[ChatMessage(role="user", content="Hi")],
            ),
            request_id=req_id,
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(info={}, add=MagicMock()),
            session_factory=session_factory,
            redis_client=AsyncMock(),
        )
        out_err = "".join([_as_str(c) async for c in resp_err.body_iterator])

    assert "event: error" in out_err
    assert '"status_code": 500' in out_err
    assert '"code": "internal_error"' in out_err
    assert "secret-provider-boom" not in out_err
    assert "secret-provider-boom" not in caplog.text
    assert f"stream_unhandled_error request_id={req_id}" in caplog.text
    assert len(recorded_logs) == 1
    assert recorded_logs[0]["status_code"] == 500
    assert recorded_logs[0]["reject_reason"] == "internal_error"
    assert len(settled_costs) == 1
    assert settled_costs[0] > Decimal("0")

    # 2. Real client disconnect mid-stream -> still 499 client_disconnected + settled.
    recorded_logs.clear()
    settled_costs.clear()

    async def _slow_stream(
        model: str, _messages: list[dict[str, str]]
    ) -> AsyncIterator[ProviderStreamEvent]:
        spec = ProviderSpec(provider="mock", pinned_model=model)
        yield ProviderStreamEvent(spec=spec, delta="First chunk before cancel. " * 2)
        await asyncio.sleep(10)

    monkeypatch.setattr(provider_adapter, "call_mock_stream_provider", _slow_stream)
    resp_disc = await run_chat_stream_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            stream=True,
            messages=[ChatMessage(role="user", content="Hi")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=Decimal("100")),
        session=AsyncMock(info={}, add=MagicMock()),
        session_factory=session_factory,
        redis_client=AsyncMock(),
    )
    gen = resp_disc.body_iterator
    async for _ in gen:
        break
    await gen.aclose()  # type: ignore[attr-defined]
    assert len(recorded_logs) == 1
    assert recorded_logs[0]["status_code"] == 499
    assert recorded_logs[0]["reject_reason"] == "client_disconnected"
    assert len(settled_costs) == 1
    assert settled_costs[0] > Decimal("0")
