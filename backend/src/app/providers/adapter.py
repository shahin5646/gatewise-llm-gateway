"""Provider adapter with TLS, allowlists, pinned models, retry and timeout caps."""

from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel

from app.config import Settings
from app.db.models import Team
from app.errors import GatewayError
from app.providers.mock import MockProviderResult, call_mock_provider

KNOWN_PROVIDERS: frozenset[str] = frozenset(
    {"mock", "openai", "anthropic", "gemini", "local"}
)

_LOCAL_HOSTS: frozenset[str] = frozenset({"localhost", "127.0.0.1", "::1"})


class ProviderSpec(BaseModel):
    """Pinned model specification for a provider (RTE-06)."""

    provider: str
    pinned_model: str
    endpoint_url: str = ""


# RTE-06: pin exact model versions rather than floating aliases.
PINNED_MODELS: dict[str, ProviderSpec] = {
    "mock-model": ProviderSpec(
        provider="mock",
        pinned_model="mock-model",
        endpoint_url="",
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


def _is_retryable_status(status_code: int) -> bool:
    return status_code == 429 or 500 <= status_code < 600


async def _execute_http_attempt(
    client: httpx.AsyncClient,
    spec: ProviderSpec,
    messages: list[dict[str, str]],
    attempt_num: int,
) -> tuple[MockProviderResult | None, AttemptRecord, bool]:
    """Run one HTTP attempt. Returns (result, record, should_retry)."""
    try:
        response = await client.post(
            spec.endpoint_url,
            json={"model": spec.pinned_model, "messages": messages},
        )
    except httpx.TimeoutException:
        return (
            None,
            AttemptRecord(
                provider=spec.provider,
                model=spec.pinned_model,
                attempt=attempt_num,
                outcome="timeout",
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
    return (
        None,
        AttemptRecord(
            provider=spec.provider,
            model=spec.pinned_model,
            attempt=attempt_num,
            outcome=outcome,
            status_code=response.status_code,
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
    attempts_out: list[AttemptRecord] | None = None,
) -> ProviderCallResult:
    """Call an allowed provider with TLS, timeout, and retry caps."""
    spec = (
        spec_override
        if spec_override is not None
        else resolve_provider_spec(requested_model, team)
    )
    attempts: list[AttemptRecord] = attempts_out if attempts_out is not None else []

    if spec.provider == "mock" and transport is None and not spec.endpoint_url:
        result = await call_mock_provider(spec.pinned_model, messages)
        attempts.append(
            AttemptRecord(
                provider=spec.provider,
                model=spec.pinned_model,
                attempt=1,
                outcome="success",
                status_code=200,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=result.completion_tokens,
            )
        )
        return ProviderCallResult(result=result, attempts=attempts)

    validate_provider_url(spec.endpoint_url)
    max_attempts = 1 + max(0, settings.max_retries)

    async with httpx.AsyncClient(
        timeout=settings.provider_timeout_seconds,
        verify=True,
        transport=transport,
    ) as client:
        for attempt_num in range(1, max_attempts + 1):
            result, record, should_retry = await _execute_http_attempt(
                client, spec, messages, attempt_num
            )
            attempts.append(record)
            if result is not None:
                return ProviderCallResult(result=result, attempts=attempts)
            if not should_retry:
                break

    raise GatewayError(status_code=503, code="providers_unavailable")
