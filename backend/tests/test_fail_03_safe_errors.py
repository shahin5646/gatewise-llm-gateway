"""Tests that all error responses echo no input, keys, or internals (FAIL-03)."""

import logging
import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.config import Settings
from app.db.models import ApiKey, App, Team
from app.db.session import get_db_session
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


@pytest.mark.parametrize("stream", [False, True])
def test_fail_01_auth_db_unreachable_returns_503_check_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stream: bool,
) -> None:
    db_secret = "postgresql://gateway:db-secret-pass@127.0.0.1:19998/gateway"
    db_err = OperationalError("SELECT 1", None, OSError(f"connect failed {db_secret}"))
    fake_session = AsyncMock()
    fake_session.info = {}
    fake_session.add = MagicMock()
    fake_session.execute = AsyncMock(side_effect=db_err)
    fake_session.rollback = AsyncMock(side_effect=db_err)
    fake_session.commit = AsyncMock(side_effect=db_err)

    provider_mock = AsyncMock()
    stream_mock = AsyncMock()
    monkeypatch.setattr(pipeline, "call_provider", provider_mock)
    monkeypatch.setattr(pipeline, "stream_provider", stream_mock)

    app = create_app(Settings(usd_to_bdt_rate=Decimal("100")))
    app.dependency_overrides[get_db_session] = lambda: fake_session
    app.state.session_factory = MagicMock()
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.INFO):
        resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "Hello"}],
                "stream": stream,
            },
            headers={"Authorization": "Bearer gw_dummy_key"},
        )

    assert resp.status_code == 503
    _assert_safe_error_shape(resp.json(), resp.headers.get("X-Request-ID"))
    assert resp.json()["code"] == "check_unavailable"
    provider_mock.assert_not_called()
    stream_mock.assert_not_called()
    for secret in ("db-secret-pass", "19998", "postgresql://"):
        assert secret not in resp.text
        assert secret not in caplog.text


@pytest.mark.parametrize("stream", [False, True])
def test_fail_01_budget_db_unreachable_returns_503_check_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stream: bool,
) -> None:
    db_secret = "postgresql://gateway:db-secret-pass@127.0.0.1:19998/gateway"
    db_err = OperationalError("UPDATE", None, OSError(f"connect failed {db_secret}"))
    fake_session = AsyncMock()
    fake_session.info = {}
    fake_session.add = MagicMock()
    fake_session.execute = AsyncMock(side_effect=db_err)
    fake_session.rollback = AsyncMock(side_effect=db_err)
    fake_session.commit = AsyncMock(side_effect=db_err)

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
    release_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(pipeline, "release_failed_request_id", release_mock)

    provider_mock = AsyncMock()
    stream_mock = AsyncMock()
    monkeypatch.setattr(pipeline, "call_provider", provider_mock)
    monkeypatch.setattr(pipeline, "stream_provider", stream_mock)

    app = create_app(Settings(usd_to_bdt_rate=Decimal("100")))
    app.dependency_overrides[get_db_session] = lambda: fake_session
    app.state.session_factory = MagicMock()
    client = TestClient(app, raise_server_exceptions=False)

    with caplog.at_level(logging.INFO):
        resp = client.post(
            "/v1/chat/completions",
            json={
                "model": "auto",
                "messages": [{"role": "user", "content": "Hello"}],
                "stream": stream,
            },
            headers={"Authorization": "Bearer gw_dummy_key"},
        )

    assert resp.status_code == 503
    _assert_safe_error_shape(resp.json(), resp.headers.get("X-Request-ID"))
    assert resp.json()["code"] == "check_unavailable"
    release_mock.assert_awaited_once()
    provider_mock.assert_not_called()
    stream_mock.assert_not_called()
    for secret in ("db-secret-pass", "19998", "postgresql://"):
        assert secret not in resp.text
        assert secret not in caplog.text
