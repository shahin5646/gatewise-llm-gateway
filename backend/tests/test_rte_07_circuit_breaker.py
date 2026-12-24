"""Tests for T35: Redis-backed per-provider circuit breakers (RTE-07)."""

import uuid
from decimal import Decimal

import httpx
import pytest

from app.config import Settings
from app.db.models import Team
from app.errors import GatewayError
from app.limits import get_redis_client
from app.providers import ProviderSpec, call_provider
from app.providers.circuit_breaker import is_circuit_open, record_provider_success


@pytest.mark.integration
@pytest.mark.anyio
async def test_rte_07_circuit_breaker_skips_failing_provider_and_resets() -> None:
    settings = Settings(
        provider_timeout_seconds=5.0,
        max_retries=0,
        circuit_breaker_failure_threshold=2,
        circuit_breaker_cooldown_seconds=10,
    )
    redis_client = get_redis_client(settings.redis_url)
    prim_name = f"cb-prim-{uuid.uuid4().hex[:6]}"
    bak_name = f"cb-bak-{uuid.uuid4().hex[:6]}"

    team = Team(
        id=uuid.uuid4(),
        name="t",
        budget_limit_bdt=Decimal("100"),
        allowed_providers=[prim_name, bak_name],
        allowed_models=["mock-model", "mock-backup"],
    )
    candidates = [
        ProviderSpec(
            provider=prim_name,
            pinned_model="mock-model",
            endpoint_url="https://primary.internal/v1/chat",
        ),
        ProviderSpec(
            provider=bak_name,
            pinned_model="mock-backup",
            endpoint_url="https://backup.internal/v1/chat",
        ),
    ]

    primary_calls = 0
    backup_calls = 0

    def _transport_fn(request: httpx.Request) -> httpx.Response:
        nonlocal primary_calls, backup_calls
        if request.url.host == "primary.internal":
            primary_calls += 1
            return httpx.Response(503, json={"error": "down"})
        backup_calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "ok-from-backup"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 2, "completion_tokens": 1},
            },
        )

    transport = httpx.MockTransport(_transport_fn)
    try:
        # 2 consecutive failures on primary open its circuit breaker.
        for _ in range(2):
            with pytest.raises(GatewayError) as exc_info:
                await call_provider(
                    "mock-model",
                    [{"role": "user", "content": "hi"}],
                    team,
                    settings,
                    transport=transport,
                    candidates_override=candidates,
                    redis_client=redis_client,
                )
            assert exc_info.value.status_code == 503

        assert primary_calls == 2
        assert await is_circuit_open(redis_client, prim_name) is True

        # Next request must skip primary completely and call backup directly.
        res = await call_provider(
            "mock-model",
            [{"role": "user", "content": "hi"}],
            team,
            settings,
            transport=transport,
            candidates_override=candidates,
            redis_client=redis_client,
            allow_model_switch=True,
        )
        assert primary_calls == 2
        assert backup_calls == 1
        assert res.result.model == "mock-backup"
        assert res.attempts[0].outcome == "circuit_open_skipped"
        assert res.attempts[1].outcome == "success"

        # Resetting clears circuit state.
        await record_provider_success(redis_client, prim_name)
        assert await is_circuit_open(redis_client, prim_name) is False
    finally:
        await redis_client.delete(
            f"cb:failures:{prim_name}",
            f"cb:open:{prim_name}",
            f"cb:failures:{bak_name}",
            f"cb:open:{bak_name}",
        )
        await redis_client.aclose()
