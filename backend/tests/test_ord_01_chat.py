"""Tests for /v1/chat/completions, key check, mock provider, and ORD-01."""

import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import pipeline
from app.config import (
    Settings,
    assert_test_database_url,
    derive_test_database_url,
    get_settings,
)
from app.db.models import Team
from app.main import create_app
from app.providers.mock import call_mock_provider

BACKEND_DIR = Path(__file__).resolve().parents[1]


def _ensure_test_db() -> str:
    test_url = assert_test_database_url(
        derive_test_database_url(get_settings().database_url)
    )
    parts = urlsplit(test_url)
    test_db_name = parts.path.lstrip("/")
    admin_url = urlunsplit(
        ("postgresql", parts.netloc, "/postgres", parts.query, parts.fragment)
    )
    with psycopg.connect(admin_url, autocommit=True) as conn:
        row = conn.execute(
            "SELECT 1 FROM pg_database WHERE datname = %s",
            (test_db_name,),
        ).fetchone()
        if row is None:
            conn.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(test_db_name))
            )
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(BACKEND_DIR / "migrations"))
    cfg.set_main_option("sqlalchemy.url", test_url)
    command.upgrade(cfg, "head")
    return test_url


def test_acc_01_chat_rejects_missing_bearer_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(pipeline, "record_request_log", AsyncMock(return_value=None))
    client = TestClient(create_app(Settings()))
    response = client.post(
        "/v1/chat/completions",
        json={"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_key"


@pytest.mark.anyio
async def test_ord_01_mock_provider_returns_deterministic_reply() -> None:
    result = await call_mock_provider(
        "auto", [{"role": "user", "content": "hello world"}]
    )
    assert result.model == "mock-model"
    assert result.content == "mock-reply: ok"
    assert result.prompt_tokens == 2
    assert result.completion_tokens == 2


@pytest.mark.integration
def test_ord_01_chat_valid_key_gets_reply_and_revoked_key_gets_401() -> None:
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    client = TestClient(
        create_app(
            Settings(
                database_url=test_url,
                admin_token=admin_token,
                usd_to_bdt_rate=Decimal("100"),
            )
        )
    )
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_name = f"chat-team-{uuid.uuid4().hex[:8]}"

    team_id = client.post(
        "/admin/teams",
        json={
            "name": team_name,
            "budget_limit_bdt": "1000",
            "allowed_providers": ["mock"],
            "allowed_models": ["mock-model"],
        },
        headers=admin_headers,
    ).json()["id"]
    app_id = client.post(
        "/admin/apps",
        json={"team_id": team_id, "name": "support-bot"},
        headers=admin_headers,
    ).json()["id"]
    key_data = client.post(
        "/admin/keys", json={"app_id": app_id}, headers=admin_headers
    ).json()
    raw_key = key_data["api_key"]
    key_id = key_data["id"]

    chat_payload = {
        "model": "auto",
        "messages": [{"role": "user", "content": "Hello"}],
    }

    # Valid key receives a mock reply.
    ok_resp = client.post(
        "/v1/chat/completions",
        json=chat_payload,
        headers={"Authorization": f"Bearer {raw_key}"},
    )
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["object"] == "chat.completion"
    assert body["model"] == "mock-model"
    assert body["choices"][0]["message"]["content"] == "mock-reply: ok"

    # Streaming returns SSE chunks when stream=True (FAIL-05).
    stream_resp = client.post(
        "/v1/chat/completions",
        json={**chat_payload, "stream": True},
        headers={"Authorization": f"Bearer {raw_key}"},
    )
    assert stream_resp.status_code == 200
    assert "text/event-stream" in stream_resp.headers["content-type"]
    assert "[DONE]" in stream_resp.text

    # Unknown key and ADMIN_TOKEN are both rejected as app keys.
    for bad_token in ("gw_unknown_key", admin_token):
        bad_resp = client.post(
            "/v1/chat/completions",
            json=chat_payload,
            headers={"Authorization": f"Bearer {bad_token}"},
        )
        assert bad_resp.status_code == 401
        assert bad_resp.json()["code"] == "invalid_key"

    # Revoke key -> subsequent chat request returns 401.
    revoke_resp = client.post(f"/admin/keys/{key_id}/revoke", headers=admin_headers)
    assert revoke_resp.status_code == 200

    revoked_resp = client.post(
        "/v1/chat/completions",
        json=chat_payload,
        headers={"Authorization": f"Bearer {raw_key}"},
    )
    assert revoked_resp.status_code == 401
    assert revoked_resp.json()["code"] == "invalid_key"

    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
            if team is not None:
                session.delete(team)
                session.commit()
    finally:
        engine.dispose()
