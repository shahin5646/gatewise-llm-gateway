"""Tests for reply PII masking and broken/unknown placeholder rejection (REP-02)."""

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.config import Settings
from app.db.models import ApiKey, App, Team
from app.errors import GatewayError
from app.masking import mask_messages, restore_placeholders
from app.pipeline import ChatCompletionRequest, ChatMessage, run_chat_pipeline
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult
from app.replies import check_and_mask_reply


def test_rep_02_masks_new_pii_in_reply_before_restore() -> None:
    _, mapping = mask_messages([{"role": "user", "content": "Call 01300000001"}])
    own_placeholder = next(iter(mapping))
    raw_reply = (
        f"Called {own_placeholder}; also contact 01400000009, "
        "user0099@example.com, or a/c 108.101.12345."
    )

    checked = check_and_mask_reply(raw_reply, mapping)
    restored = restore_placeholders(checked, mapping)

    assert "01300000001" in restored
    assert "01400000009" not in restored
    assert "user0099@example.com" not in restored
    assert "108.101.12345" not in restored
    assert "<<ACCOUNT_" in restored


def test_rep_02_rejects_unknown_placeholder() -> None:
    _, mapping = mask_messages([{"role": "user", "content": "Call 01300000001"}])
    for unknown in ("Use <<PHONE_deadbeef_1>>.", "Use <<ACCOUNT_deadbeef_1>>."):
        with pytest.raises(GatewayError) as exc_info:
            check_and_mask_reply(unknown, mapping)
        assert exc_info.value.status_code == 502
        assert exc_info.value.code == "bad_reply"


def test_rep_02_rejects_broken_placeholders() -> None:
    _, mapping = mask_messages([{"role": "user", "content": "Call 01300000001"}])
    for broken in (
        "Broken <<PHONE_abcd1234_1 without end",
        "Broken PHONE_abcd1234_1>> without start",
        "Broken <<NID",
        "Broken <<ACCOUNT_abcd1234_1 without end",
        "Broken ACCOUNT_abcd1234_1>> without start",
        "Broken <<ACCOUNT",
    ):
        with pytest.raises(GatewayError) as exc_info:
            check_and_mask_reply(broken, mapping)
        assert exc_info.value.status_code == 502
        assert exc_info.value.code == "bad_reply"


def test_rep_02_allows_normal_angle_brackets_and_typed_tags() -> None:
    _, mapping = mask_messages([{"role": "user", "content": "Call 01300000001"}])
    own_placeholder = next(iter(mapping))
    reply = f"1 < 2 and a -> b for {own_placeholder} and [PHONE_1]."
    checked = check_and_mask_reply(reply, mapping)
    assert restore_placeholders(checked, mapping) == (
        "1 < 2 and a -> b for 01300000001 and [PHONE_1]."
    )


@pytest.mark.anyio
async def test_rep_02_pipeline_rejects_broken_placeholder_with_502(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dummy_auth = AuthenticatedApp(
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
        provider_adapter,
        "call_mock_provider",
        AsyncMock(
            return_value=MockProviderResult(
                model="mock-model",
                content="Bad <<PHONE_deadbeef_1>>",
                prompt_tokens=2,
                completion_tokens=2,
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
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(add=MagicMock()),
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.code == "bad_reply"
