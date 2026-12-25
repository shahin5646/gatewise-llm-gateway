"""Tests for T30: exact context, number, date, and negation cache guards."""

import uuid
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.cache import build_context_hash, build_guard_signature
from app.config import Settings, derive_test_database_url, normalize_database_url
from app.db.models import Team
from app.main import create_app
from app.providers import adapter as provider_adapter
from app.providers.mock import MockProviderResult


def _ensure_test_db() -> str:
    raw_url = Settings().database_url
    if not raw_url:
        pytest.skip("DATABASE_URL is not configured")
    return normalize_database_url(derive_test_database_url(raw_url))


def _load_qdrant_api_key() -> str:
    configured = Settings().qdrant_api_key
    if configured:
        return configured
    root_env = Path(__file__).resolve().parents[2] / ".env"
    if root_env.is_file():
        for line in root_env.read_text(encoding="utf-8").splitlines():
            if line.startswith("QDRANT_API_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


def test_cac_04_context_hash_tracks_system_history_model_and_settings() -> None:
    base_msgs = [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hello"},
        {"role": "user", "content": "What is the fee?"},
    ]
    base = build_context_hash(
        requested_model="auto",
        max_tokens=200,
        response_format=None,
        messages=base_msgs,
    )
    # Changing only the last user message keeps the same context_hash.
    same_ctx = build_context_hash(
        requested_model="auto",
        max_tokens=200,
        response_format=None,
        messages=[*base_msgs[:-1], {"role": "user", "content": "Different question"}],
    )
    assert same_ctx == base

    assert (
        build_context_hash(
            requested_model="mock-model",
            max_tokens=200,
            response_format=None,
            messages=base_msgs,
        )
        != base
    )
    assert (
        build_context_hash(
            requested_model="auto",
            max_tokens=300,
            response_format=None,
            messages=base_msgs,
        )
        != base
    )
    assert (
        build_context_hash(
            requested_model="auto",
            max_tokens=200,
            response_format={"type": "json_object"},
            messages=base_msgs,
        )
        != base
    )
    assert (
        build_context_hash(
            requested_model="auto",
            max_tokens=200,
            response_format=None,
            messages=[{"role": "system", "content": "Be detailed."}, *base_msgs[1:]],
        )
        != base
    )


def test_cac_05_guard_signature_distinguishes_numbers_dates_and_negations() -> None:
    assert build_guard_signature("Can I send 500 BDT?") != build_guard_signature(
        "Can't I send 500 BDT?"
    )
    assert build_guard_signature("Can I send 500 BDT?") != build_guard_signature(
        "Can I send 5000 BDT?"
    )
    assert build_guard_signature("Limit on 2026-12-24") != build_guard_signature(
        "Limit on 2026-12-25"
    )
    assert build_guard_signature("৫০০ টাকা পাঠানো যাবে") != build_guard_signature(
        "৫০০ টাকা পাঠানো যাবে না"
    )
    assert build_guard_signature("৫০০ টাকা পাঠানো যাবে") != build_guard_signature(
        "৫০০০ টাকা পাঠানো যাবে"
    )
    assert build_guard_signature("500 taka pathano jabe") != build_guard_signature(
        "500 taka pathano jabe na"
    )


def test_cac_05_cache_normalization_variants_and_near_misses() -> None:
    from app.cache.store import embed_text_local

    def _cosine(a: str, b: str) -> float:
        va, vb = embed_text_local(a), embed_text_local(b)
        return sum(x * y for x, y in zip(va, vb, strict=True))

    # Formatting, Unicode, punctuation, comma, and Bangla/ASCII digit variants match.
    for q1, q2 in (
        ("What is the send money fee?", "what   is  the  send  money  fee?!"),
        ("Daily limit is 25,000 BDT.", "Daily limit is 25000 BDT!"),
        ("সেন্ড মানি চার্জ ৫০০ টাকা?", "সেন্ড  মানি চার্জ 500 টাকা।"),
        ("দৈনিক সীমা ২৫,০০০ টাকা।", "দৈনিক সীমা 25000 টাকা!"),
        ("send money charge 500 taka?", "send  money charge ৫০০ taka?!"),
        ("cash-out fee koto?", "cash out fee koto!"),
    ):
        assert build_guard_signature(q1) == build_guard_signature(q2)
        assert _cosine(q1, q2) >= 0.95

    # Different numbers/negations/products/signs/currencies/separators must not hit.
    for q1, q2 in (
        ("Daily limit is 5,000 BDT.", "Daily limit is 25,000 BDT."),
        ("What is the send money fee?", "What is the cash-out fee?"),
        ("সেন্ড মানি চার্জ কত?", "ক্যাশ আউট চার্জ কত?"),
        ("Fee is 5.5%.", "Fee is 55%."),
        ("Balance change is -500.", "Balance change is 500."),
        ("Balance change is \u2212500.", "Balance change is 500."),
        ("Adjustment is +5 BDT.", "Adjustment is -5 BDT."),
        ("Charge is $100.", "Charge is 100."),
        ("Charge is ₹100.", "Charge is ৳100."),
        ("Processing takes 5-10 minutes.", "Processing takes 510 minutes."),
        ("সময় লাগে ৫-১০ মিনিট।", "সময় লাগে ৫১০ মিনিট।"),
        ("Ratio is 1/2.", "Ratio is 12."),
        ("অনুপাত ১/২।", "অনুপাত ১২।"),
        ("Limit on 2026-12-24.", "Limit on 2026-12-25."),
        ("Balance change is -$500.", "Balance change is $500."),
        ("Balance change is -৳500.", "Balance change is ৳500."),
        ("Balance change is \u2212₹500.", "Balance change is ₹500."),
        ("Balance change is ৳-500.", "Balance change is ৳500."),
        ("ব্যালেন্স পরিবর্তন -৳৫০০।", "ব্যালেন্স পরিবর্তন ৳৫০০।"),
        ("ব্যালেন্স পরিবর্তন ৳-৫০০।", "ব্যালেন্স পরিবর্তন ৳৫০০।"),
    ):
        hits = build_guard_signature(q1) == build_guard_signature(q2) and (
            _cosine(q1, q2) >= 0.95
        )
        assert not hits, f"Unexpected cache hit between {q1!r} and {q2!r}"


@pytest.mark.integration
@pytest.mark.anyio
async def test_cac_04_05_near_miss_cases_miss_in_qdrant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    test_url = _ensure_test_db()
    qdrant_key = _load_qdrant_api_key()
    if not qdrant_key:
        pytest.skip("QDRANT_API_KEY is not configured")

    admin_token = "test-admin-secret-value"
    settings = Settings(
        database_url=test_url,
        admin_token=admin_token,
        usd_to_bdt_rate=Decimal("100.00"),
        qdrant_api_key=qdrant_key,
    )
    app = create_app(settings)
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    team_id: str | None = None
    provider_calls = 0

    async def _counting_mock(
        model: str, messages: list[dict[str, str]]
    ) -> MockProviderResult:
        nonlocal provider_calls
        provider_calls += 1
        return MockProviderResult(
            model=model,
            content=f"reply #{provider_calls}",
            prompt_tokens=3,
            completion_tokens=2,
        )

    monkeypatch.setattr(provider_adapter, "call_mock_provider", _counting_mock)
    tag = uuid.uuid4().hex[:8]

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            team_id = (
                await client.post(
                    "/admin/teams",
                    json={
                        "name": f"guard-{tag}",
                        "budget_limit_bdt": "100.000000",
                        "allowed_providers": ["mock"],
                        "allowed_models": ["mock-model"],
                    },
                    headers=admin_headers,
                )
            ).json()["id"]
            app_id = (
                await client.post(
                    "/admin/apps",
                    json={"team_id": team_id, "name": "guard-app"},
                    headers=admin_headers,
                )
            ).json()["id"]
            raw_key = (
                await client.post(
                    "/admin/keys", json={"app_id": app_id}, headers=admin_headers
                )
            ).json()["api_key"]
            headers = {"Authorization": f"Bearer {raw_key}", "X-Cache-Safe": "true"}

            base_body = {
                "model": "auto",
                "max_tokens": 200,
                "messages": [
                    {"role": "system", "content": "Be brief."},
                    {
                        "role": "user",
                        "content": f"Can I send 500 BDT on 2026-12-24? tag {tag}",
                    },
                ],
            }
            # 1. Seed cache
            assert (
                await client.post(
                    "/v1/chat/completions", json=base_body, headers=headers
                )
            ).status_code == 200
            assert provider_calls == 1

            # 2. Exact repeat -> hit
            hit = await client.post(
                "/v1/chat/completions", json=base_body, headers=headers
            )
            assert hit.status_code == 200
            assert provider_calls == 1

            # 3. Near-misses (system, max_tokens, model, negation, number, date) -> miss
            near_misses = [
                {
                    **base_body,
                    "messages": [
                        {"role": "system", "content": "Be detailed."},
                        base_body["messages"][1],
                    ],
                },
                {**base_body, "max_tokens": 300},
                {**base_body, "model": "mock-model"},
                {
                    **base_body,
                    "messages": [
                        {"role": "system", "content": "Be brief."},
                        {
                            "role": "user",
                            "content": f"Can't I send 500 BDT on 2026-12-24? tag {tag}",
                        },
                    ],
                },
                {
                    **base_body,
                    "messages": [
                        {"role": "system", "content": "Be brief."},
                        {
                            "role": "user",
                            "content": f"Can I send 5000 BDT on 2026-12-24? tag {tag}",
                        },
                    ],
                },
                {
                    **base_body,
                    "messages": [
                        {"role": "system", "content": "Be brief."},
                        {
                            "role": "user",
                            "content": f"Can I send 500 BDT on 2026-12-25? tag {tag}",
                        },
                    ],
                },
            ]
            for idx, body in enumerate(near_misses, start=2):
                resp = await client.post(
                    "/v1/chat/completions", json=body, headers=headers
                )
                assert resp.status_code == 200
                assert provider_calls == idx
    finally:
        db_engine = getattr(app.state, "db_engine", None)
        if db_engine is not None:
            await db_engine.dispose()

    if team_id is not None:
        engine = create_engine(test_url)
        try:
            with Session(engine) as session:
                team = session.scalar(select(Team).where(Team.id == uuid.UUID(team_id)))
                if team is not None:
                    session.delete(team)
                    session.commit()
        finally:
            engine.dispose()
