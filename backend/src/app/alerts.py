"""Alert evaluation for budget, error rate, and provider failures (LOG-09)."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.budget import dhaka_period_key
from app.config import Settings
from app.db.models import (
    AlertEvent,
    BudgetPeriod,
    ProviderAttempt,
    RequestLog,
    Team,
)


class AlertItem(BaseModel):
    """Alert payload containing only safe operational metadata (LOG-09, PII-07)."""

    alert_type: str
    scope: str
    message: str


async def evaluate_alerts(
    session: AsyncSession,
    settings: Settings,
    *,
    now_utc: datetime | None = None,
) -> list[AlertItem]:
    """Evaluate budget, 5xx error-rate, and provider-failure alerts (LOG-09)."""
    current_utc = now_utc if now_utc is not None else datetime.now(UTC)
    alerts: list[AlertItem] = []

    # 1. Budget nearly used (spent + reserved >= BUDGET_ALERT_PERCENT), once/team/month.
    period_key = dhaka_period_key(current_utc)
    budget_rows = (
        await session.execute(
            select(Team, BudgetPeriod)
            .join(BudgetPeriod, BudgetPeriod.team_id == Team.id)
            .where(BudgetPeriod.period_key == period_key)
        )
    ).all()
    for team, period in budget_rows:
        used_bdt = period.spent_bdt + period.reserved_bdt
        if used_bdt * Decimal("100") >= team.budget_limit_bdt * Decimal(
            settings.budget_alert_percent
        ):
            stmt = (
                pg_insert(AlertEvent)
                .values(
                    id=uuid.uuid4(),
                    alert_type="budget_nearly_used",
                    scope_key=f"{team.id}:{period_key}",
                )
                .on_conflict_do_nothing(constraint="uq_alert_events_type_scope")
                .returning(AlertEvent.id)
            )
            inserted = (await session.execute(stmt)).scalar_one_or_none()
            if inserted is not None:
                alerts.append(
                    AlertItem(
                        alert_type="budget_nearly_used",
                        scope=f"{team.name}:{period_key}",
                        message=(
                            f"Team {team.name} reached "
                            f"{settings.budget_alert_percent}% of monthly budget."
                        ),
                    )
                )
    await session.commit()

    # 2. Server/provider error rate >= ERROR_RATE_ALERT_PERCENT over 5m (>= 20 reqs).
    window_start = current_utc - timedelta(minutes=5)
    total_reqs = int(
        (
            await session.scalar(
                select(func.count(RequestLog.id)).where(
                    RequestLog.created_at >= window_start
                )
            )
        )
        or 0
    )
    server_errors = int(
        (
            await session.scalar(
                select(func.count(RequestLog.id)).where(
                    RequestLog.created_at >= window_start,
                    RequestLog.status_code >= 500,
                )
            )
        )
        or 0
    )
    if (
        total_reqs >= 20
        and server_errors * 100 >= total_reqs * settings.error_rate_alert_percent
    ):
        alerts.append(
            AlertItem(
                alert_type="high_error_rate",
                scope="gateway:5m",
                message=(
                    f"Server/provider error rate is {server_errors}/{total_reqs} "
                    "in the last 5 minutes."
                ),
            )
        )

    # 3. Provider failures >= PROVIDER_FAILURE_ALERT_COUNT per provider in 5m.
    fail_rows = (
        await session.execute(
            select(ProviderAttempt.provider, func.count(ProviderAttempt.id))
            .where(
                ProviderAttempt.created_at >= window_start,
                ProviderAttempt.outcome.notin_(("success", "circuit_open_skipped")),
            )
            .group_by(ProviderAttempt.provider)
        )
    ).all()
    for provider_name, fail_count in fail_rows:
        if int(fail_count) >= settings.provider_failure_alert_count:
            alerts.append(
                AlertItem(
                    alert_type="provider_failures",
                    scope=str(provider_name),
                    message=(
                        f"Provider {provider_name} recorded {int(fail_count)} "
                        "failed attempts in the last 5 minutes."
                    ),
                )
            )

    return alerts
