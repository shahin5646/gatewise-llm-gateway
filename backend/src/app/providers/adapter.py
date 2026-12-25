"""Provider adapter with TLS, allowlists, pinned models, retry and timeout caps."""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel
from redis.asyncio import Redis

from app.budget.service import estimate_input_tokens
from app.config import Settings
from app.db.models import Team
from app.errors import GatewayError
from app.providers.circuit_breaker import (
    is_circuit_open,
    record_provider_failure,
    record_provider_success,
)
from app.providers.mock import MockProviderResult, call_mock_provider

KNOWN_PROVIDERS: frozenset[str] = frozenset(
    {"mock", "mock-backup", "groq", "openai", "anthropic", "gemini", "local"}
)

_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


class ProviderSpec(BaseModel):
    """Pinned model specification for a provider (RTE-06)."""

    provider: str
    pinned_model: str
    endpoint_url: str = ""
    input_usd_per_1m: Decimal = Decimal("1.00")
    output_usd_per_1m: Decimal = Decimal("2.00")
    reasoning_effort: str | None = None


# RTE-06: pin exact model versions rather than floating aliases.
# Mock prices below are invented test values, not real provider prices.
PINNED_MODELS: dict[str, ProviderSpec] = {
    "mock-model": ProviderSpec(
        provider="mock",
        pinned_model="mock-model",
        endpoint_url="",
        input_usd_per_1m=Decimal("1.00"),
        output_usd_per_1m=Decimal("2.00"),
    ),
    "mock-strong": ProviderSpec(
        provider="mock",
        pinned_model="mock-strong",
        endpoint_url="",
        input_usd_per_1m=Decimal("5.00"),
        output_usd_per_1m=Decimal("15.00"),
    ),
    "mock-backup": ProviderSpec(
        provider="mock-backup",
        pinned_model="mock-backup",
        endpoint_url="",
        input_usd_per_1m=Decimal("1.00"),
        output_usd_per_1m=Decimal("2.00"),
    ),
    "openai/gpt-oss-20b": ProviderSpec(
        provider="groq",
        pinned_model="openai/gpt-oss-20b",
        endpoint_url="",
        # Price per 1M tokens; see https://console.groq.com/docs/model/openai/gpt-oss-20b.
        input_usd_per_1m=Decimal("0.17"),
        output_usd_per_1m=Decimal("0.36"),
        reasoning_effort="low",
    ),
}


class AttemptRecord(BaseModel):
    """Outcome of a single provider attempt (RTE-04, LOG-03)."""

    provider: str
    model: str
    attempt: int
    outcome: str
    status_code: int | None = None
    prompt_tokens: int = 0
    completion_tokens: int = 0
    may_have_reached_provider: bool = False


class ProviderCallResult(BaseModel):
    """Provider completion along with every attempt recorded."""

    result: MockProviderResult
    attempts: list[AttemptRecord]


def validate_allowed_providers(providers: list[str]) -> list[str]:
    """Validate and deduplicate allowed_providers for team creation (RTE-01)."""
    if not providers:
        raise GatewayError(status_code=400, code="invalid_request")
    deduped: list[str] = []
    for item in providers:
        if item not in KNOWN_PROVIDERS:
            raise GatewayError(status_code=400, code="invalid_request")
        if item not in deduped:
            deduped.append(item)
    return deduped


def validate_allowed_models(models: list[str]) -> list[str]:
    """Validate and deduplicate allowed_models for team creation (RTE-01, RTE-06)."""
    if not models:
        raise GatewayError(status_code=400, code="invalid_request")
    deduped: list[str] = []
    for item in models:
        if item not in PINNED_MODELS:
            raise GatewayError(status_code=400, code="invalid_request")
        if item not in deduped:
            deduped.append(item)
    return deduped


def validate_provider_url(url: str) -> str:
    """Require HTTPS for remote provider endpoints (ACC-04)."""
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.netloc:
        return url
    if parts.scheme == "http" and parts.hostname in _LOCAL_HOSTS:
        return url
    raise GatewayError(status_code=503, code="providers_unavailable")


def resolve_provider_spec(requested_model: str, team: Team) -> ProviderSpec:
    """Resolve requested model to a pinned spec for this team (RTE-01, RTE-06)."""
    if requested_model == "auto":
        for candidate in team.allowed_models:
            spec = PINNED_MODELS.get(candidate)
            if spec is not None and spec.provider in team.allowed_providers:
                return spec
        raise GatewayError(status_code=400, code="model_not_allowed")

    spec = PINNED_MODELS.get(requested_model)
    if (
        spec is None
        or spec.pinned_model not in team.allowed_models
        or spec.provider not in team.allowed_providers
    ):
        raise GatewayError(status_code=400, code="model_not_allowed")
    return spec


def _spec_with_config(spec: ProviderSpec, settings: Settings | None) -> ProviderSpec:
    """Attach config-driven endpoint URL and notional pricing to a spec."""
    if settings is None:
        return spec
    endpoint_url = spec.endpoint_url
    if not endpoint_url:
        if spec.provider == "groq" and settings.groq_base_url:
            endpoint_url = f"{settings.groq_base_url.rstrip('/')}/chat/completions"
        elif spec.provider == "openai" and settings.openai_base_url:
            endpoint_url = f"{settings.openai_base_url.rstrip('/')}/chat/completions"
    if spec.provider == "groq":
        return spec.model_copy(
            update={
                "endpoint_url": endpoint_url,
                "input_usd_per_1m": settings.groq_input_usd_per_1m,
                "output_usd_per_1m": settings.groq_output_usd_per_1m,
            }
        )
    if endpoint_url != spec.endpoint_url:
        return spec.model_copy(update={"endpoint_url": endpoint_url})
    return spec


def get_model_prices(
    model_name: str, settings: Settings | None = None
) -> tuple[Decimal, Decimal]:
    """Return (input_usd_per_1m, output_usd_per_1m) for a pinned model."""
    spec = PINNED_MODELS.get(model_name)
    if spec is None:
        return Decimal("1.00"), Decimal("2.00")
    configured = _spec_with_config(spec, settings)
    return configured.input_usd_per_1m, configured.output_usd_per_1m


def max_allowed_model_prices(
    team: Team, settings: Settings | None = None
) -> tuple[Decimal, Decimal]:
    """Return max (input, output) USD/1M prices across team's allowed models."""
    max_in = Decimal("0")
    max_out = Decimal("0")
    for model_name in team.allowed_models:
        spec = PINNED_MODELS.get(model_name)
        if spec is not None and spec.provider in team.allowed_providers:
            configured = _spec_with_config(spec, settings)
            max_in = max(max_in, configured.input_usd_per_1m)
            max_out = max(max_out, configured.output_usd_per_1m)
    if max_in == 0 and max_out == 0:
        return Decimal("1.00"), Decimal("2.00")
    return max_in, max_out


def effective_output_tokens_for_spec(
    spec: ProviderSpec, requested_max_tokens: int, settings: Settings
) -> int:
    """Return the provider-capped output token limit for one spec."""
    if spec.provider == "groq":
        return min(requested_max_tokens, settings.groq_max_output_tokens)
    return requested_max_tokens


def effective_reservation_output_tokens(
    requested_model: str,
    team: Team,
    requested_max_tokens: int,
    settings: Settings,
) -> int:
    """Return worst-case output token cap for budget reservation."""
    if requested_model != "auto":
        spec = PINNED_MODELS.get(requested_model)
        if spec is not None:
            return effective_output_tokens_for_spec(
                spec, requested_max_tokens, settings
            )
        return requested_max_tokens
    allowed_specs = [
        PINNED_MODELS[m]
        for m in team.allowed_models
        if m in PINNED_MODELS and PINNED_MODELS[m].provider in team.allowed_providers
    ]
    if allowed_specs and all(s.provider == "groq" for s in allowed_specs):
        return min(requested_max_tokens, settings.groq_max_output_tokens)
    return requested_max_tokens


def input_token_overhead_for_provider(provider: str, settings: Settings) -> int:
    """Return configured hidden-prompt-token overhead for a provider."""
    if provider == "groq":
        return settings.groq_input_token_overhead
    if provider == "openai":
        return settings.openai_input_token_overhead
    return 0


def effective_reservation_input_tokens(
    requested_model: str,
    team: Team,
    base_input_tokens: int,
    settings: Settings,
) -> int:
    """Add worst-case provider input overhead to budget reservation."""
    if requested_model != "auto":
        spec = PINNED_MODELS.get(requested_model)
        if spec is not None:
            return base_input_tokens + input_token_overhead_for_provider(
                spec.provider, settings
            )
        return base_input_tokens
    max_overhead = max(
        (
            input_token_overhead_for_provider(PINNED_MODELS[m].provider, settings)
            for m in team.allowed_models
            if m in PINNED_MODELS
            and PINNED_MODELS[m].provider in team.allowed_providers
        ),
        default=0,
    )
    return base_input_tokens + max_overhead


def resolve_provider_candidates(
    requested_model: str,
    team: Team,
    *,
    allow_model_switch: bool = False,
) -> list[ProviderSpec]:
    """Resolve primary spec plus approved backup specs on team allowlist."""
    primary = resolve_provider_spec(requested_model, team)
    candidates: list[ProviderSpec] = [primary]
    for candidate_model in team.allowed_models:
        spec = PINNED_MODELS.get(candidate_model)
        if spec is None or spec.provider not in team.allowed_providers:
            continue
        if not allow_model_switch and spec.pinned_model != primary.pinned_model:
            continue
        if all(
            (c.provider, c.pinned_model) != (spec.provider, spec.pinned_model)
            for c in candidates
        ):
            candidates.append(spec)
    return candidates


def _is_retryable_status(status_code: int) -> bool:
    return status_code == 429 or 500 <= status_code < 600


def _provider_api_key(provider: str, settings: Settings) -> str:
    if provider == "groq":
        return settings.groq_api_key
    if provider == "openai":
        return settings.openai_api_key
    return ""


def _parse_non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


async def _execute_http_attempt(
    client: httpx.AsyncClient,
    spec: ProviderSpec,
    messages: list[dict[str, str]],
    attempt_num: int,
    *,
    timeout_seconds: float,
    max_tokens: int | None = None,
    api_key: str = "",
    default_completion_tokens: int = 1024,
) -> tuple[MockProviderResult | None, AttemptRecord, bool]:
    """Run one OpenAI-compatible HTTP attempt.

    Returns (result, record, should_retry).
    """
    payload: dict[str, object] = {
        "model": spec.pinned_model,
        "messages": messages,
    }
    if max_tokens is not None:
        payload["max_completion_tokens"] = max_tokens
    if spec.reasoning_effort is not None:
        payload["reasoning_effort"] = spec.reasoning_effort
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    try:
        response = await client.post(
            spec.endpoint_url,
            json=payload,
            headers=headers,
            timeout=timeout_seconds,
        )
    except (httpx.ConnectTimeout, httpx.PoolTimeout):
        return (
            None,
            AttemptRecord(
                provider=spec.provider,
                model=spec.pinned_model,
                attempt=attempt_num,
                outcome="timeout",
                may_have_reached_provider=False,
            ),
            True,
        )
    except httpx.ConnectError:
        return (
            None,
            AttemptRecord(
                provider=spec.provider,
                model=spec.pinned_model,
                attempt=attempt_num,
                outcome="connection_error",
                may_have_reached_provider=False,
            ),
            True,
        )
    except httpx.TimeoutException:
        return (
            None,
            AttemptRecord(
                provider=spec.provider,
                model=spec.pinned_model,
                attempt=attempt_num,
                outcome="timeout",
                may_have_reached_provider=True,
            ),
            True,
        )
    except httpx.RequestError:
        return (
            None,
            AttemptRecord(
                provider=spec.provider,
                model=spec.pinned_model,
                attempt=attempt_num,
                outcome="connection_error",
                may_have_reached_provider=True,
            ),
            True,
        )

    if response.status_code == 200:
        try:
            data = response.json()
        except ValueError:
            return (
                None,
                AttemptRecord(
                    provider=spec.provider,
                    model=spec.pinned_model,
                    attempt=attempt_num,
                    outcome="bad_reply",
                    status_code=200,
                    may_have_reached_provider=True,
                ),
                False,
            )
        if not isinstance(data, dict):
            return (
                None,
                AttemptRecord(
                    provider=spec.provider,
                    model=spec.pinned_model,
                    attempt=attempt_num,
                    outcome="bad_reply",
                    status_code=200,
                    may_have_reached_provider=True,
                ),
                False,
            )

        choices = data.get("choices")
        content = ""
        finish_reason = "error"
        if isinstance(choices, list) and choices:
            first_choice = choices[0]
            if isinstance(first_choice, dict):
                message = first_choice.get("message")
                if isinstance(message, dict):
                    raw_content = message.get("content")
                    content = raw_content if isinstance(raw_content, str) else ""
                raw_finish = first_choice.get("finish_reason")
                finish_reason = str(raw_finish) if raw_finish is not None else "stop"

        usage = data.get("usage")
        usage_dict = usage if isinstance(usage, dict) else {}
        prompt_tokens = _parse_non_negative_int(usage_dict.get("prompt_tokens"))
        if prompt_tokens is None:
            prompt_tokens = estimate_input_tokens(messages)
        completion_tokens = _parse_non_negative_int(usage_dict.get("completion_tokens"))
        if completion_tokens is None:
            completion_tokens = (
                max_tokens if max_tokens is not None else default_completion_tokens
            )

        result = MockProviderResult(
            model=spec.pinned_model,
            content=content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            finish_reason=finish_reason,
        )
        return (
            result,
            AttemptRecord(
                provider=spec.provider,
                model=spec.pinned_model,
                attempt=attempt_num,
                outcome="success",
                status_code=200,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
                may_have_reached_provider=True,
            ),
            False,
        )

    retryable = _is_retryable_status(response.status_code)
    outcome = "retryable_status" if retryable else "non_retryable_status"
    may_have_reached = response.status_code in {500, 502, 503, 504}
    return (
        None,
        AttemptRecord(
            provider=spec.provider,
            model=spec.pinned_model,
            attempt=attempt_num,
            outcome=outcome,
            status_code=response.status_code,
            may_have_reached_provider=may_have_reached,
        ),
        retryable,
    )


async def call_provider(
    requested_model: str,
    messages: list[dict[str, str]],
    team: Team,
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    spec_override: ProviderSpec | None = None,
    candidates_override: list[ProviderSpec] | None = None,
    attempts_out: list[AttemptRecord] | None = None,
    redis_client: Redis | None = None,
    http_client: httpx.AsyncClient | None = None,
    allow_model_switch: bool = False,
    max_tokens: int | None = None,
) -> ProviderCallResult:
    """Call an allowed provider with circuit breaker, backup failover, and caps."""
    if candidates_override is not None:
        if allow_model_switch or not candidates_override:
            candidates = list(candidates_override)
        else:
            primary_model = candidates_override[0].pinned_model
            candidates = [
                c for c in candidates_override if c.pinned_model == primary_model
            ]
    elif spec_override is not None:
        candidates = [spec_override]
    else:
        candidates = resolve_provider_candidates(
            requested_model, team, allow_model_switch=allow_model_switch
        )

    candidates = [_spec_with_config(spec, settings) for spec in candidates]
    attempts: list[AttemptRecord] = attempts_out if attempts_out is not None else []
    max_attempts = 1 + max(0, settings.max_retries)

    for spec in candidates:
        if spec.endpoint_url:
            validate_provider_url(spec.endpoint_url)

    # RTE-07: filter out providers whose circuit breaker is open or API key is missing.
    active_candidates: list[ProviderSpec] = []
    for spec in candidates:
        if spec.provider in {"groq", "openai"} and not _provider_api_key(
            spec.provider, settings
        ):
            attempts.append(
                AttemptRecord(
                    provider=spec.provider,
                    model=spec.pinned_model,
                    attempt=0,
                    outcome="missing_api_key",
                    may_have_reached_provider=False,
                )
            )
            continue
        if await is_circuit_open(redis_client, spec.provider):
            attempts.append(
                AttemptRecord(
                    provider=spec.provider,
                    model=spec.pinned_model,
                    attempt=0,
                    outcome="circuit_open_skipped",
                )
            )
        else:
            active_candidates.append(spec)

    if not active_candidates:
        raise GatewayError(status_code=503, code="providers_unavailable")

    owns_client = http_client is None or transport is not None
    client: httpx.AsyncClient | None = None
    deadline = time.monotonic() + settings.provider_total_timeout_seconds
    candidate_idx = 0
    no_retry_providers: set[str] = set()
    groq_rate_limited = False
    try:
        for attempt_idx in range(max_attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            while (
                candidate_idx < len(active_candidates)
                and active_candidates[candidate_idx].provider in no_retry_providers
            ):
                candidate_idx += 1
            if candidate_idx >= len(active_candidates):
                break
            attempt_num = attempt_idx + 1
            spec = active_candidates[candidate_idx]
            attempt_timeout = min(settings.provider_timeout_seconds, remaining)
            attempt_max_tokens = (
                effective_output_tokens_for_spec(spec, max_tokens, settings)
                if max_tokens is not None
                else None
            )

            if (
                spec.provider in {"mock", "mock-backup"}
                and transport is None
                and not spec.endpoint_url
            ):
                try:
                    result = await call_mock_provider(spec.pinned_model, messages)
                except GatewayError as exc:
                    if exc.status_code == 503:
                        attempts.append(
                            AttemptRecord(
                                provider=spec.provider,
                                model=spec.pinned_model,
                                attempt=attempt_num,
                                outcome="retryable_status",
                                status_code=503,
                            )
                        )
                        await record_provider_failure(
                            redis_client,
                            spec.provider,
                            failure_threshold=settings.circuit_breaker_failure_threshold,
                            cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                        )
                        if candidate_idx + 1 < len(active_candidates):
                            candidate_idx += 1
                        continue
                    raise
                attempts.append(
                    AttemptRecord(
                        provider=spec.provider,
                        model=spec.pinned_model,
                        attempt=attempt_num,
                        outcome="success",
                        status_code=200,
                        prompt_tokens=result.prompt_tokens,
                        completion_tokens=result.completion_tokens,
                        may_have_reached_provider=True,
                    )
                )
                await record_provider_success(redis_client, spec.provider)
                return ProviderCallResult(result=result, attempts=attempts)

            api_key = _provider_api_key(spec.provider, settings)

            if client is None:
                client = (
                    httpx.AsyncClient(
                        timeout=settings.provider_timeout_seconds,
                        verify=True,
                        transport=transport,
                    )
                    if owns_client
                    else http_client
                )
            assert client is not None
            try:
                result, record, should_retry = await asyncio.wait_for(
                    _execute_http_attempt(
                        client,
                        spec,
                        messages,
                        attempt_num,
                        timeout_seconds=attempt_timeout,
                        max_tokens=attempt_max_tokens,
                        api_key=api_key,
                        default_completion_tokens=settings.max_output_tokens,
                    ),
                    timeout=attempt_timeout,
                )
            except TimeoutError:
                attempts.append(
                    AttemptRecord(
                        provider=spec.provider,
                        model=spec.pinned_model,
                        attempt=attempt_num,
                        outcome="timeout",
                        may_have_reached_provider=True,
                    )
                )
                await record_provider_failure(
                    redis_client,
                    spec.provider,
                    failure_threshold=settings.circuit_breaker_failure_threshold,
                    cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                )
                if deadline - time.monotonic() <= 0 or attempt_timeout >= remaining:
                    break
                if candidate_idx + 1 < len(active_candidates):
                    candidate_idx += 1
                continue
            attempts.append(record)
            if result is not None:
                await record_provider_success(redis_client, spec.provider)
                return ProviderCallResult(result=result, attempts=attempts)
            if record.outcome == "bad_reply":
                raise GatewayError(status_code=502, code="bad_reply")
            if spec.provider == "groq" and record.status_code == 429:
                # On Groq 429, fail over to another approved provider if allowed;
                # otherwise return 429 without retrying Groq.
                groq_rate_limited = True
                no_retry_providers.add(spec.provider)
                candidate_idx += 1
            elif record.status_code in {401, 403, 404}:
                if record.status_code in {401, 403}:
                    await record_provider_failure(
                        redis_client,
                        spec.provider,
                        failure_threshold=settings.circuit_breaker_failure_threshold,
                        cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                    )
                no_retry_providers.add(spec.provider)
                candidate_idx += 1
            elif should_retry:
                await record_provider_failure(
                    redis_client,
                    spec.provider,
                    failure_threshold=settings.circuit_breaker_failure_threshold,
                    cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                )
                if candidate_idx + 1 < len(active_candidates):
                    candidate_idx += 1
            else:
                break
    finally:
        if owns_client and client is not None:
            await client.aclose()

    if groq_rate_limited and attempts and attempts[-1].status_code == 429:
        raise GatewayError(status_code=429, code="rate_limited")
    raise GatewayError(status_code=503, code="providers_unavailable")


@dataclass
class ProviderStreamEvent:
    """Normalized streaming delta or completion event from a provider."""

    spec: ProviderSpec
    delta: str = ""
    finish_reason: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


async def call_mock_stream_provider(
    model: str, messages: list[dict[str, str]]
) -> AsyncIterator[ProviderStreamEvent]:
    """Stream a mock reply as an async iterator (monkeypatchable in tests)."""
    res = await call_mock_provider(model, messages)
    spec = PINNED_MODELS.get(
        model,
        ProviderSpec(provider="mock", pinned_model=model),
    )
    if res.content:
        yield ProviderStreamEvent(spec=spec, delta=res.content)
    yield ProviderStreamEvent(
        spec=spec,
        finish_reason=res.finish_reason,
        prompt_tokens=res.prompt_tokens,
        completion_tokens=res.completion_tokens,
    )


def _build_stream_request(
    spec: ProviderSpec,
    messages: list[dict[str, str]],
    max_tokens: int | None,
    api_key: str | None,
) -> tuple[dict[str, str], dict[str, object]]:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    body: dict[str, object] = {
        "model": spec.pinned_model,
        "messages": messages,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if spec.provider == "groq":
        body["reasoning_effort"] = "low"
    return headers, body


def _parse_sse_chunk(spec: ProviderSpec, raw_data: str) -> ProviderStreamEvent | None:
    try:
        payload = json.loads(raw_data)
    except json.JSONDecodeError as exc:
        raise GatewayError(status_code=502, code="bad_reply") from exc
    if not isinstance(payload, dict):
        raise GatewayError(status_code=502, code="bad_reply")

    usage = payload.get("usage")
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    if isinstance(usage, dict):
        pt = usage.get("prompt_tokens")
        ct = usage.get("completion_tokens")
        if isinstance(pt, int) and not isinstance(pt, bool):
            prompt_tokens = pt
        if isinstance(ct, int) and not isinstance(ct, bool):
            completion_tokens = ct

    choices = payload.get("choices") or []
    delta_text = ""
    finish_reason: str | None = None
    if isinstance(choices, list) and choices:
        first = choices[0]
        if isinstance(first, dict):
            delta_obj = first.get("delta")
            if isinstance(delta_obj, dict) and isinstance(
                delta_obj.get("content"), str
            ):
                delta_text = delta_obj["content"]
            fr = first.get("finish_reason")
            if isinstance(fr, str):
                finish_reason = fr

    if (
        not delta_text
        and finish_reason is None
        and prompt_tokens is None
        and completion_tokens is None
    ):
        return None
    return ProviderStreamEvent(
        spec=spec,
        delta=delta_text,
        finish_reason=finish_reason,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )


async def stream_provider(
    requested_model: str,
    messages: list[dict[str, str]],
    team: Team,
    settings: Settings,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    spec_override: ProviderSpec | None = None,
    candidates_override: list[ProviderSpec] | None = None,
    attempts_out: list[AttemptRecord] | None = None,
    redis_client: Redis | None = None,
    http_client: httpx.AsyncClient | None = None,
    allow_model_switch: bool = False,
    max_tokens: int | None = None,
) -> AsyncIterator[ProviderStreamEvent]:
    """Stream from an allowed provider with pre-first-delta failover and caps."""
    if candidates_override is not None:
        if allow_model_switch or not candidates_override:
            candidates = list(candidates_override)
        else:
            primary_model = candidates_override[0].pinned_model
            candidates = [
                c for c in candidates_override if c.pinned_model == primary_model
            ]
    elif spec_override is not None:
        candidates = [spec_override]
    else:
        candidates = resolve_provider_candidates(
            requested_model, team, allow_model_switch=allow_model_switch
        )

    candidates = [_spec_with_config(spec, settings) for spec in candidates]
    attempts: list[AttemptRecord] = attempts_out if attempts_out is not None else []
    max_attempts = 1 + max(0, settings.max_retries)

    for spec in candidates:
        if spec.endpoint_url:
            validate_provider_url(spec.endpoint_url)

    active_candidates: list[ProviderSpec] = []
    for spec in candidates:
        if spec.provider in {"groq", "openai"} and not _provider_api_key(
            spec.provider, settings
        ):
            attempts.append(
                AttemptRecord(
                    provider=spec.provider,
                    model=spec.pinned_model,
                    attempt=0,
                    outcome="missing_api_key",
                    may_have_reached_provider=False,
                )
            )
            continue
        if await is_circuit_open(redis_client, spec.provider):
            attempts.append(
                AttemptRecord(
                    provider=spec.provider,
                    model=spec.pinned_model,
                    attempt=0,
                    outcome="circuit_open_skipped",
                )
            )
        else:
            active_candidates.append(spec)

    if not active_candidates:
        raise GatewayError(status_code=503, code="providers_unavailable")

    owns_client = http_client is None or transport is not None
    client: httpx.AsyncClient | None = None
    deadline = time.monotonic() + settings.provider_total_timeout_seconds
    candidate_idx = 0
    no_retry_providers: set[str] = set()
    groq_rate_limited = False

    try:
        for attempt_idx in range(max_attempts):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            while (
                candidate_idx < len(active_candidates)
                and active_candidates[candidate_idx].provider in no_retry_providers
            ):
                candidate_idx += 1
            if candidate_idx >= len(active_candidates):
                break

            attempt_num = attempt_idx + 1
            spec = active_candidates[candidate_idx]
            attempt_timeout = min(settings.provider_timeout_seconds, remaining)
            attempt_max_tokens = (
                effective_output_tokens_for_spec(spec, max_tokens, settings)
                if max_tokens is not None
                else None
            )

            # Mock streaming path (no HTTP transport).
            if (
                spec.provider in {"mock", "mock-backup"}
                and transport is None
                and not spec.endpoint_url
            ):
                yielded_delta = False
                last_pt: int | None = None
                last_ct: int | None = None
                attempt_deadline = min(deadline, time.monotonic() + attempt_timeout)
                try:
                    async with asyncio.timeout(
                        max(0.01, attempt_deadline - time.monotonic())
                    ):
                        async for ev in call_mock_stream_provider(
                            spec.pinned_model, messages
                        ):
                            if time.monotonic() > deadline:
                                raise TimeoutError
                            if ev.delta:
                                yielded_delta = True
                            if ev.prompt_tokens is not None:
                                last_pt = ev.prompt_tokens
                            if ev.completion_tokens is not None:
                                last_ct = ev.completion_tokens
                            yield ProviderStreamEvent(
                                spec=spec,
                                delta=ev.delta,
                                finish_reason=ev.finish_reason,
                                prompt_tokens=ev.prompt_tokens,
                                completion_tokens=ev.completion_tokens,
                            )
                except TimeoutError as exc:
                    attempts.append(
                        AttemptRecord(
                            provider=spec.provider,
                            model=spec.pinned_model,
                            attempt=attempt_num,
                            outcome="stream_error" if yielded_delta else "timeout",
                            may_have_reached_provider=True,
                        )
                    )
                    await record_provider_failure(
                        redis_client,
                        spec.provider,
                        failure_threshold=settings.circuit_breaker_failure_threshold,
                        cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                    )
                    if yielded_delta:
                        raise GatewayError(status_code=502, code="bad_reply") from exc
                    if deadline - time.monotonic() <= 0 or attempt_timeout >= remaining:
                        break
                    if candidate_idx + 1 < len(active_candidates):
                        candidate_idx += 1
                    continue
                except GatewayError as exc:
                    if not yielded_delta and exc.status_code == 503:
                        attempts.append(
                            AttemptRecord(
                                provider=spec.provider,
                                model=spec.pinned_model,
                                attempt=attempt_num,
                                outcome="retryable_status",
                                status_code=503,
                            )
                        )
                        await record_provider_failure(
                            redis_client,
                            spec.provider,
                            failure_threshold=settings.circuit_breaker_failure_threshold,
                            cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                        )
                        if candidate_idx + 1 < len(active_candidates):
                            candidate_idx += 1
                        continue
                    attempts.append(
                        AttemptRecord(
                            provider=spec.provider,
                            model=spec.pinned_model,
                            attempt=attempt_num,
                            outcome="stream_error",
                            status_code=exc.status_code,
                            may_have_reached_provider=True,
                        )
                    )
                    raise
                attempts.append(
                    AttemptRecord(
                        provider=spec.provider,
                        model=spec.pinned_model,
                        attempt=attempt_num,
                        outcome="success",
                        status_code=200,
                        prompt_tokens=last_pt or 0,
                        completion_tokens=last_ct or 0,
                        may_have_reached_provider=True,
                    )
                )
                await record_provider_success(redis_client, spec.provider)
                return

            # HTTP SSE streaming path.
            api_key = _provider_api_key(spec.provider, settings)
            if client is None:
                client = (
                    httpx.AsyncClient(
                        timeout=settings.provider_timeout_seconds,
                        verify=True,
                        transport=transport,
                    )
                    if owns_client
                    else http_client
                )
            assert client is not None
            headers, body = _build_stream_request(
                spec, messages, attempt_max_tokens, api_key
            )
            yielded_delta = False
            last_pt = None
            last_ct = None
            attempt_deadline = min(deadline, time.monotonic() + attempt_timeout)

            try:
                async with asyncio.timeout(
                    max(0.01, attempt_deadline - time.monotonic())
                ):
                    async with client.stream(
                        "POST",
                        spec.endpoint_url,
                        headers=headers,
                        json=body,
                        timeout=attempt_timeout,
                    ) as response:
                        if _is_retryable_status(response.status_code):
                            await response.aread()
                            if response.status_code == 429 and spec.provider == "groq":
                                groq_rate_limited = True
                                no_retry_providers.add(spec.provider)
                            attempts.append(
                                AttemptRecord(
                                    provider=spec.provider,
                                    model=spec.pinned_model,
                                    attempt=attempt_num,
                                    outcome="retryable_status",
                                    status_code=response.status_code,
                                    may_have_reached_provider=True,
                                )
                            )
                            await record_provider_failure(
                                redis_client,
                                spec.provider,
                                failure_threshold=settings.circuit_breaker_failure_threshold,
                                cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                            )
                            if candidate_idx + 1 < len(active_candidates):
                                candidate_idx += 1
                            continue
                        if response.status_code >= 400:
                            await response.aread()
                            attempts.append(
                                AttemptRecord(
                                    provider=spec.provider,
                                    model=spec.pinned_model,
                                    attempt=attempt_num,
                                    outcome="non_retryable_status",
                                    status_code=response.status_code,
                                    may_have_reached_provider=(
                                        response.status_code not in {400, 401, 403, 404}
                                    ),
                                )
                            )
                            if response.status_code in {401, 403, 404}:
                                if response.status_code in {401, 403}:
                                    await record_provider_failure(
                                        redis_client,
                                        spec.provider,
                                        failure_threshold=settings.circuit_breaker_failure_threshold,
                                        cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                                    )
                                no_retry_providers.add(spec.provider)
                                candidate_idx += 1
                                continue
                            break

                        async for line in response.aiter_lines():
                            if time.monotonic() > deadline:
                                raise TimeoutError
                            stripped = line.strip()
                            if not stripped or stripped.startswith(":"):
                                continue
                            if not stripped.startswith("data:"):
                                continue
                            data = stripped[5:].strip()
                            if data == "[DONE]":
                                break
                            ev = _parse_sse_chunk(spec, data)
                            if ev is None:
                                continue
                            if ev.delta:
                                yielded_delta = True
                            if ev.prompt_tokens is not None:
                                last_pt = ev.prompt_tokens
                            if ev.completion_tokens is not None:
                                last_ct = ev.completion_tokens
                            yield ev
                attempts.append(
                    AttemptRecord(
                        provider=spec.provider,
                        model=spec.pinned_model,
                        attempt=attempt_num,
                        outcome="success",
                        status_code=200,
                        prompt_tokens=last_pt or 0,
                        completion_tokens=last_ct or 0,
                        may_have_reached_provider=True,
                    )
                )
                await record_provider_success(redis_client, spec.provider)
                return
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as err:
                if yielded_delta:
                    attempts.append(
                        AttemptRecord(
                            provider=spec.provider,
                            model=spec.pinned_model,
                            attempt=attempt_num,
                            outcome="stream_error",
                            may_have_reached_provider=True,
                        )
                    )
                    raise GatewayError(status_code=502, code="bad_reply") from err
                attempts.append(
                    AttemptRecord(
                        provider=spec.provider,
                        model=spec.pinned_model,
                        attempt=attempt_num,
                        outcome="connection_error",
                        may_have_reached_provider=False,
                    )
                )
                await record_provider_failure(
                    redis_client,
                    spec.provider,
                    failure_threshold=settings.circuit_breaker_failure_threshold,
                    cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                )
                if candidate_idx + 1 < len(active_candidates):
                    candidate_idx += 1
                continue
            except (TimeoutError, httpx.TimeoutException, httpx.HTTPError) as exc:
                outcome = "stream_error" if yielded_delta else "timeout"
                if (
                    not yielded_delta
                    and isinstance(exc, httpx.HTTPError)
                    and not isinstance(exc, httpx.TimeoutException)
                ):
                    outcome = "stream_error"
                attempts.append(
                    AttemptRecord(
                        provider=spec.provider,
                        model=spec.pinned_model,
                        attempt=attempt_num,
                        outcome=outcome,
                        may_have_reached_provider=True,
                    )
                )
                await record_provider_failure(
                    redis_client,
                    spec.provider,
                    failure_threshold=settings.circuit_breaker_failure_threshold,
                    cooldown_seconds=settings.circuit_breaker_cooldown_seconds,
                )
                if yielded_delta:
                    raise GatewayError(status_code=502, code="bad_reply") from exc
                if deadline - time.monotonic() <= 0 or attempt_timeout >= remaining:
                    break
                if candidate_idx + 1 < len(active_candidates):
                    candidate_idx += 1
                continue
    finally:
        if owns_client and client is not None:
            await client.aclose()

    if groq_rate_limited and attempts and attempts[-1].status_code == 429:
        raise GatewayError(status_code=429, code="rate_limited")
    raise GatewayError(status_code=503, code="providers_unavailable")
