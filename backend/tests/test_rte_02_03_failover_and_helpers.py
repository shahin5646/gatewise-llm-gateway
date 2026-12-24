"""Tests for T32: approved backup failover (RTE-03) and helper calls (RTE-02)."""

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.config import Settings
from app.db.models import Team
from app.errors import GatewayError
from app.providers import (
    ProviderSpec,
    call_helper_provider,
    call_provider,
    resolve_provider_candidates,
)
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult


def _team(
    *,
    allowed_providers: list[str] | None = None,
    allowed_models: list[str] | None = None,
) -> Team:
    return Team(
        id=uuid.uuid4(),
        name="t",
        budget_limit_bdt=Decimal("100.000000"),
        allowed_providers=(
            ["mock", "mock-backup"] if allowed_providers is None else allowed_providers
        ),
        allowed_models=(
            ["mock-model", "mock-backup"] if allowed_models is None else allowed_models
        ),
    )


@pytest.mark.anyio
async def test_rte_03_switches_to_approved_backup_on_primary_failure() -> None:
    team = _team()
    settings = Settings(provider_timeout_seconds=5.0, max_retries=1)
    candidates = [
        ProviderSpec(
            provider="mock",
            pinned_model="mock-model",
            endpoint_url="https://primary.internal/v1/chat",
        ),
        ProviderSpec(
            provider="mock-backup",
            pinned_model="mock-backup",
            endpoint_url="https://backup.internal/v1/chat",
        ),
    ]

    seen_hosts: list[str] = []

    def _fail_primary_then_ok_backup(request: httpx.Request) -> httpx.Response:
        seen_hosts.append(request.url.host)
        if request.url.host == "primary.internal":
            return httpx.Response(503, json={"error": "primary_down"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"content": "backup-ok"}, "finish_reason": "stop"}
                ],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2},
            },
        )

    res = await call_provider(
        "mock-model",
        [{"role": "user", "content": "hi"}],
        team,
        settings,
        transport=httpx.MockTransport(_fail_primary_then_ok_backup),
        candidates_override=candidates,
        allow_model_switch=True,
    )
    assert seen_hosts == ["primary.internal", "backup.internal"]
    assert res.result.model == "mock-backup"
    assert res.result.content == "backup-ok"
    assert len(res.attempts) == 2
    assert res.attempts[0].outcome == "retryable_status"
    assert res.attempts[1].outcome == "success"


def test_rte_01_03_unapproved_backup_is_never_selected() -> None:
    # Team allows mock-model only, not mock-backup.
    team = _team(allowed_providers=["mock"], allowed_models=["mock-model"])
    candidates = resolve_provider_candidates("mock-model", team)
    assert [c.pinned_model for c in candidates] == ["mock-model"]


@pytest.mark.anyio
async def test_rte_03_mock_provider_down_fails_over_to_mock_backup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    team = _team()
    settings = Settings(provider_timeout_seconds=5.0, max_retries=1)

    async def _mock_down_primary(
        model: str, messages: list[dict[str, str]]
    ) -> MockProviderResult:
        if model == "mock-model":
            raise GatewayError(status_code=503, code="providers_unavailable")
        return MockProviderResult(
            model=model,
            content="mock-backup-reply",
            prompt_tokens=3,
            completion_tokens=2,
        )

    monkeypatch.setattr(provider_adapter, "call_mock_provider", _mock_down_primary)
    res = await call_provider(
        "auto",
        [{"role": "user", "content": "hi"}],
        team,
        settings,
        allow_model_switch=True,
    )
    assert res.result.model == "mock-backup"
    assert res.result.content == "mock-backup-reply"
    assert len(res.attempts) == 2
    assert res.attempts[0].model == "mock-model"
    assert res.attempts[1].model == "mock-backup"


@pytest.mark.anyio
async def test_rte_08_named_model_never_switches_to_different_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    team = _team()
    settings = Settings(provider_timeout_seconds=5.0, max_retries=1)
    seen_models: list[str] = []

    async def _mock_down_primary(
        model: str, messages: list[dict[str, str]]
    ) -> MockProviderResult:
        seen_models.append(model)
        if model == "mock-model":
            raise GatewayError(status_code=503, code="providers_unavailable")
        return MockProviderResult(
            model=model,
            content="mock-backup-reply",
            prompt_tokens=3,
            completion_tokens=2,
        )

    monkeypatch.setattr(provider_adapter, "call_mock_provider", _mock_down_primary)
    with pytest.raises(GatewayError) as exc_info:
        await call_provider(
            "mock-model", [{"role": "user", "content": "hi"}], team, settings
        )
    assert exc_info.value.status_code == 503
    assert seen_models == ["mock-model", "mock-model"]


@pytest.mark.anyio
async def test_rte_02_helper_calls_enforce_allowlist_budget_and_logging(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.providers import helpers as helper_mod

    team_restricted = _team(allowed_providers=["mock"], allowed_models=["mock-model"])
    settings = Settings(usd_to_bdt_rate=Decimal("100.00"))

    with pytest.raises(GatewayError) as exc_info:
        await call_helper_provider(
            "embedding",
            "mock-backup",
            ["check fee"],
            team=team_restricted,
            app_id=uuid.uuid4(),
            request_id=str(uuid.uuid4()),
            settings=settings,
            session=AsyncMock(add=MagicMock()),
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "model_not_allowed"

    reserve_mock = AsyncMock(return_value=AsyncMock(reserved_bdt=Decimal("0.050000")))
    settle_mock = AsyncMock()
    log_calls: list[dict[str, object]] = []

    async def _capture_log(_session: object, **kwargs: object) -> None:
        log_calls.append(kwargs)

    monkeypatch.setattr(helper_mod, "reserve_budget", reserve_mock)
    monkeypatch.setattr(helper_mod, "settle_reservation", settle_mock)
    monkeypatch.setattr(helper_mod, "record_request_log", _capture_log)

    res = await call_helper_provider(
        "checker",
        "mock-model",
        ["check text"],
        team=team_restricted,
        app_id=uuid.uuid4(),
        request_id="req-helper-1",
        settings=settings,
        session=AsyncMock(add=MagicMock()),
    )
    assert res.result.model == "mock-model"
    reserve_mock.assert_called_once()
    settle_mock.assert_called_once()
    assert len(log_calls) == 1
    assert log_calls[0]["request_id"] == "req-helper-1:checker"
    assert log_calls[0]["status_code"] == 200
