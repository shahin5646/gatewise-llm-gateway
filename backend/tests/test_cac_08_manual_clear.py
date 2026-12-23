"""Tests for T37: manual cache clearing (CAC-08)."""

import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import Team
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


@pytest.mark.integration
@pytest.mark.anyio
async def test_cac_08_manual_clear_removes_target_cache_only(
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
    tag = uuid.uuid4().hex[:8]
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
            content=f"reply #{provider_calls}",
            prompt_tokens=3,
            completion_tokens=2,
        )

    monkeypatch.setattr(provider_adapter, "call_mock_provider", _counting_mock)
    q = f"What is the wallet limit? {tag}"

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            team_a_id = (
                await client.post(
                    "/admin/teams",
                    json={
                        "name": f"clr-a-{tag}",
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
                        "name": f"clr-b-{tag}",
                        "budget_limit_bdt": "100.000000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                    headers=admin_headers,
                )
            ).json()["id"]

            app_a = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_a_id, "name": "app-a"},
                    headers=admin_headers,
                )
            ).json()["id"]
            app_b = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_b_id, "name": "app-b"},
                    headers=admin_headers,
                )
            ).json()["id"]
            key_a = (
                await client.post(
                    "/admin/keys", json={"app_id": app_a}, headers=admin_headers
                )
            ).json()["api_key"]
            key_b = (
                await client.post(
                    "/admin/keys", json={"app_id": app_b}, headers=admin_headers
                )
            ).json()["api_key"]

            # Seed both caches
            for k in (key_a, key_b):
                r = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "auto",
                        "messages": [{"role": "user", "content": q}],
                    },
                    headers={"Authorization": f"Bearer {k}", "X-Cache-Safe": "true"},
                )
                assert r.status_code == 200
            assert provider_calls == 2

            # App key cannot clear cache (ACC-11)
            denied = await client.post(
                "/admin/cache/clear",
                headers={"Authorization": f"Bearer {key_a}"},
            )
            assert denied.status_code == 401

            # Admin clears team_a cache only
            cleared = await client.post(
                f"/admin/cache/clear?team_id={team_a_id}",
                headers=admin_headers,
            )
            assert cleared.status_code == 200
            assert cleared.json() == {"cleared": True, "scope": "team"}

            # team_b still hits cache (provider_calls stays 2); team_a misses (3)
            hit_b = await client.post(
                "/v1/chat/completions",
                json={"model": "auto", "messages": [{"role": "user", "content": q}]},
                headers={"Authorization": f"Bearer {key_b}", "X-Cache-Safe": "true"},
            )
            assert hit_b.status_code == 200
            assert provider_calls == 2

            miss_a = await client.post(
                "/v1/chat/completions",
                json={"model": "auto", "messages": [{"role": "user", "content": q}]},
                headers={"Authorization": f"Bearer {key_a}", "X-Cache-Safe": "true"},
            )
            assert miss_a.status_code == 200
            assert provider_calls == 3
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()

    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            for tid in (team_a_id, team_b_id):
                if tid is not None:
                    team = session.scalar(select(Team).where(Team.id == uuid.UUID(tid)))
                    if team is not None:
                        session.delete(team)
            session.commit()
    finally:
        engine.dispose()
