"""Tests for T29: opt-in cache, team/app isolation, and no caching of masked data."""

import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.cache import is_cache_eligible
from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import RequestLog, Team
from app.main import create_app
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult


def _ensure_test_db() -> str:
    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    return normalize_database_url(derive_test_database_url(raw_url))


def _load_qdrant_api_key() -> str:
    configured = Settings().qdrant_api_key
    if configured:
        return configured
    root_env = Path(__file__).resolve().parents[2] / ".env"
    if root_env.is_file():
        for line in root_env.read_text(encoding="utf-8").splitlines():
            if line.startswith("QDRANT_API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


def test_cac_01_03_cache_eligibility_requires_opt_in_and_no_masked_values() -> None:
    assert is_cache_eligible(False, {}) is False
    assert is_cache_eligible(True, {"<<PHONE_abcd1234_1>>": "01300000001"}) is False
    assert is_cache_eligible(True, {}) is True


@pytest.mark.integration
@pytest.mark.anyio
async def test_cac_01_02_03_qdrant_opt_in_isolation_and_masked_bypass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_url = _ensure_test_db()
    qdrant_key = _load_qdrant_api_key()
    if not qdrant_key:
        pytest.skip("QDRANT_API_KEY is not configured")

    admin_token = "test-admin-secret-value"
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        usd_to_bdt_rate=Decimal("100.00"),
        qdrant_api_key=qdrant_key,
    )
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_a_id: str | None = None
    team_b_id: str | None = None

    provider_calls = 0

    async def _counting_mock(
        model: str, messages: list[dict[str, str]]
    ) -> MockProviderResult:
        nonlocal provider_calls
        provider_calls += 1
        return MockProviderResult(
            model=model,
            content=f"mock-reply #{provider_calls}",
            prompt_tokens=3,
            completion_tokens=2,
        )

    monkeypatch.setattr(provider_adapter, "call_mock_provider", _counting_mock)

    unique_q = f"What are send-money fees for tag {uuid.uuid4().hex[:8]}?"
    masked_q = f"Check limit for 01300000001 tag {uuid.uuid4().hex[:8]}"
    req_hit = str(uuid.uuid4())

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            team_a_id = (
                await client.post(
                    "/admin/teams",
                    json={
                        "name": f"cac-a-{uuid.uuid4().hex[:8]}",
                        "budget_limit_bdt": "100.000000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                    headers=admin_headers,
                )
            ).json()["id"]
            team_b_id = (
                await client.post(
                    "/admin/teams",
                    json={
                        "name": f"cac-b-{uuid.uuid4().hex[:8]}",
                        "budget_limit_bdt": "100.000000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                    headers=admin_headers,
                )
            ).json()["id"]

            app_a1 = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_a_id, "name": "app-a1"},
                    headers=admin_headers,
                )
            ).json()["id"]
            app_a2 = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_a_id, "name": "app-a2"},
                    headers=admin_headers,
                )
            ).json()["id"]
            app_b1 = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_b_id, "name": "app-b1"},
                    headers=admin_headers,
                )
            ).json()["id"]

            key_a1 = (
                await client.post(
                    "/admin/keys", json={"app_id": app_a1}, headers=admin_headers
                )
            ).json()["api_key"]
            key_a2 = (
                await client.post(
                    "/admin/keys", json={"app_id": app_a2}, headers=admin_headers
                )
            ).json()["api_key"]
            key_b1 = (
                await client.post(
                    "/admin/keys", json={"app_id": app_b1}, headers=admin_headers
                )
            ).json()["api_key"]

            # 1. CAC-01: Without X-Cache-Safe, caching is off.
            for _ in range(2):
                r = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "auto",
                        "messages": [{"role": "user", "content": unique_q}],
                    },
                    headers={"Authorization": f"Bearer {key_a1}"},
                )
                assert r.status_code == 200
            assert provider_calls == 2

            # 2. Opt-in with X-Cache-Safe: true -> miss then hit (0 provider call).
            miss_r = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": unique_q}],
                },
                headers={
                    "Authorization": f"Bearer {key_a1}",
                    "X-Cache-Safe": "true",
                },
            )
            assert miss_r.status_code == 200
            assert provider_calls == 3

            hit_r = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": unique_q}],
                },
                headers={
                    "Authorization": f"Bearer {key_a1}",
                    "X-Cache-Safe": "true",
                    "X-Request-ID": req_hit,
                },
            )
            assert hit_r.status_code == 200
            assert provider_calls == 3
            assert hit_r.json()["choices"][0]["message"]["content"] == "mock-reply #3"
            assert hit_r.json()["usage"]["total_tokens"] == 0

            # 3. CAC-02: Different app on same team & different team must miss.
            iso_a2 = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": unique_q}],
                },
                headers={
                    "Authorization": f"Bearer {key_a2}",
                    "X-Cache-Safe": "true",
                },
            )
            assert iso_a2.status_code == 200
            assert provider_calls == 4

            iso_b1 = await client.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": unique_q}],
                },
                headers={
                    "Authorization": f"Bearer {key_b1}",
                    "X-Cache-Safe": "true",
                },
            )
            assert iso_b1.status_code == 200
            assert provider_calls == 5

            # 4. CAC-03: Masked PII must never be cached even with X-Cache-Safe: true.
            for _ in range(2):
                r_masked = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "auto",
                        "messages": [{"role": "user", "content": masked_q}],
                    },
                    headers={
                        "Authorization": f"Bearer {key_a1}",
                        "X-Cache-Safe": "true",
                    },
                )
                assert r_masked.status_code == 200
            assert provider_calls == 7
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()

    assert team_a_id is not None and team_b_id is not None
    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            hit_log = session.scalar(
                select(RequestLog).where(RequestLog.request_id == req_hit)
            )
            assert hit_log is not None
            assert hit_log.cache_status == "hit"
            assert hit_log.cost_bdt == Decimal("0")

            for tid in (team_a_id, team_b_id):
                team = session.scalar(select(Team).where(Team.id == uuid.UUID(tid)))
                if team is not None:
                    session.delete(team)
            session.commit()
    finally:
        engine.dispose()
