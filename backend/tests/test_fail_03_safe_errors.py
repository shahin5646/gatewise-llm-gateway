"""Tests that all error responses echo no input, keys, or internals (FAIL-03)."""

import logging
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app import pipeline
from app.config import Settings
from app.main import create_app


def _assert_safe_error_shape(response_json: object, header_id: str | None) -> str:
    assert isinstance(response_json, dict)
    assert set(response_json) == {"code", "request_id"}
    request_id = response_json["request_id"]
    assert isinstance(request_id, str)
    uuid.UUID(request_id)
    assert header_id == request_id
    return request_id


def test_fail_03_chat_malformed_json_and_validation_errors_echo_nothing(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(pipeline, "record_request_log", AsyncMock(return_value=None))
    admin_secret = "admin-secret-marker-xyz"
    provider_secret = "sk-provider-secret-marker-xyz"
    client = TestClient(
        create_app(Settings(admin_token=admin_secret, openai_api_key=provider_secret))
    )
    bad_key = "gw_secret_caller_key_marker"
    bad_req_id = "01300000001-not-a-uuid"
    prompt_marker = "SECRET-PROMPT-01300000001"

    with caplog.at_level(logging.INFO):
        malformed = client.post(
            "/v1/chat/completions",
            content=f'{{"model": "auto", "messages": "{prompt_marker}',
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {bad_key}",
                "X-Request-ID": bad_req_id,
            },
        )
        invalid_schema = client.post(
            "/v1/chat/completions",
            json={"model": "auto", "messages": prompt_marker, "max_tokens": "bad"},
            headers={
                "Authorization": f"Bearer {bad_key}",
                "X-Request-ID": bad_req_id,
            },
        )
        unauth = client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": prompt_marker}],
            },
            headers={
                "Authorization": f"Token {bad_key}",
                "X-Request-ID": bad_req_id,
            },
        )

    for resp, expected_status, expected_code in (
        (malformed, 400, "invalid_request"),
        (invalid_schema, 400, "invalid_request"),
        (unauth, 401, "invalid_key"),
    ):
        assert resp.status_code == expected_status
        req_id = _assert_safe_error_shape(resp.json(), resp.headers.get("X-Request-ID"))
        assert resp.json()["code"] == expected_code
        assert req_id != bad_req_id
        for secret in (
            prompt_marker,
            "01300000001",
            bad_key,
            bad_req_id,
            admin_secret,
            provider_secret,
        ):
            assert secret not in resp.text
            assert secret not in caplog.text


def test_fail_03_admin_errors_echo_no_input_or_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    admin_secret = "admin-secret-marker-xyz"
    client = TestClient(create_app(Settings(admin_token=admin_secret)))
    caller_secret = "gw_caller_app_key_marker"
    team_marker = "sensitive-team-01300000001"

    with caplog.at_level(logging.INFO):
        wrong_auth = client.post(
            "/admin/teams",
            json={"name": team_marker},
            headers={"Authorization": f"Bearer {caller_secret}"},
        )
        bad_payload = client.post(
            "/admin/teams",
            json={"name": ""},
            headers={"Authorization": f"Bearer {admin_secret}"},
        )
        bad_method = client.get(
            "/admin/teams",
            headers={"Authorization": f"Bearer {admin_secret}"},
        )

    for resp, expected_status, expected_code in (
        (wrong_auth, 401, "invalid_key"),
        (bad_payload, 400, "invalid_request"),
        (bad_method, 405, "method_not_allowed"),
    ):
        assert resp.status_code == expected_status
        _assert_safe_error_shape(resp.json(), resp.headers.get("X-Request-ID"))
        assert resp.json()["code"] == expected_code
        for secret in (admin_secret, caller_secret, team_marker, "01300000001"):
            assert secret not in resp.text
            assert secret not in caplog.text
