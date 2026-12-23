"""Controlled helper calls (embeddings and checkers) under RTE-02."""

import time
import uuid
from decimal import Decimal
from typing import Literal

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.budget import (
    MOCK_INPUT_USD_PER_1M,
    MOCK_OUTPUT_USD_PER_1M,
    compute_cost_bdt,
    estimate_input_tokens,
    reserve_budget,
    settle_reservation,
)
from app.config import Settings
from app.db.models import Team
from app.errors import GatewayError
from app.providers.adapter import (
    AttemptRecord,
    ProviderCallResult,
    ProviderSpec,
    call_provider,
    resolve_provider_candidates,
)
from app.request_log import record_request_log


async def call_helper_provider(
    purpose: Literal["embedding", "checker"],
    requested_model: str,
    texts: list[str],
    *,
    team: Team,
    app_id: uuid.UUID,
    request_id: str,
    settings: Settings,
    session: AsyncSession,
    transport: httpx.AsyncBaseTransport | None = None,
    candidates_override: list[ProviderSpec] | None = None,
) -> ProviderCallResult:
    """Run an embedding or checker call with allowlist, budget, and logging (RTE-02)."""
    started_at = time.monotonic()
    if settings.usd_to_bdt_rate is None or settings.usd_to_bdt_rate <= 0:
        raise GatewayError(status_code=503, code="check_unavailable")

    candidates = (
        candidates_override
        if candidates_override is not None
        else resolve_provider_candidates(requested_model, team)
    )
    messages = [{"role": "user", "content": t} for t in texts]
    est_tokens = estimate_input_tokens(messages)
    max_attempts = 1 + max(0, settings.max_retries)
    single_bdt = compute_cost_bdt(
        est_tokens, settings.max_output_tokens, settings.usd_to_bdt_rate
    )
    reservation = await reserve_budget(
        session, team, f"{request_id}:{purpose}", single_bdt * max_attempts
    )

    attempts: list[AttemptRecord] = []
    status_code = 200
    reject_reason: str | None = None
    cost_bdt = Decimal("0")
    used_model = candidates[0].pinned_model
    prompt_tokens = 0
    completion_tokens = 0

    try:
        call_res = await call_provider(
            requested_model,
            messages,
            team,
            settings,
            transport=transport,
            candidates_override=candidates,
            attempts_out=attempts,
        )
        used_model = call_res.result.model
        prompt_tokens = call_res.result.prompt_tokens
        completion_tokens = call_res.result.completion_tokens
        cost_bdt = compute_cost_bdt(
            prompt_tokens, completion_tokens, settings.usd_to_bdt_rate
        )
        await settle_reservation(session, reservation, cost_bdt)
        return call_res
    except GatewayError as exc:
        status_code = exc.status_code
        reject_reason = exc.code
        cost_bdt = reservation.reserved_bdt
        await settle_reservation(session, reservation, cost_bdt)
        raise
    except Exception:
        status_code = 500
        reject_reason = "internal_error"
        cost_bdt = reservation.reserved_bdt
        await settle_reservation(session, reservation, cost_bdt)
        raise
    finally:
        latency_ms = max(0, int((time.monotonic() - started_at) * 1000))
        await record_request_log(
            session,
            request_id=f"{request_id}:{purpose}",
            team_id=team.id,
            app_id=app_id,
            model=used_model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            latency_ms=latency_ms,
            cost_bdt=cost_bdt,
            input_usd_per_1m=MOCK_INPUT_USD_PER_1M,
            output_usd_per_1m=MOCK_OUTPUT_USD_PER_1M,
            usd_to_bdt_rate=settings.usd_to_bdt_rate,
            cache_status="miss",
            status_code=status_code,
            reject_reason=reject_reason,
            attempts=attempts,
        )
