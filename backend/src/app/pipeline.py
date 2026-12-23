"""Request pipeline in one function (ORD-01)."""

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.keys import authenticate_app_key
from app.budget import (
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
from app.providers.mock import MockProviderResult, call_mock_provider
from app.replies import check_and_mask_reply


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
    # 1. Key check (ACC-01, ACC-02)
    auth = await authenticate_app_key(auth_header, session)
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
            estimate_bdt = compute_cost_bdt(
                est_input_tokens, effective_max_tokens, settings.usd_to_bdt_rate
            )
            reservation = await reserve_budget(
                session, auth.team, request_id, estimate_bdt
            )

            provider_called = False
            result: MockProviderResult | None = None
            try:
                # 6-8. Injection, cache, routing (not built yet)
                # 9. Provider call (mock provider for M0/M1/M2)
                provider_called = True
                result = await call_mock_provider(payload.model, masked_messages)

                # 10. Reply checks (REP-02)
                checked_content = check_and_mask_reply(result.content, mapping)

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
                await settle_reservation(session, reservation, failure_cost)
                raise

            # 13. Cost settlement (ACC-07)
            billed_bdt = compute_cost_bdt(
                result.prompt_tokens,
                result.completion_tokens,
                settings.usd_to_bdt_rate,
            )
            await settle_reservation(session, reservation, billed_bdt)
            # 14. Log (added in T25)
            await mark_request_succeeded(redis_client, api_key_id, request_id)
        except Exception:
            await release_failed_request_id(redis_client, api_key_id, request_id)
            raise
    finally:
        await redis_client.aclose()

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
