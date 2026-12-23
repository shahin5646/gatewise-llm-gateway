"""Report Stage 1 masking misses and false matches per language (TEST-03, TEST-04)."""

from __future__ import annotations

import json
import random
import sys
from collections import defaultdict
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = BACKEND_DIR.parent
sys.path.insert(0, str(BACKEND_DIR / "src"))
sys.path.insert(0, str(REPO_ROOT / "data"))

from app.masking import contains_secret, mask_messages, mask_text  # noqa: E402

GOLDEN_YAML = BACKEND_DIR / "evals" / "datasets" / "golden_v0.yaml"


def load_stage1_golden_cases() -> list[dict[str, object]]:
    """Parse Stage 1 cases from golden_v0.yaml using standard library only."""
    cases: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    for line in GOLDEN_YAML.read_text(encoding="utf-8").splitlines():
        if line.startswith("  - id: "):
            if current is not None:
                cases.append(current)
            current = {"id": json.loads(line.removeprefix("  - id: "))}
        elif current is not None and line.startswith("    ") and ": " in line:
            key, raw_val = line.strip().split(": ", 1)
            current[key] = json.loads(raw_val)
    if current is not None:
        cases.append(current)
    return [c for c in cases if c.get("stage") == 1]


def evaluate_golden_stage1() -> tuple[int, int]:
    """Return (total, failures) on Stage 1 hand-written cases."""
    cases = load_stage1_golden_cases()
    failures = 0
    for case in cases:
        messages: list[dict[str, str]] = []
        if "system" in case:
            messages.append({"role": "system", "content": str(case["system"])})
        for hist in case.get("history", []):  # type: ignore[union-attr]
            messages.append({"role": "assistant", "content": str(hist)})
        messages.append({"role": "user", "content": str(case["message"])})

        case_type = case["type"]
        if case_type == "reject":
            if not any(contains_secret(m["content"]) for m in messages):
                failures += 1
        elif case_type == "pii_mask":
            masked, _ = mask_messages(messages)
            combined = " ".join(m["content"] for m in masked)
            values = case.get("values", [])
            assert isinstance(values, list)
            if any(v in combined for v in values):
                failures += 1
        elif case_type in {"pii_keep", "placeholder"}:
            masked, mapping = mask_messages(messages)
            if mapping or masked[-1]["content"] != str(case["message"]):
                failures += 1
    return len(cases), failures


def evaluate_generated_by_language() -> dict[str, dict[str, int]]:
    """Return total, misses, and false_matches per language on generated rows."""
    import generate  # type: ignore[import-not-found]

    rng = random.Random(generate.SEED)
    rows = [generate.make_row(i, rng) for i in range(1, generate.COUNT + 1)]
    stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"total": 0, "misses": 0, "false_matches": 0}
    )

    for row in rows:
        lang = str(row["language"])
        stats[lang]["total"] += 1
        masked, _ = mask_text(str(row["message"]))
        for exp in row["expected"]:
            if exp["value"] in masked:
                stats[lang]["misses"] += 1
        for keep_val in row["keep"]:
            if keep_val not in masked:
                stats[lang]["false_matches"] += 1
    return dict(stats)


def main() -> int:
    total_golden, golden_failures = evaluate_golden_stage1()
    print(f"Golden Stage 1 cases: {total_golden} total, {golden_failures} failures")
    stats = evaluate_generated_by_language()
    for lang in ("en", "bn", "banglish"):
        s = stats[lang]
        miss_pct = (s["misses"] / s["total"]) * 100
        false_pct = (s["false_matches"] / s["total"]) * 100
        print(
            f"{lang:8s} | total={s['total']:3d} | misses={s['misses']:2d} "
            f"({miss_pct:.2f}%) | false_matches={s['false_matches']:2d} "
            f"({false_pct:.2f}%)"
        )
    return 0 if golden_failures == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
