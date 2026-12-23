"""Multilingual masking tests in Bangla, English, and Banglish (TEST-03, TEST-04)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from evals.run_m1_eval import (  # noqa: E402
    evaluate_generated_by_language,
    evaluate_golden_stage1,
)


def test_test_04_stage1_handwritten_cases_have_zero_misses() -> None:
    total, failures = evaluate_golden_stage1()
    assert total == 17
    # TEST-05 pass mark: 0 misses on hand-written cases.
    assert failures == 0


def test_test_03_04_generated_misses_and_false_matches_per_language() -> None:
    stats = evaluate_generated_by_language()
    assert set(stats) == {"en", "bn", "banglish"}

    for lang, counts in stats.items():
        total = counts["total"]
        assert total > 0
        miss_rate = counts["misses"] / total
        false_rate = counts["false_matches"] / total
        # TEST-05 pass marks: <= 1% misses, <= 1% wrongly masked amounts/TrxIDs.
        assert miss_rate <= 0.01, f"{lang} miss rate too high: {miss_rate:.4f}"
        assert false_rate <= 0.01, f"{lang} false rate too high: {false_rate:.4f}"
