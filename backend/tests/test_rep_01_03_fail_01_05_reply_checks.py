"""Tests for reply validation, no streaming, and fail-closed checks."""

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.budget import compute_cost_bdt
from app.config import Settings
from app.db.models import ApiKey, App, Team
from app.errors import GatewayError
from app.pipeline import ChatCompletionRequest, ChatMessage, run_chat_pipeline
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult
from app.replies import validate_reply


def _dummy_auth() -> AuthenticatedApp:
    return AuthenticatedApp(
        team=Team(
            id=uuid.uuid4(),
            name="t",
            budget_limit_bdt=Decimal("1000"),
            allowed_providers=["mock"],
            allowed_models=["mock-model"],
        ),
        app=App(id=uuid.uuid4(), team_id=uuid.uuid4(), name="a"),
        api_key=ApiKey(id=uuid.uuid4(), app_id=uuid.uuid4(), key_hash="h"),
    )


def test_rep_01_rejects_empty_cutoff_and_bad_json_replies() -> None:
    bad_results = [
        MockProviderResult(
            model="mock-model", content="", prompt_tokens=2, completion_tokens=0
        ),
        MockProviderResult(
            model="mock-model", content="   \n\t ", prompt_tokens=2, completion_tokens=1
        ),
        MockProviderResult(
            model="mock-model",
            content="Partial answer...",
            prompt_tokens=2,
            completion_tokens=3,
            finish_reason="length",
        ),
        MockProviderResult(
            model="mock-model",
            content="ok",
            prompt_tokens=-1,
            completion_tokens=1,
        ),
    ]
    for res in bad_results:
        with pytest.raises(GatewayError) as exc_info:
            validate_reply(res, {})
        assert exc_info.value.status_code == 502
        assert exc_info.value.code == "bad_reply"

    not_json = MockProviderResult(
        model="mock-model",
        content="not json",
        prompt_tokens=2,
        completion_tokens=2,
    )
    with pytest.raises(GatewayError) as exc_json:
        validate_reply(not_json, {}, require_json=True)
    assert exc_json.value.status_code == 502
    assert exc_json.value.code == "bad_reply"

    valid_json = MockProviderResult(
        model="mock-model",
        content='{"status": "ok"}',
        prompt_tokens=2,
        completion_tokens=2,
    )
    assert validate_reply(valid_json, {}, require_json=True) == '{"status": "ok"}'


def test_rep_03_rejects_unsafe_scripts_and_links() -> None:
    unsafe_contents = [
        "Click <script>alert(1)</script>",
        "Try <IFRAME src='https://evil.example'>",
        "Open javascript:alert(1)",
        "Open data:text/html,<p>bad</p>",
    ]
    for content in unsafe_contents:
        res = MockProviderResult(
            model="mock-model",
            content=content,
            prompt_tokens=2,
            completion_tokens=2,
        )
        with pytest.raises(GatewayError) as exc_info:
            validate_reply(res, {})
        assert exc_info.value.status_code == 502
        assert exc_info.value.code == "bad_reply"

    safe_res = MockProviderResult(
        model="mock-model",
        content="1 < 2 and see https://example.com/docs",
        prompt_tokens=2,
        completion_tokens=4,
    )
    assert validate_reply(safe_res, {}) == "1 < 2 and see https://example.com/docs"


@pytest.mark.anyio
async def test_fail_05_streaming_rejected_before_budget_or_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=_dummy_auth())
    )
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    reserve_mock = AsyncMock()
    monkeypatch.setattr(pipeline, "reserve_budget", reserve_mock)

    with pytest.raises(GatewayError) as exc_info:
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Hi")],
                stream=True,
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(add=MagicMock()),
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "unsupported_content"
    reserve_mock.assert_not_called()


@pytest.mark.anyio
async def test_fail_01_bad_reply_rejects_and_settles_billed_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rate = Decimal("100")
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=_dummy_auth())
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
    monkeypatch.setattr(
        provider_adapter,
        "call_mock_provider",
        AsyncMock(
            return_value=MockProviderResult(
                model="mock-model",
                content="Cut off",
                prompt_tokens=6,
                completion_tokens=2,
                finish_reason="length",
            )
        ),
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
            settings=Settings(usd_to_bdt_rate=rate),
            session=AsyncMock(add=MagicMock()),
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.code == "bad_reply"
    assert settled == [compute_cost_bdt(6, 2, rate)]
