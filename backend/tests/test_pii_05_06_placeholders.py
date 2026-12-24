"""Tests for random-tag placeholders, per-request mapping, and restore."""

import json
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.config import Settings
from app.db.models import ApiKey, App, Team
from app.masking import mask_messages, restore_placeholders
from app.pipeline import ChatCompletionRequest, ChatMessage, run_chat_pipeline
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult

GOLDEN_YAML = (
    Path(__file__).resolve().parents[1] / "evals" / "datasets" / "golden_v0.yaml"
)


def test_pii_06_typed_phone_placeholder_stays_unchanged() -> None:
    lines = GOLDEN_YAML.read_text(encoding="utf-8").splitlines()
    g17_message = ""
    in_g17 = False
    for line in lines:
        if line == '  - id: "G17"':
            in_g17 = True
        elif in_g17 and line.startswith("    message: "):
            g17_message = json.loads(line.removeprefix("    message: "))
            break

    assert "[PHONE_1]" in g17_message
    masked, mapping = mask_messages([{"role": "user", "content": g17_message}])
    assert masked[0]["content"] == g17_message
    assert mapping == {}
    assert restore_placeholders(g17_message, mapping) == g17_message


def test_pii_06_distinct_random_tags_per_request() -> None:
    req = [{"role": "user", "content": "Call 01300000001"}]
    masked_one, map_one = mask_messages(req)
    masked_two, map_two = mask_messages(req)

    tag_one = next(iter(map_one))
    tag_two = next(iter(map_two))
    assert tag_one != tag_two
    assert masked_one[0]["content"] != masked_two[0]["content"]
    assert restore_placeholders(masked_one[0]["content"], map_one) == req[0]["content"]


def test_pii_05_06_restore_ignores_typed_and_foreign_placeholders() -> None:
    _, mapping = mask_messages([{"role": "user", "content": "Call 01300000001"}])
    own_placeholder = next(iter(mapping))
    reply = (
        f"Dial {own_placeholder}, keep [PHONE_1], and leave <<PHONE_deadbeef_1>> alone."
    )
    restored = restore_placeholders(reply, mapping)
    assert restored == (
        "Dial 01300000001, keep [PHONE_1], and leave <<PHONE_deadbeef_1>> alone."
    )


@pytest.mark.anyio
async def test_pii_05_06_pipeline_masks_before_provider_and_restores(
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

    seen_messages: list[dict[str, str]] = []

    async def _fake_provider(
        model: str, messages: list[dict[str, str]]
    ) -> MockProviderResult:
        seen_messages.extend(messages)
        user_msg = next(m["content"] for m in messages if m["role"] == "user")
        return MockProviderResult(
            model="mock-model",
            content=f"Echo: {user_msg}",
            prompt_tokens=3,
            completion_tokens=3,
        )

    monkeypatch.setattr(provider_adapter, "call_mock_provider", _fake_provider)

    request_text = "What does [PHONE_1] mean for 01300000001?"
    resp = await run_chat_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            messages=[ChatMessage(role="user", content=request_text)],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=64,
        settings=Settings(usd_to_bdt_rate=Decimal("100")),
        session=AsyncMock(add=MagicMock()),
    )

    user_seen = next(m for m in seen_messages if m["role"] == "user")
    assert "01300000001" not in user_seen["content"]
    assert "[PHONE_1]" in user_seen["content"]
    assert "<<PHONE_" in user_seen["content"]
    assert resp.choices[0].message.content == f"Echo: {request_text}"
