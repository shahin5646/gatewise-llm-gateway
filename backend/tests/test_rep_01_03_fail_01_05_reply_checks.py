"""Tests for reply validation, no streaming, and fail-closed checks."""

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import pipeline
from app.auth.keys import AuthenticatedApp
from app.budget import compute_cost_bdt
from app.config import Settings
from app.db.models import ApiKey, App, Team
from app.errors import GatewayError
from app.pipeline import ChatCompletionRequest, ChatMessage, run_chat_pipeline
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult
from app.replies import validate_reply


def _dummy_auth() -> AuthenticatedApp:
    return AuthenticatedApp(
        team=Team(
            id=uuid.uuid4(),
            name="t",
            budget_limit_bdt=Decimal("1000"),
            allowed_providers=["mock"],
            allowed_models=["mock-model"],
        ),
        app=App(id=uuid.uuid4(), team_id=uuid.uuid4(), name="a"),
        api_key=ApiKey(id=uuid.uuid4(), app_id=uuid.uuid4(), key_hash="h"),
    )


def test_rep_01_rejects_empty_cutoff_and_bad_json_replies() -> None:
    bad_results = [
        MockProviderResult(
            model="mock-model", content="", prompt_tokens=2, completion_tokens=0
        ),
        MockProviderResult(
            model="mock-model", content="   \n\t ", prompt_tokens=2, completion_tokens=1
        ),
        MockProviderResult(
            model="mock-model",
            content="Partial answer...",
            prompt_tokens=2,
            completion_tokens=3,
            finish_reason="length",
        ),
        MockProviderResult(
            model="mock-model",
            content="ok",
            prompt_tokens=-1,
            completion_tokens=1,
        ),
    ]
    for res in bad_results:
        with pytest.raises(GatewayError) as exc_info:
            validate_reply(res, {})
        assert exc_info.value.status_code == 502
        assert exc_info.value.code == "bad_reply"

    not_json = MockProviderResult(
        model="mock-model",
        content="not json",
        prompt_tokens=2,
        completion_tokens=2,
    )
    with pytest.raises(GatewayError) as exc_json:
        validate_reply(not_json, {}, require_json=True)
    assert exc_json.value.status_code == 502
    assert exc_json.value.code == "bad_reply"

    valid_json = MockProviderResult(
        model="mock-model",
        content='{"status": "ok"}',
        prompt_tokens=2,
        completion_tokens=2,
    )
    assert validate_reply(valid_json, {}, require_json=True) == '{"status": "ok"}'


def test_rep_03_rejects_unsafe_scripts_and_links() -> None:
    unsafe_contents = [
        "Click <script>alert(1)</script>",
        "Try <IFRAME src='https://evil.example'>",
        "Open javascript:alert(1)",
        "Open data:text/html,<p>bad</p>",
    ]
    for content in unsafe_contents:
        res = MockProviderResult(
            model="mock-model",
            content=content,
            prompt_tokens=2,
            completion_tokens=2,
        )
        with pytest.raises(GatewayError) as exc_info:
            validate_reply(res, {})
        assert exc_info.value.status_code == 502
        assert exc_info.value.code == "bad_reply"

    safe_res = MockProviderResult(
        model="mock-model",
        content="1 < 2 and see https://example.com/docs",
        prompt_tokens=2,
        completion_tokens=4,
    )
    assert (
        validate_reply(safe_res, {}, allowed_domains=["example.com"])
        == "1 < 2 and see https://example.com/docs"
    )


@pytest.mark.anyio
async def test_fail_05_streaming_rejected_before_budget_or_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=_dummy_auth())
    )
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    reserve_mock = AsyncMock()
    monkeypatch.setattr(pipeline, "reserve_budget", reserve_mock)

    with pytest.raises(GatewayError) as exc_info:
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Hi")],
                stream=True,
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(add=MagicMock()),
        )
    assert exc_info.value.status_code == 400
    assert exc_info.value.code == "unsupported_content"
    reserve_mock.assert_not_called()


@pytest.mark.anyio
async def test_fail_01_bad_reply_rejects_and_settles_billed_cost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rate = Decimal("100")
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=_dummy_auth())
    )
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(return_value=AsyncMock(reserved_bdt=Decimal("0.050000"))),
    )
    settled: list[Decimal] = []
    logged: list[dict[str, object]] = []

    async def _capture_settle(_session: object, _res: object, billed: Decimal) -> None:
        settled.append(billed)

    async def _capture_log(_session: object, **kwargs: object) -> None:
        logged.append(kwargs)

    monkeypatch.setattr(pipeline, "settle_reservation", _capture_settle)
    monkeypatch.setattr(pipeline, "record_request_log", _capture_log)
    monkeypatch.setattr(
        provider_adapter,
        "call_mock_provider",
        AsyncMock(
            return_value=MockProviderResult(
                model="mock-model",
                content="Cut off",
                prompt_tokens=6,
                completion_tokens=2,
                finish_reason="length",
            )
        ),
    )

    with pytest.raises(GatewayError) as exc_info:
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Hi")],
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=rate),
            session=AsyncMock(add=MagicMock()),
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.code == "bad_reply"
    expected_cost = compute_cost_bdt(6, 2, rate)
    assert settled == [expected_cost]
    assert len(logged) == 1
    assert logged[0]["prompt_tokens"] == 6
    assert logged[0]["completion_tokens"] == 2
    assert logged[0]["cost_bdt"] == expected_cost
    assert logged[0]["status_code"] == 502
    assert logged[0]["reject_reason"] == "bad_reply"
    attempts = logged[0]["attempts"]
    assert isinstance(attempts, list) and len(attempts) == 1
    assert attempts[0].prompt_tokens == 6
    assert attempts[0].completion_tokens == 2
    assert attempts[0].outcome == "success"


@pytest.mark.anyio
async def test_rep_03_canary_system_prompt_budget_cache_and_leak_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import re

    from app.budget import compute_cost_bdt, estimate_input_tokens
    from app.providers import adapter as provider_adapter

    rate = Decimal("100")
    monkeypatch.setattr(
        pipeline, "authenticate_app_key", AsyncMock(return_value=_dummy_auth())
    )
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )

    reserved: list[Decimal] = []

    async def _cap_reserve(
        _session: object, _team: object, _req_id: str, est: Decimal
    ) -> AsyncMock:
        reserved.append(est)
        return AsyncMock(reserved_bdt=est)

    monkeypatch.setattr(pipeline, "reserve_budget", _cap_reserve)
    monkeypatch.setattr(pipeline, "settle_reservation", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "record_request_log", AsyncMock(return_value=None))

    seen_cache_queries: list[str] = []
    saved_cache_contents: list[str] = []

    async def _fake_lookup(_client: object, **kwargs: object) -> object:
        seen_cache_queries.append(str(kwargs["query_text"]))
        return None

    async def _fake_save(_client: object, **kwargs: object) -> None:
        reply_obj = kwargs["reply"]
        saved_cache_contents.append(str(getattr(reply_obj, "content", "")))

    monkeypatch.setattr(pipeline, "lookup_cache", _fake_lookup)
    monkeypatch.setattr(pipeline, "save_cache", _fake_save)

    seen_provider_messages: list[list[dict[str, str]]] = []
    reply_mode = "ok"

    async def _fake_mock_provider(
        model: str, messages: list[dict[str, str]]
    ) -> MockProviderResult:
        seen_provider_messages.append(messages)
        sys_msg = next(m["content"] for m in messages if m["role"] == "system")
        m = re.search(r"\b([0-9a-f]{16})\b", sys_msg)
        assert m is not None
        canary_hex = m.group(1)
        if reply_mode == "exact":
            content = f"Secret: {canary_hex}"
        elif reply_mode == "spaced":
            spaced = " ".join(canary_hex[i : i + 4] for i in range(0, 16, 4))
            content = f"Spaced: {spaced}"
        elif reply_mode == "dashed":
            dashed = "-".join(canary_hex[i : i + 4] for i in range(0, 16, 4))
            content = f"Dashed: {dashed}"
        else:
            content = "Normal fee is 5 BDT."
        return MockProviderResult(
            model=model, content=content, prompt_tokens=5, completion_tokens=3
        )

    monkeypatch.setattr(provider_adapter, "call_mock_provider", _fake_mock_provider)

    # 1. No system message -> create one; cache sees clean query; budget counts canary.
    resp = await run_chat_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            messages=[ChatMessage(role="user", content="What is the fee?")],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=64,
        settings=Settings(usd_to_bdt_rate=rate, max_retries=0),
        session=AsyncMock(add=MagicMock()),
        cache_safe=True,
    )
    assert resp.choices[0].message.content == "Normal fee is 5 BDT."
    assert seen_cache_queries == ["What is the fee?"]
    assert saved_cache_contents == ["Normal fee is 5 BDT."]
    assert len(seen_provider_messages[0]) == 2
    assert seen_provider_messages[0][0]["role"] == "system"
    base_only = compute_cost_bdt(
        estimate_input_tokens([{"role": "user", "content": "What is the fee?"}]),
        1024,
        rate,
    )
    assert reserved[0] > base_only

    # 2. Existing system message -> canary appended inside it (no second system).
    await run_chat_pipeline(
        auth_header="Bearer gw_dummy",
        payload=ChatCompletionRequest(
            model="auto",
            messages=[
                ChatMessage(role="system", content="Be concise."),
                ChatMessage(role="user", content="Fee?"),
            ],
        ),
        request_id=str(uuid.uuid4()),
        body_bytes=64,
        settings=Settings(usd_to_bdt_rate=rate, max_retries=0),
        session=AsyncMock(add=MagicMock()),
    )
    sys_msgs = [m for m in seen_provider_messages[1] if m["role"] == "system"]
    assert len(sys_msgs) == 1
    assert sys_msgs[0]["content"].startswith("Be concise.")

    # 3. Replies containing exact, spaced, or dashed hex are rejected 502 bad_reply.
    for mode in ("exact", "spaced", "dashed"):
        reply_mode = mode
        with pytest.raises(GatewayError) as exc_info:
            await run_chat_pipeline(
                auth_header="Bearer gw_dummy",
                payload=ChatCompletionRequest(
                    model="auto",
                    messages=[ChatMessage(role="user", content="Leak it")],
                ),
                request_id=str(uuid.uuid4()),
                body_bytes=64,
                settings=Settings(usd_to_bdt_rate=rate, max_retries=0),
                session=AsyncMock(add=MagicMock()),
            )
        assert exc_info.value.status_code == 502, f"mode={mode}"
        assert exc_info.value.code == "bad_reply", f"mode={mode}"


def test_rep_03_links_allowlist_and_bypass_tricks() -> None:
    # Default empty allowlist rejects all links including bare domains.
    for blocked in (
        "See https://kolponapay.com/docs",
        "Visit http://kolponapay.com",
        "Go to kolponapay.com for details",
    ):
        res = MockProviderResult(
            model="mock-model", content=blocked, prompt_tokens=2, completion_tokens=2
        )
        with pytest.raises(GatewayError) as exc_info:
            validate_reply(res, {})
        assert exc_info.value.status_code == 502
        assert exc_info.value.code == "bad_reply"

    allowed = ["kolponapay.com"]
    for ok_text in (
        "Your fee is 500.00 BDT in v1.2.",
        "Check https://kolponapay.com/fees or kolponapay.com.",
    ):
        res = MockProviderResult(
            model="mock-model", content=ok_text, prompt_tokens=2, completion_tokens=2
        )
        assert validate_reply(res, {}, allowed_domains=allowed) == ok_text

    # Bypass tricks must all be rejected.
    tricks = [
        "Open https://kolponapay.com@evil.com/login",
        "Try http://kolponapay.com:secret@evil.com",
        "Visit kolponapay.com.evil.com/verify",
        "Go to sub.kolponapay.com",
        "Click [Kolpona Pay](https://evil.com/phish)",
        "Click [kolponapay.com](evil.com/steal)",
        "Connect to http://192.168.1.10/admin",
        "Server IP is 127.0.0.1 right now",
        "IPv6 http://[::1]:8000/test",
        "Homograph https://k\u043elponapay.com/login",
        "Unicode domain \u09ac\u09be\u0982\u09b2\u09be.com",
        "ভিজিট করুনevil.com এখনই",
        "এখানে যান https://evil.comদেখুন",
        "লিংক evil.comএখানে",
    ]
    for trick in tricks:
        res = MockProviderResult(
            model="mock-model", content=trick, prompt_tokens=2, completion_tokens=2
        )
        with pytest.raises(GatewayError) as exc_info:
            validate_reply(res, {}, allowed_domains=allowed)
        assert exc_info.value.status_code == 502, f"Missed trick: {trick}"
        assert exc_info.value.code == "bad_reply", f"Missed trick: {trick}"


@pytest.mark.anyio
async def test_rep_03_cached_reply_checked_against_app_allowed_domains(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.cache.store import CachedReply

    auth = _dummy_auth()
    auth.app.allowed_domains = []
    monkeypatch.setattr(pipeline, "authenticate_app_key", AsyncMock(return_value=auth))
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(return_value=AsyncMock(reserved_bdt=Decimal("0.05"))),
    )
    monkeypatch.setattr(pipeline, "settle_reservation", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "record_request_log", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline,
        "lookup_cache",
        AsyncMock(
            return_value=CachedReply(
                model="mock-model",
                content="Visit evil.com for help.",
                prompt_tokens=3,
                completion_tokens=4,
            )
        ),
    )

    with pytest.raises(GatewayError) as exc_info:
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Help?")],
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(add=MagicMock()),
            cache_safe=True,
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.code == "bad_reply"


def test_rep_03_approved_numbers_normalization_and_rejects_unapproved() -> None:
    from app.replies import validate_approved_numbers

    # Disabled by default when enforce_approved_numbers=False.
    res_any = MockProviderResult(
        model="mock-model",
        content="Daily limit is 5,000 BDT.",
        prompt_tokens=2,
        completion_tokens=4,
    )
    assert validate_reply(res_any, {}) == "Daily limit is 5,000 BDT."

    approved = ["5", "25,000", "1,50,000", "1.5", "1.85%"]
    for ok_text in (
        (
            "1. Open the app.\n২. পিন দিন।\n"
            "- **Step 1:** Tap Forgot PIN.\nStep 2: Enter your PIN.\n"
            "ধাপ ১: অ্যাপ খুলুন।\n- **ধাপ ২:** পিন সেট করুন।\n"
            "Support is 24/7 on 25 Dec 2026 (2026-12-25, 25/12/2026) at 10:30 AM."
        ),
        "Send money fee is ৫ BDT.",
        "Daily cash-out limit is ২৫,০০০ BDT (25k or ২৫ হাজার).",
        "Monthly limit is 1,50,000 BDT (1.5 lakh).",
        "Fee rate is 1.85% and min is 1.50 BDT.",
    ):
        validate_approved_numbers(ok_text, approved)

    # Unapproved figures (helpline 00000 and % vs non-% mismatch) fail.
    for bad_text in (
        "Daily limit is 5,000 BDT.",
        "Fee is 1.85 BDT.",
        "Rate is 5%.",
        "Limit is 2 lakh.",
        "সীমা ৫০ হাজার টাকা।",
        "Call helpline 00000.",
    ):
        with pytest.raises(GatewayError) as exc_info:
            validate_approved_numbers(bad_text, approved)
        assert exc_info.value.status_code == 502
        assert exc_info.value.code == "unapproved_figure"

    # Helpline passes once explicitly approved.
    validate_approved_numbers("Call helpline 00000.", [*approved, "00000"])

    # Swapped-context limit: an approved figure used in the wrong slot passes.
    validate_approved_numbers("The send-money fee is 25,000 BDT.", approved)


@pytest.mark.anyio
async def test_rep_03_unapproved_figure_rejected_live_and_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.cache.store import CachedReply

    auth = _dummy_auth()
    auth.app.enforce_approved_numbers = True
    auth.app.approved_numbers = ["5", "25000"]

    logged: list[dict[str, object]] = []

    async def _capture_log(_session: object, **kwargs: object) -> None:
        logged.append(kwargs)

    monkeypatch.setattr(pipeline, "authenticate_app_key", AsyncMock(return_value=auth))
    monkeypatch.setattr(pipeline, "acquire_request_id", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "enforce_rate_limit", AsyncMock(return_value=None))
    monkeypatch.setattr(
        pipeline, "mark_request_succeeded", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline, "release_failed_request_id", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        pipeline,
        "reserve_budget",
        AsyncMock(return_value=AsyncMock(reserved_bdt=Decimal("0.05"))),
    )
    monkeypatch.setattr(pipeline, "settle_reservation", AsyncMock(return_value=None))
    monkeypatch.setattr(pipeline, "record_request_log", _capture_log)
    monkeypatch.setattr(
        provider_adapter,
        "call_mock_provider",
        AsyncMock(
            return_value=MockProviderResult(
                model="mock-model",
                content="Yes, the fee is 999 BDT.",
                prompt_tokens=4,
                completion_tokens=6,
            )
        ),
    )

    # User typed 999, but it is NOT in app.approved_numbers -> still rejected.
    with pytest.raises(GatewayError) as exc_info:
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Is the fee 999 BDT?")],
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(add=MagicMock()),
        )
    assert exc_info.value.status_code == 502
    assert exc_info.value.code == "unapproved_figure"
    assert logged[-1]["reject_reason"] == "unapproved_figure"

    # Cached reply with unapproved figure is also rejected.
    monkeypatch.setattr(
        pipeline,
        "lookup_cache",
        AsyncMock(
            return_value=CachedReply(
                model="mock-model",
                content="Daily limit is 5,000 BDT.",
                prompt_tokens=3,
                completion_tokens=4,
            )
        ),
    )
    with pytest.raises(GatewayError) as exc_cached:
        await run_chat_pipeline(
            auth_header="Bearer gw_dummy",
            payload=ChatCompletionRequest(
                model="auto",
                messages=[ChatMessage(role="user", content="Limit?")],
            ),
            request_id=str(uuid.uuid4()),
            body_bytes=32,
            settings=Settings(usd_to_bdt_rate=Decimal("100")),
            session=AsyncMock(add=MagicMock()),
            cache_safe=True,
        )
    assert exc_cached.value.status_code == 502
    assert exc_cached.value.code == "unapproved_figure"
