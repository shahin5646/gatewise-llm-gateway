"""Request pipeline in one function (ORD-01)."""

import logging
import time
import uuid
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.keys import authenticate_app_key
from app.budget import (
    MOCK_INPUT_USD_PER_1M,
    MOCK_OUTPUT_USD_PER_1M,
    compute_cost_bdt,
    estimate_input_tokens,
    reserve_budget,
    settle_reservation,
)
from app.config import Settings
from app.errors import GatewayError
from app.limits import (
    acquire_request_id,
    enforce_rate_limit,
    enforce_size_and_output_limits,
    get_redis_client,
    mark_request_succeeded,
    release_failed_request_id,
)
from app.masking import mask_messages, reject_secrets, restore_placeholders
from app.providers.adapter import AttemptRecord, call_provider, resolve_provider_spec
from app.providers.mock import MockProviderResult
from app.replies import validate_reply
from app.request_log import record_request_log

logger = logging.getLogger(__name__)


class ChatMessage(BaseModel):
    """Single chat message."""

    role: Literal["system", "user", "assistant", "tool"]
    content: str | list[Any] | None = None
    tool_calls: list[Any] | None = None


class ChatCompletionRequest(BaseModel):
    """OpenAI-compatible chat completion request (ACC-05)."""

    model: str = "auto"
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    max_tokens: int | None = Field(default=None, ge=1)
    response_format: dict[str, Any] | None = None
    tools: list[Any] | None = None
    tool_choice: Any = None
    functions: list[Any] | None = None


class ChatChoiceMessage(BaseModel):
    role: Literal["assistant"] = "assistant"
    content: str


class ChatChoice(BaseModel):
    index: int = 0
    message: ChatChoiceMessage
    finish_reason: Literal["stop"] = "stop"


class ChatUsage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


class ChatCompletionResponse(BaseModel):
    """OpenAI-compatible chat completion response (ACC-05)."""

    id: str
    object: Literal["chat.completion"] = "chat.completion"
    model: str
    choices: list[ChatChoice]
    usage: ChatUsage


def _extract_text_messages(
    payload: ChatCompletionRequest,
) -> list[dict[str, str]]:
    """Validate text-only format and return plain message dicts (FAIL-05, PII-09)."""
    if (
        payload.stream
        or payload.tools is not None
        or payload.tool_choice is not None
        or payload.functions is not None
    ):
        raise GatewayError(status_code=400, code="unsupported_content")

    text_messages: list[dict[str, str]] = []
    for msg in payload.messages:
        if (
            msg.role == "tool"
            or msg.tool_calls is not None
            or not isinstance(msg.content, str)
        ):
            raise GatewayError(status_code=400, code="unsupported_content")
        text_messages.append({"role": msg.role, "content": msg.content})
    return text_messages


async def run_chat_pipeline(
    auth_header: str,
    payload: ChatCompletionRequest,
    request_id: str,
    body_bytes: int,
    settings: Settings,
    session: AsyncSession,
) -> ChatCompletionResponse:
    """Execute the ORD-01 request pipeline in strict order."""
    started_at = time.monotonic()
    team_id: uuid.UUID | None = None
    app_id: uuid.UUID | None = None
    used_model: str | None = payload.model
    prompt_tokens = 0
    completion_tokens = 0
    cost_bdt = Decimal("0")
    status_code = 200
    reject_reason: str | None = None
    attempts: list[AttemptRecord] = []
    rate_used = (
        settings.usd_to_bdt_rate
        if settings.usd_to_bdt_rate is not None and settings.usd_to_bdt_rate > 0
        else None
    )

    try:
        # 1. Key check (ACC-01, ACC-02)
        auth = await authenticate_app_key(auth_header, session)
        team_id = auth.team.id
        app_id = auth.app.id
        api_key_id = auth.api_key.id

        # 2. Request ID check (ACC-09)
        redis_client = get_redis_client(settings.redis_url)
        try:
            await acquire_request_id(redis_client, api_key_id, request_id)
            try:
                # 3. Limits and format checks (ACC-06, ACC-08, FAIL-05, PII-09)
                effective_max_tokens = enforce_size_and_output_limits(
                    body_bytes, payload.max_tokens, settings
                )
                await enforce_rate_limit(
                    redis_client, auth.app.id, settings.rate_limit_per_minute
                )
                messages = _extract_text_messages(payload)

                # 4. Secret rejection and masking (PII-01..PII-06)
                reject_secrets(messages)
                masked_messages, mapping = mask_messages(messages)

                # 5. Budget reservation (ACC-07, FAIL-04, LOG-05)
                if settings.usd_to_bdt_rate is None or settings.usd_to_bdt_rate <= 0:
                    raise GatewayError(status_code=503, code="check_unavailable")
                est_input_tokens = estimate_input_tokens(masked_messages)
                # ACC-07, RTE-04: reserve for all permitted attempts (1 + MAX_RETRIES).
                max_attempts = 1 + max(0, settings.max_retries)
                single_attempt_bdt = compute_cost_bdt(
                    est_input_tokens, effective_max_tokens, settings.usd_to_bdt_rate
                )
                estimate_bdt = single_attempt_bdt * max_attempts
                reservation = await reserve_budget(
                    session, auth.team, request_id, estimate_bdt
                )

                provider_called = False
                result: MockProviderResult | None = None
                try:
                    # 6-8. Injection, cache, routing (not built yet)
                    # 9. Provider call (RTE-01, RTE-04, RTE-06)
                    spec = resolve_provider_spec(payload.model, auth.team)
                    used_model = spec.pinned_model
                    provider_called = True
                    provider_call = await call_provider(
                        payload.model,
                        masked_messages,
                        auth.team,
                        settings,
                        attempts_out=attempts,
                    )
                    result = provider_call.result
                    prompt_tokens = result.prompt_tokens
                    completion_tokens = result.completion_tokens
                    used_model = result.model

                    # 10. Reply checks (REP-01, REP-02, REP-03, FAIL-01)
                    require_json = (
                        payload.response_format is not None
                        and payload.response_format.get("type") == "json_object"
                    )
                    checked_content = validate_reply(
                        result, mapping, require_json=require_json
                    )

                    # 11. Cache save (not built yet)
                    # 12. Restore placeholders (PII-05, PII-06)
                    restored_content = restore_placeholders(checked_content, mapping)
                except Exception:
                    # ACC-07, ORD-02: settle 0 only before provider call; settle billed
                    # usage if known, otherwise settle full reserved amount.
                    if result is not None:
                        failure_cost = compute_cost_bdt(
                            result.prompt_tokens,
                            result.completion_tokens,
                            settings.usd_to_bdt_rate,
                        )
                    elif provider_called:
                        failure_cost = reservation.reserved_bdt
                    else:
                        failure_cost = Decimal("0")
                    cost_bdt = failure_cost
                    await settle_reservation(session, reservation, failure_cost)
                    raise

                # 13. Cost settlement (ACC-07)
                billed_bdt = compute_cost_bdt(
                    result.prompt_tokens,
                    result.completion_tokens,
                    settings.usd_to_bdt_rate,
                )
                cost_bdt = billed_bdt
                await settle_reservation(session, reservation, billed_bdt)
                await mark_request_succeeded(redis_client, api_key_id, request_id)
            except Exception:
                await release_failed_request_id(redis_client, api_key_id, request_id)
                raise
        finally:
            await redis_client.aclose()
    except GatewayError as exc:
        status_code = exc.status_code
        reject_reason = exc.code
        raise
    except Exception:
        status_code = 500
        reject_reason = "internal_error"
        raise
    finally:
        # 14. Request, attempt, and rejection log without text (LOG-01..LOG-05).
        latency_ms = max(0, int((time.monotonic() - started_at) * 1000))
        try:
            await record_request_log(
                session,
                request_id=request_id,
                team_id=team_id,
                app_id=app_id,
                model=used_model,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                latency_ms=latency_ms,
                cost_bdt=cost_bdt,
                input_usd_per_1m=MOCK_INPUT_USD_PER_1M
                if rate_used is not None
                else None,
                output_usd_per_1m=MOCK_OUTPUT_USD_PER_1M
                if rate_used is not None
                else None,
                usd_to_bdt_rate=rate_used,
                cache_status="miss",
                status_code=status_code,
                reject_reason=reject_reason,
                attempts=attempts,
            )
        except Exception as exc:
            # PII-07: log request_id and exc_type only; keep settled 200 reply.
            logger.error(
                "request_log_failed request_id=%s exc_type=%s",
                request_id,
                type(exc).__name__,
            )

    total_tokens = result.prompt_tokens + result.completion_tokens
    return ChatCompletionResponse(
        id=f"chatcmpl-{request_id}",
        model=result.model,
        choices=[
            ChatChoice(
                message=ChatChoiceMessage(content=restored_content),
            )
        ],
        usage=ChatUsage(
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            total_tokens=total_tokens,
        ),
    )
