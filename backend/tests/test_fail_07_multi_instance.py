"""Tests for T36: two gateway instances sharing limits, budgets, and failover."""

import uuid
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import Team
from app.main import create_app


def _ensure_test_db() -> str:
    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    return normalize_database_url(derive_test_database_url(raw_url))


@pytest.mark.integration
@pytest.mark.anyio
async def test_fail_07_two_instances_share_limits_budgets_and_survive_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.limits.checks.time.time", lambda: 1_800_000_050.0)
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    # Tight budget covers 1 small request (~0.002 BDT reserve at rate=100).
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        rate_limit_per_minute=2,
        max_output_tokens=10,
        max_retries=0,
        usd_to_bdt_rate=Decimal("100.00"),
    )
    app_one = create_app(settings)
    app_two = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    tag = uuid.uuid4().hex[:8]
    team_id: str | None = None
    team_budget_id: str | None = None

    try:
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_one),
                base_url="http://inst1",
            ) as client_one,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app_two),
                base_url="http://inst2",
            ) as client_two,
        ):
            team_id = (
                await client_one.post(
                    "/admin/teams",
                    json={
                        "name": f"mi-rate-{tag}",
                        "budget_limit_bdt": "100.000000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                    headers=admin_headers,
                )
            ).json()["id"]
            app_id = (
                await client_one.post(
                    "/admin/apps",
                    json={"team_id": team_id, "name": "mi-app"},
                    headers=admin_headers,
                )
            ).json()["id"]
            raw_key = (
                await client_one.post(
                    "/admin/keys", json={"app_id": app_id}, headers=admin_headers
                )
            ).json()["api_key"]
            headers = {"Authorization": f"Bearer {raw_key}"}

            # 1. Shared rate limit across instance 1 and instance 2 (limit=2/min).
            shared_req_id = str(uuid.uuid4())
            r1 = await client_one.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers={**headers, "X-Request-ID": shared_req_id},
            )
            assert r1.status_code == 200

            # Duplicate X-Request-ID on instance 2 -> 409 already_processed (ACC-09).
            dup = await client_two.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers={**headers, "X-Request-ID": shared_req_id},
            )
            assert dup.status_code == 409

            r2 = await client_two.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers=headers,
            )
            assert r2.status_code == 200

            # 3rd request on instance 2 hits shared rate limit -> 429.
            r3 = await client_two.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers=headers,
            )
            assert r3.status_code == 429

            # 2. Shared budget across instances (separate team with tight budget).
            team_budget_id = (
                await client_one.post(
                    "/admin/teams",
                    json={
                        "name": f"mi-bgt-{tag}",
                        "budget_limit_bdt": "0.003000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                    headers=admin_headers,
                )
            ).json()["id"]
            app_b_id = (
                await client_one.post(
                    "/admin/apps",
                    json={"team_id": team_budget_id, "name": "mi-bgt-app"},
                    headers=admin_headers,
                )
            ).json()["id"]
            key_b = (
                await client_one.post(
                    "/admin/keys", json={"app_id": app_b_id}, headers=admin_headers
                )
            ).json()["api_key"]

            b1 = await client_one.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers={"Authorization": f"Bearer {key_b}"},
            )
            assert b1.status_code == 200

            # Instance 2 sees the updated spent_bdt and rejects with 402.
            b2 = await client_two.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                },
                headers={"Authorization": f"Bearer {key_b}"},
            )
            assert b2.status_code == 402

            # 3. Stopping instance 1 keeps instance 2 serving normally (FAIL-07).
            eng1 = getattr(app_one.state, "db_engine", None)
            if eng1 is not None:
                await eng1.dispose()
                app_one.state.db_engine = None

            assert (await client_two.get("/health")).status_code == 200

            # Separate app on instance 2 succeeds after instance 1 stopped.
            app_c_id = (
                await client_two.post(
                    "/admin/apps",
                    json={"team_id": team_id, "name": "mi-after-stop"},
                    headers=admin_headers,
                )
            ).json()["id"]
            key_c = (
                await client_two.post(
                    "/admin/keys", json={"app_id": app_c_id}, headers=admin_headers
                )
            ).json()["api_key"]
            c1 = await client_two.post(
                "/v1/chat/completions",
                json={
                    "model": "auto",
                    "messages": [{"role": "user", "content": "still up"}],
                },
                headers={"Authorization": f"Bearer {key_c}"},
            )
            assert c1.status_code == 200
    finally:
        for app_inst in (app_one, app_two):
            eng = getattr(app_inst.state, "db_engine", None)
            if eng is not None:
                await eng.dispose()

    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            for tid in (team_id, team_budget_id):
                if tid is not None:
                    team = session.scalar(select(Team).where(Team.id == uuid.UUID(tid)))
                    if team is not None:
                        session.delete(team)
            session.commit()
    finally:
        engine.dispose()
