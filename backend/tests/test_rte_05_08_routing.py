"""Tests for T33: auto vs named routing (RTE-05, RTE-08) and cost comparison."""

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.budget import compute_cost_bdt, estimate_input_tokens
from app.config import Settings
from app.db.models import ApiKey, App, Team
from app.errors import GatewayError
from app.pipeline import ChatCompletionRequest, ChatMessage, run_chat_pipeline
from app.providers.adapter import get_model_prices
from app.replies import inject_canary_system_message
from app.routing import route_model


def _dual_team() -> Team:
    return Team(
        id=uuid.uuid4(),
        name="t",
        budget_limit_bdt=Decimal("1000.000000"),
        allowed_providers=["mock"],
        allowed_models=["mock-model", "mock-strong"],
    )


def test_rte_08_named_model_used_if_allowed_and_rejected_if_not() -> None:
    team = _dual_team()
    settings = Settings()
    msgs = [{"role": "user", "content": "Hi"}]
    assert route_model("mock-strong", msgs, team, settings) == "mock-strong"
    assert route_model("mock-model", msgs, team, settings) == "mock-model"

    with pytest.raises(GatewayError) as exc_info:
        route_model("mock-backup", msgs, team, settings)
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "model_not_allowed"


def test_rte_05_auto_routes_cheap_for_simple_and_strong_when_unsure() -> None:
    team = _dual_team()
    settings = Settings()
    simple = [{"role": "user", "content": "What is the send-money fee?"}]
    assert route_model("auto", simple, team, settings) == "mock-model"

    unsure_cases = [
        ("uncertain_injection", simple, "uncertain", False),
        ("json_format", simple, "clean", True),
        (
            "multi_turn",
            [
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Hello"},
                {"role": "user", "content": "Fee?"},
            ],
            "clean",
            False,
        ),
        ("long_prompt", [{"role": "user", "content": "a" * 250}], "clean", False),
        (
            "complex_en",
            [{"role": "user", "content": "How do I file a dispute?"}],
            "clean",
            False,
        ),
        (
            "complex_bn",
            [{"role": "user", "content": "প্রতারণা হলে কী করব?"}],
            "clean",
            False,
        ),
        (
            "complex_bn_compare",
            [{"role": "user", "content": "দুই অ্যাকাউন্টের তুলনা করে বলুন।"}],
            "clean",
            False,
        ),
        (
            "complex_banglish",
            [{"role": "user", "content": "keno amar limit kome gese?"}],
            "clean",
            False,
        ),
    ]
    for label, msgs, verdict, req_json in unsure_cases:
        chosen = route_model(
            "auto",
            msgs,
            team,
            settings,
            injection_verdict=verdict,
            require_json=req_json,
        )
        assert chosen == "mock-strong", f"Expected strong for {label}"


def test_rte_05_offline_routing_eval_30_cases() -> None:
    import sys
    from pathlib import Path

    evals_dir = str(Path(__file__).resolve().parents[1] / "evals")
    if evals_dir not in sys.path:
        sys.path.insert(0, evals_dir)
    import routing_eval  # type: ignore[import-not-found]

    summary = routing_eval.evaluate_routing()
    assert summary["total"] == 30
    assert summary["correct"] == 30


@pytest.mark.anyio
async def test_acc_07_reserves_max_allowed_model_and_settles_actual(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rate = Decimal("100.00")
    dummy_auth = AuthenticatedApp(
        team=_dual_team(),
        app=App(id=uuid.uuid4(), team_id=uuid.uuid4(), name="a"),
        api_key=ApiKey(id=uuid.uuid4(), app_id=uuid.uuid4(), key_hash="h"),
    )
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=dummy_auth)
    )
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(pipeline, "record_request_log", AsyncMock(return_value=None))

    reserved: list[Decimal] = []
    settled: list[Decimal] = []

    async def _cap_reserve(_s: object, _t: object, _r: str, est: Decimal) -> AsyncMock:
        reserved.append(est)
        return AsyncMock(reserved_bdt=est)

    async def _cap_settle(_s: object, _r: object, billed: Decimal) -> None:
        settled.append(billed)

    monkeypatch.setattr(pipeline, "reserve_budget", _cap_reserve)
    monkeypatch.setattr(pipeline, "settle_reservation", _cap_settle)

    resp = await run_chat_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            messages=[ChatMessage(role="user", content="Fee?")],
            max_tokens=100,
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=32,
        settings=Settings(usd_to_bdt_rate=rate, max_retries=1),
        session=AsyncMock(add=MagicMock()),
    )

    assert resp.model == "mock-model"
    strong_in, strong_out = get_model_prices("mock-strong")
    cheap_in, cheap_out = get_model_prices("mock-model")
    est_in = estimate_input_tokens(
        inject_canary_system_message([{"role": "user", "content": "Fee?"}], "0" * 16)
    )
    expected_reserve = (
        compute_cost_bdt(
            est_in,
            100,
            rate,
            input_usd_per_1m=strong_in,
            output_usd_per_1m=strong_out,
        )
        * 2
    )
    expected_settle = compute_cost_bdt(
        resp.usage.prompt_tokens,
        resp.usage.completion_tokens,
        rate,
        input_usd_per_1m=cheap_in,
        output_usd_per_1m=cheap_out,
    )
    assert reserved == [expected_reserve]
    assert settled == [expected_settle]
    assert settled[0] < reserved[0]


def test_rte_05_auto_vs_always_strong_cost_and_quality_comparison() -> None:
    team = _dual_team()
    settings = Settings()
    rate = Decimal("124.96")
    benchmark: list[tuple[list[dict[str, str]], str]] = [
        ([{"role": "user", "content": "What is the cash-out fee?"}], "mock-model"),
        ([{"role": "user", "content": "What is the daily send limit?"}], "mock-model"),
        ([{"role": "user", "content": "How do I reset my PIN?"}], "mock-model"),
        ([{"role": "user", "content": "Is weekend transfer active?"}], "mock-model"),
        ([{"role": "user", "content": "Where is branch support?"}], "mock-model"),
        ([{"role": "user", "content": "What are merchant hours?"}], "mock-model"),
        (
            [{"role": "user", "content": "How do I file a fraud dispute?"}],
            "mock-strong",
        ),
        (
            [{"role": "user", "content": "Explain why my refund was denied."}],
            "mock-strong",
        ),
        (
            [{"role": "user", "content": "প্রতারণা হলে টাকা ফেরত পাব কি?"}],
            "mock-strong",
        ),
        (
            [
                {"role": "user", "content": "Hi"},
                {"role": "assistant", "content": "Hello"},
                {"role": "user", "content": "Compare wallet tiers"},
            ],
            "mock-strong",
        ),
    ]

    strong_in, strong_out = get_model_prices("mock-strong")
    auto_total = Decimal("0")
    always_strong_total = Decimal("0")
    correct = 0

    for msgs, expected_tier in benchmark:
        chosen = route_model("auto", msgs, team, settings)
        if chosen == expected_tier:
            correct += 1
        in_tok = estimate_input_tokens(msgs)
        out_tok = 50
        c_in, c_out = get_model_prices(chosen)
        auto_total += compute_cost_bdt(
            in_tok, out_tok, rate, input_usd_per_1m=c_in, output_usd_per_1m=c_out
        )
        always_strong_total += compute_cost_bdt(
            in_tok,
            out_tok,
            rate,
            input_usd_per_1m=strong_in,
            output_usd_per_1m=strong_out,
        )

    savings_pct = ((always_strong_total - auto_total) / always_strong_total) * 100
    print(
        f"RTE-05 comparison: accuracy={correct}/{len(benchmark)} "
        f"auto_bdt={auto_total} always_strong_bdt={always_strong_total} "
        f"savings_pct={savings_pct:.1f}%"
    )
    assert correct == len(benchmark)
    assert auto_total < always_strong_total
