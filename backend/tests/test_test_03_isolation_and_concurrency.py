"""Tests for TEST-03: team/app isolation, request-ID scoping, concurrent restore."""

import asyncio
import uuid
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import BudgetPeriod, RequestLog, Team
from app.main import create_app
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult


def _ensure_test_db() -> str:
    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    return normalize_database_url(derive_test_database_url(raw_url))


@pytest.mark.integration
@pytest.mark.anyio
async def test_test_03_team_app_isolation_and_same_request_id_across_apps() -> None:
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        usd_to_bdt_rate=Decimal("100.00"),
    )
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_a_name = f"iso-a-{uuid.uuid4().hex[:8]}"
    team_b_name = f"iso-b-{uuid.uuid4().hex[:8]}"
    team_a_id: str | None = None
    team_b_id: str | None = None
    shared_req_id = str(uuid.uuid4())

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            team_a_id = (
                await client.post(
                    "/admin/teams",
                    json={
                        "name": team_a_name,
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
                        "name": team_b_name,
                        "budget_limit_bdt": "100.000000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                    headers=admin_headers,
                )
            ).json()["id"]

            app_a_id = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_a_id, "name": "app-a"},
                    headers=admin_headers,
                )
            ).json()["id"]
            app_b_id = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_b_id, "name": "app-b"},
                    headers=admin_headers,
                )
            ).json()["id"]

            key_a = (
                await client.post(
                    "/admin/keys", json={"app_id": app_a_id}, headers=admin_headers
                )
            ).json()["api_key"]
            key_b = (
                await client.post(
                    "/admin/keys", json={"app_id": app_b_id}, headers=admin_headers
                )
            ).json()["api_key"]

            resp_a, resp_b = await asyncio.gather(
                client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "auto",
                        "messages": [{"role": "user", "content": "Hello from A"}],
                    },
                    headers={
                        "Authorization": f"Bearer {key_a}",
                        "X-Request-ID": shared_req_id,
                    },
                ),
                client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "auto",
                        "messages": [{"role": "user", "content": "Hello from B"}],
                    },
                    headers={
                        "Authorization": f"Bearer {key_b}",
                        "X-Request-ID": shared_req_id,
                    },
                ),
            )
            assert resp_a.status_code == 200
            assert resp_b.status_code == 200
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()

    assert team_a_id is not None and team_b_id is not None
    engine = create_engine(test_url)
    try:
        with Session(engine) as session:
            period_a = session.scalar(
                select(BudgetPeriod).where(BudgetPeriod.team_id == uuid.UUID(team_a_id))
            )
            period_b = session.scalar(
                select(BudgetPeriod).where(BudgetPeriod.team_id == uuid.UUID(team_b_id))
            )
            assert period_a is not None and period_a.spent_bdt > Decimal("0")
            assert period_b is not None and period_b.spent_bdt > Decimal("0")

            logs = list(
                session.scalars(
                    select(RequestLog).where(RequestLog.request_id == shared_req_id)
                )
            )
            assert len(logs) == 2
            pairs = {(log.team_id, log.app_id) for log in logs}
            assert pairs == {
                (uuid.UUID(team_a_id), uuid.UUID(app_a_id)),
                (uuid.UUID(team_b_id), uuid.UUID(app_b_id)),
            }

            for tid in (team_a_id, team_b_id):
                team = session.scalar(select(Team).where(Team.id == uuid.UUID(tid)))
                if team is not None:
                    session.delete(team)
            session.commit()
    finally:
        engine.dispose()


@pytest.mark.integration
@pytest.mark.anyio
async def test_test_03_concurrent_requests_restore_only_own_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_url = _ensure_test_db()
    admin_token = "test-admin-secret-value"
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        usd_to_bdt_rate=Decimal("100.00"),
    )
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_name = f"conc-{uuid.uuid4().hex[:8]}"
    team_id: str | None = None

    async def _echo_provider(
        model: str, messages: list[dict[str, str]]
    ) -> MockProviderResult:
        # Yield to interleave concurrent requests in flight.
        await asyncio.sleep(0.02)
        user_msg = next(m["content"] for m in messages if m["role"] == "user")
        return MockProviderResult(
            model=model,
            content=f"Echo: {user_msg}",
            prompt_tokens=4,
            completion_tokens=4,
        )

    monkeypatch.setattr(provider_adapter, "call_mock_provider", _echo_provider)

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            team_id = (
                await client.post(
                    "/admin/teams",
                    json={
                        "name": team_name,
                        "budget_limit_bdt": "100.000000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                    headers=admin_headers,
                )
            ).json()["id"]
            app_id = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_id, "name": "conc-app"},
                    headers=admin_headers,
                )
            ).json()["id"]
            raw_key = (
                await client.post(
                    "/admin/keys", json={"app_id": app_id}, headers=admin_headers
                )
            ).json()["api_key"]

            items = [
                (f"013000000{idx:02d}", f"user{idx:04d}@example.com")
                for idx in range(1, 11)
            ]
            responses = await asyncio.gather(
                *[
                    client.post(
                        "/v1/chat/completions",
                        json={
                            "model": "auto",
                            "messages": [
                                {
                                    "role": "user",
                                    "content": f"Call {phone} or email {email}",
                                }
                            ],
                        },
                        headers={"Authorization": f"Bearer {raw_key}"},
                    )
                    for phone, email in items
                ]
            )

            for idx, (phone, email) in enumerate(items):
                resp = responses[idx]
                assert resp.status_code == 200
                reply = resp.json()["choices"][0]["message"]["content"]
                assert phone in reply
                assert email in reply
                for other_idx, (other_phone, other_email) in enumerate(items):
                    if other_idx != idx:
                        assert other_phone not in reply
                        assert other_email not in reply
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()

    if team_id is not None:
        engine = create_engine(test_url)
        try:
            with Session(engine) as session:
                team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
                if team is not None:
                    session.delete(team)
                    session.commit()
        finally:
            engine.dispose()
