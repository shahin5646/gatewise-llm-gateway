"""Tests for rate, size, output length, and repeat request ID checks."""

import uuid
from decimal import Decimal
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

from app.config import (
    Settings,
    assert_test_database_url,
    derive_test_database_url,
    get_settings,
)
from app.db.models import Team
from app.errors import GatewayError
from app.limits import (
    acquire_request_id,
    enforce_size_and_output_limits,
    get_redis_client,
)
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


def test_acc_06_08_limits_configurable_via_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "120")
    monkeypatch.setenv("MAX_REQUEST_BYTES", "16384")
    monkeypatch.setenv("MAX_OUTPUT_TOKENS", "512")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.rate_limit_per_minute == 120
    assert settings.max_request_bytes == 16384
    assert settings.max_output_tokens == 512


def test_acc_06_08_size_and_output_length_limits() -> None:
    settings = Settings(max_request_bytes=100, max_output_tokens=256)
    assert enforce_size_and_output_limits(100, None, settings) == 256
    assert enforce_size_and_output_limits(100, 128, settings) == 128

    with pytest.raises(GatewayError) as size_err:
        enforce_size_and_output_limits(101, 128, settings)
    assert size_err.value.status_code == 413
    assert size_err.value.code == "request_too_large"

    with pytest.raises(GatewayError) as out_err:
        enforce_size_and_output_limits(50, 257, settings)
    assert out_err.value.status_code == 400
    assert out_err.value.code == "invalid_request"


@pytest.mark.anyio
async def test_fail_01_redis_unavailable_rejects_request() -> None:
    client = get_redis_client("redis://127.0.0.1:1/0")
    try:
        with pytest.raises(GatewayError) as exc_info:
            await acquire_request_id(client, uuid.uuid4(), str(uuid.uuid4()))
        assert exc_info.value.status_code == 503
        assert exc_info.value.code == "check_unavailable"
    finally:
        await client.aclose()


@pytest.mark.integration
def test_acc_06_08_09_rate_size_output_and_request_id_flow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.limits.checks.time.time", lambda: 1_800_000_010.0)
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        rate_limit_per_minute=3,
        max_request_bytes=512,
        max_output_tokens=128,
        usd_to_bdt_rate=Decimal("100"),
    )
    client = TestClient(create_app(settings))
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_name = f"limits-team-{uuid.uuid4().hex[:8]}"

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
        json={"team_id": team_id, "name": "limits-app"},
        headers=admin_headers,
    ).json()["id"]
    raw_key = client.post(
        "/admin/keys", json={"app_id": app_id}, headers=admin_headers
    ).json()["api_key"]
    auth_headers = {"Authorization": f"Bearer {raw_key}"}

    # 1. Repeat X-Request-ID after success -> 409 already_processed (ACC-09)
    req_id = str(uuid.uuid4())
    ok_resp = client.post(
        "/v1/chat/completions",
        json={"model": "auto", "messages": [{"role": "user", "content": "Hello"}]},
        headers={**auth_headers, "X-Request-ID": req_id},
    )
    assert ok_resp.status_code == 200

    repeat_resp = client.post(
        "/v1/chat/completions",
        json={"model": "auto", "messages": [{"role": "user", "content": "Hello"}]},
        headers={**auth_headers, "X-Request-ID": req_id},
    )
    assert repeat_resp.status_code == 409
    assert repeat_resp.json()["code"] == "already_processed"

    # 2. Failed request ID may be retried (ACC-09)
    retry_id = str(uuid.uuid4())
    failed_resp = client.post(
        "/v1/chat/completions",
        json={"model": "auto", "messages": [{"role": "user", "content": "PIN: 0000"}]},
        headers={**auth_headers, "X-Request-ID": retry_id},
    )
    assert failed_resp.status_code == 400
    assert failed_resp.json()["code"] == "secret_detected"

    retried_ok = client.post(
        "/v1/chat/completions",
        json={"model": "auto", "messages": [{"role": "user", "content": "Safe now"}]},
        headers={**auth_headers, "X-Request-ID": retry_id},
    )
    assert retried_ok.status_code == 200

    # 3. Third request in the same minute exceeds rate_limit_per_minute=2 -> 429
    rate_resp = client.post(
        "/v1/chat/completions",
        json={"model": "auto", "messages": [{"role": "user", "content": "Third"}]},
        headers=auth_headers,
    )
    assert rate_resp.status_code == 429
    assert rate_resp.json()["code"] == "rate_limited"
    assert int(rate_resp.headers["Retry-After"]) >= 1

    # 4. Over MAX_REQUEST_BYTES -> 413 request_too_large (ACC-06)
    huge_resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "auto",
            "messages": [{"role": "user", "content": "x" * 600}],
        },
        headers=auth_headers,
    )
    assert huge_resp.status_code == 413
    assert huge_resp.json()["code"] == "request_too_large"

    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
            if team is not None:
                session.delete(team)
                session.commit()
    finally:
        engine.dispose()
