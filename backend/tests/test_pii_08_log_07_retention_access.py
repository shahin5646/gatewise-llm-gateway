"""Tests for T26: PII-08 access controls and LOG-07 log retention purge."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.budget import reserve_budget
from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import ProviderAttempt, RequestLog, Team
from app.request_log import purge_expired_logs

REPO_ROOT = Path(__file__).resolve().parents[2]


def _ensure_test_db() -> str:
    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    return normalize_database_url(derive_test_database_url(raw_url))


def test_log_07_rejects_retention_days_below_31() -> None:
    assert Settings(log_retention_days=31).log_retention_days == 31
    assert Settings().log_retention_days == 90

    for invalid in (30, 1, 0, -5):
        with pytest.raises(ValidationError):
            Settings(log_retention_days=invalid)


def test_pii_08_compose_binds_localhost_and_requires_credentials() -> None:
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    for required in (
        "127.0.0.1:5432:5432",
        "127.0.0.1:6379:6379",
        "127.0.0.1:6333:6333",
        "127.0.0.1:3000:3000",
        "POSTGRES_PASSWORD:?",
        "REDIS_PASSWORD:?",
        "QDRANT_API_KEY:?",
    ):
        assert required in compose


@pytest.mark.integration
@pytest.mark.anyio
async def test_log_07_purge_deletes_older_keeps_newer_and_skips_unsettled() -> None:
    test_url = _ensure_test_db()
    async_engine = create_async_engine(normalize_database_url(test_url))
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)

    now_utc = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    cutoff = now_utc - timedelta(days=90)
    team_id = uuid.uuid4()
    req_older = f"older-{uuid.uuid4()}"
    req_newer = f"newer-{uuid.uuid4()}"
    req_unsettled = f"unsettled-{uuid.uuid4()}"

    try:
        async with session_factory() as session:
            team = Team(
                id=team_id,
                name=f"ret-{uuid.uuid4().hex[:8]}",
                budget_limit_bdt=Decimal("50.000000"),
                allowed_providers=["mock"],
                allowed_models=["mock-model"],
            )
            session.add(team)
            await session.commit()

            await reserve_budget(
                session, team, req_unsettled, Decimal("1.000000"), at_utc=now_utc
            )

            rows = [
                (req_older, cutoff - timedelta(seconds=1)),
                (req_newer, cutoff + timedelta(seconds=1)),
                (req_unsettled, cutoff - timedelta(days=5)),
            ]
            for req_id, created_at in rows:
                log_id = uuid.uuid4()
                session.add(
                    RequestLog(
                        id=log_id,
                        request_id=req_id,
                        team_id=team_id,
                        model="mock-model",
                        prompt_tokens=1,
                        completion_tokens=1,
                        latency_ms=1,
                        cost_bdt=Decimal("0.010000"),
                        cache_status="miss",
                        status_code=200,
                        created_at=created_at,
                    )
                )
                await session.flush()
                session.add(
                    ProviderAttempt(
                        id=uuid.uuid4(),
                        request_log_id=log_id,
                        request_id=req_id,
                        provider="mock",
                        model="mock-model",
                        attempt_number=1,
                        outcome="success",
                        status_code=200,
                        prompt_tokens=1,
                        completion_tokens=1,
                        created_at=created_at,
                    )
                )
            await session.commit()

            deleted = await purge_expired_logs(session, 90, now_utc=now_utc)
            assert deleted == 1

            assert (
                await session.scalar(
                    select(RequestLog).where(RequestLog.request_id == req_older)
                )
                is None
            )
            assert (
                await session.scalar(
                    select(ProviderAttempt).where(
                        ProviderAttempt.request_id == req_older
                    )
                )
                is None
            )
            assert (
                await session.scalar(
                    select(RequestLog).where(RequestLog.request_id == req_newer)
                )
                is not None
            )
            assert (
                await session.scalar(
                    select(RequestLog).where(RequestLog.request_id == req_unsettled)
                )
                is not None
            )
    finally:
        async with session_factory() as session:
            for req_id in (req_newer, req_unsettled):
                row = await session.scalar(
                    select(RequestLog).where(RequestLog.request_id == req_id)
                )
                if row is not None:
                    await session.delete(row)
            team_obj = await session.get(Team, team_id)
            if team_obj is not None:
                await session.delete(team_obj)
            await session.commit()
        await async_engine.dispose()
