"""Database request and provider-attempt logging (LOG-01..LOG-05)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy import delete, select
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import BudgetReservation, ProviderAttempt, RequestLog
from app.providers.adapter import AttemptRecord


async def record_request_log(
    session: AsyncSession,
    *,
    request_id: str,
    team_id: uuid.UUID | None,
    app_id: uuid.UUID | None,
    model: str | None,
    prompt_tokens: int,
    completion_tokens: int,
    latency_ms: int,
    cost_bdt: Decimal,
    input_usd_per_1m: Decimal | None,
    output_usd_per_1m: Decimal | None,
    usd_to_bdt_rate: Decimal | None,
    cache_status: str,
    status_code: int,
    reject_reason: str | None,
    attempts: list[AttemptRecord],
    injection_status: str = "clean",
) -> None:
    """Persist one request_logs row and its provider_attempts without any text."""
    log_id = uuid.uuid4()
    log_row = RequestLog(
        id=log_id,
        request_id=request_id,
        team_id=team_id,
        app_id=app_id,
        model=model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        latency_ms=latency_ms,
        cost_bdt=cost_bdt,
        input_usd_per_1m=input_usd_per_1m,
        output_usd_per_1m=output_usd_per_1m,
        usd_to_bdt_rate=usd_to_bdt_rate,
        cache_status=cache_status,
        injection_status=injection_status,
        status_code=status_code,
        reject_reason=reject_reason,
    )
    session.add(log_row)
    await session.flush()
    for attempt in attempts:
        session.add(
            ProviderAttempt(
                id=uuid.uuid4(),
                request_log_id=log_id,
                request_id=request_id,
                provider=attempt.provider,
                model=attempt.model,
                attempt_number=attempt.attempt,
                outcome=attempt.outcome,
                status_code=attempt.status_code,
                prompt_tokens=attempt.prompt_tokens,
                completion_tokens=attempt.completion_tokens,
            )
        )
    if attempts:
        await session.flush()
    if not (
        isinstance(getattr(session, "info", None), dict)
        and session.info.get("_defer_commit")
    ):
        await session.commit()


async def purge_expired_logs(
    session: AsyncSession,
    retention_days: int,
    *,
    now_utc: datetime | None = None,
) -> int:
    """Delete expired request_logs (cascading provider_attempts) in UTC (LOG-07)."""
    if retention_days < 31:
        raise ValueError("retention_days must be at least 31")
    cutoff = (now_utc or datetime.now(UTC)) - timedelta(days=retention_days)
    # Skip requests still running or with unsettled budget reservations.
    unsettled_request_ids = select(BudgetReservation.request_id).where(
        BudgetReservation.status == "reserved"
    )
    stmt = delete(RequestLog).where(
        RequestLog.created_at < cutoff,
        ~RequestLog.request_id.in_(unsettled_request_ids),
    )
    result = await session.execute(stmt)
    await session.commit()
    if isinstance(result, CursorResult):
        return int(result.rowcount or 0)
    return 0


async def run_log_retention_purge(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    now_utc: datetime | None = None,
) -> int:
    """Execute one scheduled log-retention purge pass (LOG-07)."""
    async with session_factory() as session:
        return await purge_expired_logs(
            session, settings.log_retention_days, now_utc=now_utc
        )
