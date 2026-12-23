"""Tests for admin-only endpoints and env-based provider keys (ACC-03, ACC-11)."""

import logging
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import psycopg
import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from psycopg import sql
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.auth.keys import KEY_PREFIX, hash_api_key
from app.config import (
    Settings,
    assert_test_database_url,
    derive_test_database_url,
    get_settings,
)
from app.db.models import ApiKey, Team
from app.main import create_app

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


def test_acc_11_admin_rejects_missing_and_empty_token() -> None:
    app_with_empty_token = create_app(Settings(admin_token=""))
    client_empty = TestClient(app_with_empty_token)
    resp = client_empty.post(
        "/admin/teams",
        json={"name": "support"},
        headers={"Authorization": "Bearer anything"},
    )
    assert resp.status_code == 401
    assert resp.json()["code"] == "invalid_key"

    app_with_token = create_app(Settings(admin_token="test-admin-secret"))
    client = TestClient(app_with_token)
    resp_missing = client.post("/admin/teams", json={"name": "support"})
    assert resp_missing.status_code == 401
    assert resp_missing.json()["code"] == "invalid_key"


def test_acc_11_admin_rejects_app_key_on_all_endpoints() -> None:
    app = create_app(Settings(admin_token="test-admin-secret"))
    client = TestClient(app)
    app_key_headers = {"Authorization": f"Bearer {KEY_PREFIX}fake-app-key"}

    endpoints = [
        ("/admin/teams", {"name": "support", "budget_limit_bdt": "1000"}),
        ("/admin/apps", {"team_id": str(uuid.uuid4()), "name": "triage"}),
        ("/admin/keys", {"app_id": str(uuid.uuid4())}),
        (f"/admin/keys/{uuid.uuid4()}/revoke", {}),
    ]
    for path, body in endpoints:
        resp = client.post(path, json=body, headers=app_key_headers)
        assert resp.status_code == 401
        assert resp.json()["code"] == "invalid_key"


def test_acc_03_provider_keys_loaded_from_env_and_not_leaked(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-env-only-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test-env-only")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-test-env-only")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]

    assert settings.openai_api_key == "sk-test-env-only-openai"
    assert settings.anthropic_api_key == "sk-ant-test-env-only"
    assert settings.gemini_api_key == "gm-test-env-only"

    client = TestClient(create_app(settings))
    with caplog.at_level(logging.INFO):
        resp = client.post("/admin/teams", json={"name": "support"})
    assert resp.status_code == 401
    for secret in (
        "sk-test-env-only-openai",
        "sk-ant-test-env-only",
        "gm-test-env-only",
    ):
        assert secret not in resp.text
        assert secret not in caplog.text


@pytest.mark.integration
def test_acc_11_admin_lifecycle_and_db_app_key_rejected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    test_url = _ensure_test_db()

    admin_token = "test-admin-secret-value"
    app = create_app(Settings(database_url=test_url, admin_token=admin_token))
    client = TestClient(app)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_name = f"team-{uuid.uuid4().hex[:8]}"

    with caplog.at_level(logging.INFO):
        team_resp = client.post(
            "/admin/teams",
            json={
                "name": team_name,
                "budget_limit_bdt": "1000",
                "allowed_providers": ["mock"],
                "allowed_models": ["mock-model"],
            },
            headers=admin_headers,
        )
        assert team_resp.status_code == 201
        team_id = team_resp.json()["id"]

        app_resp = client.post(
            "/admin/apps",
            json={"team_id": team_id, "name": "triage"},
            headers=admin_headers,
        )
        assert app_resp.status_code == 201
        app_id = app_resp.json()["id"]

        key_resp = client.post(
            "/admin/keys", json={"app_id": app_id}, headers=admin_headers
        )
        assert key_resp.status_code == 201
        key_data = key_resp.json()
        raw_key = key_data["api_key"]
        key_id = key_data["id"]
        assert raw_key.startswith(KEY_PREFIX)

        # Real DB-backed app key cannot access admin endpoints (ACC-11).
        denied = client.post(
            "/admin/teams",
            json={"name": "other-team"},
            headers={"Authorization": f"Bearer {raw_key}"},
        )
        assert denied.status_code == 401
        assert denied.json()["code"] == "invalid_key"

        revoke_resp = client.post(f"/admin/keys/{key_id}/revoke", headers=admin_headers)
        assert revoke_resp.status_code == 200
        assert revoke_resp.json()["revoked_at"] is not None

    assert admin_token not in caplog.text
    assert raw_key not in caplog.text

    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            stored_key = session.get(ApiKey, uuid.UUID(key_id))
            assert stored_key is not None
            assert stored_key.key_hash == hash_api_key(raw_key)
            assert stored_key.revoked_at is not None

            team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
            if team is not None:
                session.delete(team)
                session.commit()
    finally:
        engine.dispose()
