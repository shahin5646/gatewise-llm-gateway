"""Atomic PostgreSQL budget reservations in BDT (ACC-07, FAIL-04, LOG-06)."""

import logging
import math
import uuid
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.db.models import BudgetPeriod, BudgetReservation, Team
from app.errors import GatewayError

logger = logging.getLogger(__name__)

DHAKA_TZ = ZoneInfo("Asia/Dhaka")
MONEY_QUANT = Decimal("0.000001")
ONE_MILLION = Decimal("1000000")
ABANDONED_SWEEP_MAX_AGE_SECONDS = 120

# Invented mock-model test prices (USD per 1M tokens) per docs/architecture.md.
MOCK_INPUT_USD_PER_1M = Decimal("1.00")
MOCK_OUTPUT_USD_PER_1M = Decimal("2.00")


def dhaka_period_key(at_utc: datetime | None = None) -> str:
    """Return YYYY-MM calendar month in Asia/Dhaka time (LOG-06)."""
    current = at_utc if at_utc is not None else datetime.now(UTC)
    return current.astimezone(DHAKA_TZ).strftime("%Y-%m")


def estimate_input_tokens(messages: list[dict[str, str]]) -> int:
    """Upper-bound input token estimate across system, history, and Bangla text."""
    # Every BPE token is >= 1 UTF-8 byte; +4 per message covers framing tokens.
    return sum(len(m["content"].encode("utf-8")) + 4 for m in messages)


def compute_cost_bdt(
    input_tokens: int,
    output_tokens: int,
    usd_to_bdt_rate: Decimal,
    input_usd_per_1m: Decimal = MOCK_INPUT_USD_PER_1M,
    output_usd_per_1m: Decimal = MOCK_OUTPUT_USD_PER_1M,
) -> Decimal:
    """Compute exact BDT cost using Decimal with 6 decimal places."""
    input_usd = (Decimal(input_tokens) * input_usd_per_1m) / ONE_MILLION
    output_usd = (Decimal(output_tokens) * output_usd_per_1m) / ONE_MILLION
    total_bdt = (input_usd + output_usd) * usd_to_bdt_rate
    return total_bdt.quantize(MONEY_QUANT, rounding=ROUND_HALF_UP)


async def reserve_budget(
    session: AsyncSession,
    team: Team,
    request_id: str,
    estimate_bdt: Decimal,
    at_utc: datetime | None = None,
) -> BudgetReservation:
    """Atomically reserve worst-case cost in PostgreSQL (ACC-07, FAIL-04)."""
    period_key = dhaka_period_key(at_utc)
    ensure_stmt = (
        pg_insert(BudgetPeriod)
        .values(
            id=uuid.uuid4(),
            team_id=team.id,
            period_key=period_key,
            spent_bdt=Decimal("0"),
            reserved_bdt=Decimal("0"),
        )
        .on_conflict_do_nothing(constraint="uq_budget_periods_team_period")
    )
    reserve_stmt = (
        update(BudgetPeriod)
        .where(
            BudgetPeriod.team_id == team.id,
            BudgetPeriod.period_key == period_key,
            (BudgetPeriod.spent_bdt + BudgetPeriod.reserved_bdt + estimate_bdt)
            <= team.budget_limit_bdt,
        )
        .values(reserved_bdt=BudgetPeriod.reserved_bdt + estimate_bdt)
        .returning(BudgetPeriod.id)
    )
    try:
        await session.execute(ensure_stmt)
        period_id = (await session.execute(reserve_stmt)).scalar_one_or_none()
        if period_id is None:
            await session.rollback()
            raise GatewayError(status_code=402, code="budget_exceeded")

        reservation = BudgetReservation(
            team_id=team.id,
            period_id=period_id,
            request_id=request_id,
            reserved_bdt=estimate_bdt,
            status="reserved",
        )
        session.add(reservation)
        await session.commit()
        return reservation
    except GatewayError:
        raise
    except (SQLAlchemyError, OSError) as exc:
        # FAIL-01/FAIL-03: fail closed with 503 without leaking DB details.
        try:
            await session.rollback()
        except (SQLAlchemyError, OSError):
            pass
        logger.error(
            "budget_db_unavailable request_id=%s exc_type=%s",
            request_id,
            type(exc).__name__,
        )
        raise GatewayError(status_code=503, code="check_unavailable") from None


async def settle_reservation(
    session: AsyncSession,
    reservation: BudgetReservation,
    billed_bdt: Decimal,
) -> None:
    """Release reserved amount and record actual billed BDT cost (ACC-07)."""
    claim_reserved = (
        update(BudgetReservation)
        .where(
            BudgetReservation.id == reservation.id,
            BudgetReservation.status == "reserved",
        )
        .values(status="settled")
        .returning(BudgetReservation.id)
    )
    claimed_reserved = (await session.execute(claim_reserved)).scalar_one_or_none()
    if claimed_reserved is not None:
        await session.execute(
            update(BudgetPeriod)
            .where(BudgetPeriod.id == reservation.period_id)
            .values(
                reserved_bdt=BudgetPeriod.reserved_bdt - reservation.reserved_bdt,
                spent_bdt=BudgetPeriod.spent_bdt + billed_bdt,
            )
        )
        if not (
            isinstance(getattr(session, "info", None), dict)
            and session.info.get("_defer_commit")
        ):
            await session.commit()
        return

    # If the sweeper already released reserved_bdt, record spent_bdt once without
    # subtracting reserved_bdt again.
    claim_released = (
        update(BudgetReservation)
        .where(
            BudgetReservation.id == reservation.id,
            BudgetReservation.status == "released",
        )
        .values(status="settled")
        .returning(BudgetReservation.id)
    )
    claimed_released = (await session.execute(claim_released)).scalar_one_or_none()
    if claimed_released is not None:
        await session.execute(
            update(BudgetPeriod)
            .where(BudgetPeriod.id == reservation.period_id)
            .values(spent_bdt=BudgetPeriod.spent_bdt + billed_bdt)
        )
        if not (
            isinstance(getattr(session, "info", None), dict)
            and session.info.get("_defer_commit")
        ):
            await session.commit()


async def release_abandoned_reservations(
    session: AsyncSession,
    older_than: datetime,
) -> int:
    """Release stale in-flight reservations left behind by a crash (ACC-07)."""
    stale_stmt = select(BudgetReservation).where(
        BudgetReservation.status == "reserved",
        BudgetReservation.created_at < older_than,
    )
    stale_rows = list((await session.scalars(stale_stmt)).all())
    released_count = 0
    for reservation in stale_rows:
        claim_stmt = (
            update(BudgetReservation)
            .where(
                BudgetReservation.id == reservation.id,
                BudgetReservation.status == "reserved",
            )
            .values(status="released")
            .returning(BudgetReservation.id)
        )
        if (await session.execute(claim_stmt)).scalar_one_or_none() is not None:
            await session.execute(
                update(BudgetPeriod)
                .where(BudgetPeriod.id == reservation.period_id)
                .values(
                    reserved_bdt=BudgetPeriod.reserved_bdt - reservation.reserved_bdt
                )
            )
            released_count += 1
    if released_count:
        await session.commit()
    return released_count


def total_provider_timeout_seconds(settings: Settings) -> float:
    """Return total max seconds a request may spend in provider attempts."""
    max_attempts = 1 + max(0, settings.max_retries)
    return settings.provider_timeout_seconds * max_attempts


def validate_abandoned_max_age_minutes(
    max_age_minutes: int,
    settings: Settings,
) -> int:
    """Reject max_age_minutes <= 0 or shorter than total provider timeout."""
    if max_age_minutes <= 0 or max_age_minutes * 60 < total_provider_timeout_seconds(
        settings
    ):
        raise GatewayError(status_code=400, code="invalid_request")
    return max_age_minutes


async def sweep_abandoned_reservations(
    session_factory: async_sessionmaker[AsyncSession],
    settings: Settings,
    *,
    now_utc: datetime | None = None,
) -> int:
    """Run one automatic abandoned-reservation release pass (ACC-07)."""
    max_age_seconds = max(
        ABANDONED_SWEEP_MAX_AGE_SECONDS,
        math.ceil(total_provider_timeout_seconds(settings)),
    )
    cutoff = (now_utc or datetime.now(UTC)) - timedelta(seconds=max_age_seconds)
    async with session_factory() as session:
        return await release_abandoned_reservations(session, cutoff)
