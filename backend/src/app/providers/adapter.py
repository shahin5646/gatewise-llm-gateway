"""Provider adapter with TLS, allowlists, pinned models, retry and timeout caps."""

import asyncio
import time
from decimal import Decimal
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel
from redis.asyncio import Redis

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
    {"mock", "mock-backup", "openai", "anthropic", "gemini", "local"}
)

_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


class ProviderSpec(BaseModel):
    """Pinned model specification for a provider (RTE-06)."""

    provider: str
    pinned_model: str
    endpoint_url: str = ""
    input_usd_per_1m: Decimal = Decimal("1.00")
    output_usd_per_1m: Decimal = Decimal("2.00")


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


def get_model_prices(model_name: str) -> tuple[Decimal, Decimal]:
    """Return (input_usd_per_1m, output_usd_per_1m) for a pinned model."""
    spec = PINNED_MODELS.get(model_name)
    if spec is None:
        return Decimal("1.00"), Decimal("2.00")
    return spec.input_usd_per_1m, spec.output_usd_per_1m


def max_allowed_model_prices(team: Team) -> tuple[Decimal, Decimal]:
    """Return max (input, output) USD/1M prices across team's allowed models."""
    max_in = Decimal("0")
    max_out = Decimal("0")
    for model_name in team.allowed_models:
        spec = PINNED_MODELS.get(model_name)
        if spec is not None and spec.provider in team.allowed_providers:
            max_in = max(max_in, spec.input_usd_per_1m)
            max_out = max(max_out, spec.output_usd_per_1m)
    if max_in == 0 and max_out == 0:
        return Decimal("1.00"), Decimal("2.00")
    return max_in, max_out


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


async def _execute_http_attempt(
    client: httpx.AsyncClient,
    spec: ProviderSpec,
    messages: list[dict[str, str]],
    attempt_num: int,
    *,
    timeout_seconds: float,
) -> tuple[MockProviderResult | None, AttemptRecord, bool]:
    """Run one HTTP attempt. Returns (result, record, should_retry)."""
    try:
        response = await client.post(
            spec.endpoint_url,
            json={"model": spec.pinned_model, "messages": messages},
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
        data = response.json()
        result = MockProviderResult(
            model=spec.pinned_model,
            content=str(data["content"]),
            prompt_tokens=int(data["prompt_tokens"]),
            completion_tokens=int(data["completion_tokens"]),
            finish_reason=str(data.get("finish_reason", "stop")),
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

    attempts: list[AttemptRecord] = attempts_out if attempts_out is not None else []
    max_attempts = 1 + max(0, settings.max_retries)

    for spec in candidates:
        if spec.endpoint_url:
            validate_provider_url(spec.endpoint_url)

    # RTE-07: filter out providers whose circuit breaker is open.
    active_candidates: list[ProviderSpec] = []
    for spec in candidates:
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
                await record_provider_success(redis_client, spec.provider)
                attempts.append(
                    AttemptRecord(
                        provider=spec.provider,
                        model=spec.pinned_model,
                        attempt=attempt_num,
                        outcome="success",
                        status_code=200,
                        prompt_tokens=result.prompt_tokens,
                        completion_tokens=result.completion_tokens,
                    )
                )
                return ProviderCallResult(result=result, attempts=attempts)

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
            if record.status_code in {401, 403, 404}:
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

    raise GatewayError(status_code=503, code="providers_unavailable")
