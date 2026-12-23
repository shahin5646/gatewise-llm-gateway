"""Tests for zero raw PII in logs/traces and documenting unmasked fields."""

import logging
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.config import Settings
from app.db.models import ApiKey, App, Team
from app.main import create_app
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_pii_07_no_raw_pii_keys_or_traces_in_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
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
    monkeypatch.setattr(pipeline, "record_request_log", AsyncMock(return_value=None))

    client = TestClient(
        create_app(Settings(usd_to_bdt_rate=Decimal("100"))),
        raise_server_exceptions=False,
    )
    raw_phone = "01300000001"
    raw_nid = "0000000006"
    raw_email = "user0009@example.com"
    raw_key = "gw_raw_caller_key_marker"
    prompt = f"Call {raw_phone}, NID {raw_nid}, email {raw_email}."

    with caplog.at_level(logging.DEBUG):
        # 1. Normal request with PII
        ok_resp = client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": prompt}]},
            headers={"Authorization": f"Bearer {raw_key}"},
        )
        assert ok_resp.status_code == 200

        # 2. Provider crash carrying raw PII in exception message
        monkeypatch.setattr(
            provider_adapter,
            "call_mock_provider",
            AsyncMock(side_effect=RuntimeError(f"crash-{raw_phone}-{raw_email}")),
        )
        crash_resp = client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": prompt}]},
            headers={"Authorization": f"Bearer {raw_key}"},
        )
        assert crash_resp.status_code == 500

        # 3. Broken placeholder reply
        monkeypatch.setattr(
            provider_adapter,
            "call_mock_provider",
            AsyncMock(
                return_value=MockProviderResult(
                    model="mock-model",
                    content=f"Broken <<PHONE_deadbeef_1>> {raw_phone}",
                    prompt_tokens=2,
                    completion_tokens=2,
                )
            ),
        )
        bad_reply_resp = client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": [{"role": "user", "content": prompt}]},
            headers={"Authorization": f"Bearer {raw_key}"},
        )
        assert bad_reply_resp.status_code == 502

    for secret in (
        raw_phone,
        raw_nid,
        raw_email,
        raw_key,
        "<<PHONE_",
        "<<NID_",
        "<<EMAIL_",
        "Traceback",
    ):
        assert secret not in caplog.text
        assert secret not in crash_resp.text
        assert secret not in bad_reply_resp.text


def test_pii_10_unmasked_fields_are_documented() -> None:
    arch = (REPO_ROOT / "docs" / "architecture.md").read_text(encoding="utf-8").lower()
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8").lower()
    for doc_text in (arch, readme):
        assert "names" in doc_text
        assert "addresses" in doc_text
        assert "account numbers" in doc_text
        assert "not masked" in doc_text or "not planned to be masked" in doc_text
