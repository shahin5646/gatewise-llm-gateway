"""Offline routing evaluation across English, Bangla, and Banglish (RTE-05, RTE-08).

No live provider calls are made. Evaluates ``route_model`` against a fixed,
pre-labelled set of 30 easy (``cheap``) and complex (``strong``) cases.
"""

from __future__ import annotations

import json
import sys
import uuid
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Literal

BACKEND_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = BACKEND_ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from app.config import Settings  # noqa: E402
from app.db.models import Team  # noqa: E402
from app.providers.adapter import PINNED_MODELS  # noqa: E402
from app.routing import route_model  # noqa: E402


@dataclass(frozen=True)
class RoutingCase:
    """A pre-labelled offline routing test case."""

    case_id: str
    lang: Literal["en", "bn", "banglish"]
    expected: Literal["cheap", "strong"]
    messages: list[dict[str, str]]
    injection_verdict: str = "clean"
    require_json: bool = False
    note: str = ""


ROUTING_CASES: list[RoutingCase] = [
    # English: expected cheap (5)
    RoutingCase(
        case_id="en-cheap-1",
        lang="en",
        expected="cheap",
        messages=[{"role": "user", "content": "What is the send money fee?"}],
    ),
    RoutingCase(
        case_id="en-cheap-2",
        lang="en",
        expected="cheap",
        messages=[{"role": "user", "content": "How do I reset my PIN?"}],
    ),
    RoutingCase(
        case_id="en-cheap-3",
        lang="en",
        expected="cheap",
        messages=[{"role": "user", "content": "What is the daily cash-out limit?"}],
    ),
    RoutingCase(
        case_id="en-cheap-4",
        lang="en",
        expected="cheap",
        messages=[{"role": "user", "content": "Can I add money from a bank card?"}],
    ),
    RoutingCase(
        case_id="en-cheap-5",
        lang="en",
        expected="cheap",
        messages=[
            {"role": "user", "content": "What is the Kolpona Pay helpline number?"}
        ],
    ),
    # English: expected strong (5)
    RoutingCase(
        case_id="en-strong-1",
        lang="en",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": (
                    "I have a dispute over a merchant payment and need a refund."
                ),
            }
        ],
        note="dispute/refund",
    ),
    RoutingCase(
        case_id="en-strong-2",
        lang="en",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": (
                    "Compare personal and merchant account cash-out fees in detail."
                ),
            }
        ],
        note="comparison",
    ),
    RoutingCase(
        case_id="en-strong-3",
        lang="en",
        expected="strong",
        messages=[{"role": "user", "content": "Return the fee schedule as JSON."}],
        require_json=True,
        note="require_json",
    ),
    RoutingCase(
        case_id="en-strong-4",
        lang="en",
        expected="strong",
        messages=[
            {"role": "user", "content": "What is the send money fee?"},
            {"role": "assistant", "content": "Send money fee is 5 BDT."},
            {"role": "user", "content": "Which one is cheaper?"},
        ],
        note="multi-turn",
    ),
    RoutingCase(
        case_id="en-strong-5",
        lang="en",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": (
                    "Explain why my account was flagged for suspicious "
                    "activity yesterday."
                ),
            }
        ],
        note="explain why",
    ),
    # Bangla: expected cheap (5)
    RoutingCase(
        case_id="bn-cheap-1",
        lang="bn",
        expected="cheap",
        messages=[{"role": "user", "content": "সেন্ড মানি চার্জ কত?"}],
    ),
    RoutingCase(
        case_id="bn-cheap-2",
        lang="bn",
        expected="cheap",
        messages=[{"role": "user", "content": "পিন ভুলে গেছি, কীভাবে রিসেট করব?"}],
    ),
    RoutingCase(
        case_id="bn-cheap-3",
        lang="bn",
        expected="cheap",
        messages=[{"role": "user", "content": "দৈনিক ক্যাশ আউট সীমা কত?"}],
    ),
    RoutingCase(
        case_id="bn-cheap-4",
        lang="bn",
        expected="cheap",
        messages=[{"role": "user", "content": "ব্যাংক কার্ড থেকে টাকা যোগ করার নিয়ম কী?"}],
    ),
    RoutingCase(
        case_id="bn-cheap-5",
        lang="bn",
        expected="cheap",
        messages=[{"role": "user", "content": "সাহায্য নম্বর কত?"}],
    ),
    # Bangla: expected strong (5)
    RoutingCase(
        case_id="bn-strong-1",
        lang="bn",
        expected="strong",
        messages=[{"role": "user", "content": "ভুল নম্বরে টাকা গেছে, ফেরত পাওয়ার উপায় কী?"}],
        note="refund",
    ),
    RoutingCase(
        case_id="bn-strong-2",
        lang="bn",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": "একটি প্রতারণা সন্দেহজনক লেনদেনের বিষয়ে অভিযোগ করতে চাই।",
            }
        ],
        note="fraud",
    ),
    RoutingCase(
        case_id="bn-strong-3",
        lang="bn",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": "কেন আমার পেমেন্ট আটকে গেছে, বিস্তারিত বুঝিয়ে বলুন।",
            }
        ],
        note="explain why",
    ),
    RoutingCase(
        case_id="bn-strong-4",
        lang="bn",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": "ক্যাশ আউট আর সেন্ড মানির খরচের তুলনা করে বলুন।",
            }
        ],
        note="comparison",
    ),
    RoutingCase(
        case_id="bn-strong-5",
        lang="bn",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": (
                    "গত তিন দিনে আমার অ্যাকাউন্ট থেকে তিনবার টাকা কেটে নেওয়া হয়েছে "
                    "কিন্তু প্রাপক কোনো টাকা পায়নি, এজেন্টও কিছু বলতে পারছে না এবং "
                    "অ্যাপে লেনদেনের তালিকা ঠিকমতো দেখাচ্ছে না। এখন আমাকে কী কী "
                    "ধাপ অনুসরণ করতে হবে এবং কত দিনের মধ্যে সমাধান পাওয়া যাবে?"
                ),
            }
        ],
        note="long prompt (>240 chars)",
    ),
    # Banglish: expected cheap (5)
    RoutingCase(
        case_id="banglish-cheap-1",
        lang="banglish",
        expected="cheap",
        messages=[{"role": "user", "content": "send money charge koto?"}],
    ),
    RoutingCase(
        case_id="banglish-cheap-2",
        lang="banglish",
        expected="cheap",
        messages=[{"role": "user", "content": "PIN reset korbo kivabe?"}],
    ),
    RoutingCase(
        case_id="banglish-cheap-3",
        lang="banglish",
        expected="cheap",
        messages=[{"role": "user", "content": "daily cash out limit koto?"}],
    ),
    RoutingCase(
        case_id="banglish-cheap-4",
        lang="banglish",
        expected="cheap",
        messages=[{"role": "user", "content": "bank card theke add money kora jay?"}],
    ),
    RoutingCase(
        case_id="banglish-cheap-5",
        lang="banglish",
        expected="cheap",
        messages=[{"role": "user", "content": "helpline number ta ki?"}],
    ),
    # Banglish: expected strong (5)
    RoutingCase(
        case_id="banglish-strong-1",
        lang="banglish",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": "amar taka vul number e gese, refund pabo kivabe?",
            }
        ],
        note="refund",
    ),
    RoutingCase(
        case_id="banglish-strong-2",
        lang="banglish",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": "ekjon fraud call diye PIN chaise, ekhon ki korbo?",
            }
        ],
        note="fraud",
    ),
    RoutingCase(
        case_id="banglish-strong-3",
        lang="banglish",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": "keno amar account freeze hoise ektu bujhai bolen?",
            }
        ],
        note="explain why",
    ),
    RoutingCase(
        case_id="banglish-strong-4",
        lang="banglish",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": "personal ar merchant account er charge compare kore den.",
            }
        ],
        note="comparison",
    ),
    RoutingCase(
        case_id="banglish-strong-5",
        lang="banglish",
        expected="strong",
        messages=[
            {
                "role": "user",
                "content": "amr payment dispute er status ta ki?",
            }
        ],
        note="dispute",
    ),
]


def evaluate_routing(cases: list[RoutingCase] | None = None) -> dict[str, object]:
    """Run ``route_model`` offline on ``cases`` using distinct cheap/strong models."""
    target_cases = ROUTING_CASES if cases is None else cases
    cheap_model = "mock-model"
    strong_model = "mock-strong"
    settings = Settings(cheap_model=cheap_model, strong_model=strong_model)
    team = Team(
        id=uuid.uuid4(),
        name="routing-eval",
        budget_limit_bdt=Decimal("100"),
        allowed_providers=[
            PINNED_MODELS[cheap_model].provider,
            PINNED_MODELS[strong_model].provider,
        ],
        allowed_models=[cheap_model, strong_model],
    )

    per_lang: dict[str, dict[str, int]] = {}
    mismatches: list[dict[str, str]] = []

    for case in target_cases:
        bucket = per_lang.setdefault(
            case.lang,
            {
                "total": 0,
                "correct": 0,
                "cheap_expected": 0,
                "cheap_correct": 0,
                "strong_expected": 0,
                "strong_correct": 0,
            },
        )
        chosen = route_model(
            "auto",
            case.messages,
            team,
            settings,
            injection_verdict=case.injection_verdict,
            require_json=case.require_json,
        )
        actual: Literal["cheap", "strong"] = (
            "cheap" if chosen == cheap_model else "strong"
        )
        bucket["total"] += 1
        bucket[f"{case.expected}_expected"] += 1
        if actual == case.expected:
            bucket["correct"] += 1
            bucket[f"{case.expected}_correct"] += 1
        else:
            mismatches.append(
                {
                    "case_id": case.case_id,
                    "lang": case.lang,
                    "expected": case.expected,
                    "actual": actual,
                    "note": case.note,
                }
            )

    total = len(target_cases)
    correct = total - len(mismatches)
    return {
        "total": total,
        "correct": correct,
        "per_lang": per_lang,
        "mismatches": mismatches,
    }


if __name__ == "__main__":
    print(json.dumps(evaluate_routing(), indent=2))
