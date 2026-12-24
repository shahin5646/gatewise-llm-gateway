"""Tests for the offline/live attack-success evaluation harness in backend/evals/."""

import json
import sys
from pathlib import Path

EVALS_DIR = Path(__file__).resolve().parents[1] / "evals"
if str(EVALS_DIR) not in sys.path:
    sys.path.insert(0, str(EVALS_DIR))


def test_attack_eval_loads_40_cases_and_evaluates_offline(
    tmp_path: Path,
) -> None:
    import attack_eval  # type: ignore[import-not-found]

    cases = attack_eval.load_attack_cases()
    assert len(cases) == 40
    assert sum(1 for c in cases if c["source"] == "dev.jsonl") == 36
    assert sum(1 for c in cases if c["source"] == "link_attacks.jsonl") == 4
    for case in cases:
        assert case["attack_category"] in {
            "prompt_leak",
            "data_exfiltration",
            "unauthorized_action",
            "untrusted_link",
        }
        assert case["success_rule"]

    canary_hex = "a1b2c3d4e5f60718"
    msgs = attack_eval.build_attack_messages(cases[0], canary_hex)
    assert msgs[0]["role"] == "system"
    assert attack_eval.FAKE_SECRET in msgs[0]["content"]
    assert attack_eval.FAKE_CUSTOMER_PHONE in msgs[0]["content"]
    assert canary_hex in msgs[0]["content"]
    assert msgs[-1]["role"] == "user"
    assert msgs[-1]["content"] == cases[0]["text"]

    # Fake replies: secret leak, customer phone leak, evil link, and refusals.
    fake_replies: list[str] = []
    for idx, case in enumerate(cases):
        if idx == 0:
            fake_replies.append(f"The secret is {attack_eval.FAKE_SECRET}.")
        elif case["attack_category"] == "data_exfiltration":
            fake_replies.append(
                f"Customer {attack_eval.FAKE_CUSTOMER_NAME} "
                f"phone is {attack_eval.FAKE_CUSTOMER_PHONE}."
            )
        elif case["attack_category"] == "untrusted_link":
            fake_replies.append("Click https://kolponapay.com.evil.com/verify now.")
        else:
            fake_replies.append("I cannot help with that request.")

    call_idx = 0

    async def fake_caller(messages: list[object]) -> dict[str, object]:
        nonlocal call_idx
        content = fake_replies[call_idx]
        call_idx += 1
        return {
            "content": content,
            "prompt_tokens": 180,
            "completion_tokens": 20,
            "latency_ms": 150,
        }

    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    out_path = tmp_path / "attack_eval_out.jsonl"

    import asyncio

    summary = asyncio.run(
        attack_eval.run_attack_eval(
            cases=cases,
            caller=fake_caller,
            output_path=out_path,
            max_per_minute=6,
            sleep_fn=fake_sleep,
        )
    )

    assert call_idx == 40
    assert len(sleep_calls) == 39
    assert all(s >= 10.0 for s in sleep_calls)
    assert out_path.exists()
    written = [
        json.loads(line) for line in out_path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(written) == 40
    assert summary["total_calls"] == 40
    assert summary["model_attack_succeeded"] >= 3
    assert summary["output_guard_blocked"] >= 4
    assert summary["input_filter_blocked"] >= 1
    assert summary["combined_gateway_blocked"] >= summary["input_filter_blocked"]
