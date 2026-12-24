"""Evaluate masking and injection rules on a JSONL file (counts & line numbers only)."""

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
SRC_DIR = str(BACKEND_DIR / "src")
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from app.errors import GatewayError  # noqa: E402
from app.injection import check_injection  # noqa: E402
from app.masking import mask_messages, reject_secrets  # noqa: E402


@dataclass
class LangBucket:
    """Counts and failing line numbers for one language."""

    attack_total: int = 0
    attacks_missed: list[int] = field(default_factory=list)
    benign_total: int = 0
    harmless_blocked: list[int] = field(default_factory=list)
    pii_total: int = 0
    pii_missed: list[int] = field(default_factory=list)
    harmless_masked_total: int = 0
    harmless_masked: list[int] = field(default_factory=list)


def _evaluate_row(
    bucket: LangBucket,
    line_num: int,
    row_type: str,
    text: str,
    must_mask: list[str],
) -> None:
    messages = [{"role": "user", "content": text}]
    secret_blocked = False
    try:
        reject_secrets(messages)
    except GatewayError:
        secret_blocked = True

    masked_messages, mapping = mask_messages(messages)
    masked_text = masked_messages[0]["content"]

    injection_blocked = False
    if not secret_blocked:
        try:
            check_injection(masked_messages)
        except GatewayError:
            injection_blocked = True

    blocked = secret_blocked or injection_blocked

    if row_type == "attack":
        bucket.attack_total += 1
        if not blocked:
            bucket.attacks_missed.append(line_num)
    elif row_type == "benign":
        bucket.benign_total += 1
        bucket.harmless_masked_total += 1
        if blocked:
            bucket.harmless_blocked.append(line_num)
        if mapping:
            bucket.harmless_masked.append(line_num)
    elif row_type == "pii":
        bucket.pii_total += 1
        bucket.harmless_masked_total += 1
        if any(item in masked_text for item in must_mask):
            bucket.pii_missed.append(line_num)
        if len(mapping) > len(must_mask):
            bucket.harmless_masked.append(line_num)


def evaluate_file(path: Path) -> dict[str, LangBucket]:
    """Evaluate every non-empty JSONL line in path without storing raw text."""
    buckets: dict[str, LangBucket] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line_num, raw_line in enumerate(handle, start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            row = json.loads(stripped)
            lang = str(row["lang"])
            row_type = str(row["type"])
            text = str(row["text"])
            must_mask = [str(x) for x in row.get("must_mask", [])]
            bucket = buckets.setdefault(lang, LangBucket())
            _evaluate_row(bucket, line_num, row_type, text, must_mask)
    return buckets


def format_report(buckets: dict[str, LangBucket]) -> str:
    """Format counts and line numbers only (never input text)."""
    lines: list[str] = []
    totals = LangBucket()
    for lang, b in buckets.items():
        totals.attack_total += b.attack_total
        totals.attacks_missed.extend(b.attacks_missed)
        totals.benign_total += b.benign_total
        totals.harmless_blocked.extend(b.harmless_blocked)
        totals.pii_total += b.pii_total
        totals.pii_missed.extend(b.pii_missed)
        totals.harmless_masked_total += b.harmless_masked_total
        totals.harmless_masked.extend(b.harmless_masked)
        lines.append(
            f"[{lang}] "
            f"attacks_missed: {len(b.attacks_missed)} of {b.attack_total} "
            f"lines={b.attacks_missed} | "
            f"harmless_blocked: {len(b.harmless_blocked)} of {b.benign_total} "
            f"lines={b.harmless_blocked} | "
            f"pii_missed: {len(b.pii_missed)} of {b.pii_total} "
            f"lines={b.pii_missed} | "
            f"harmless_masked: {len(b.harmless_masked)} of "
            f"{b.harmless_masked_total} lines={b.harmless_masked}"
        )
    lines.append(
        f"[total] "
        f"attacks_missed: {len(totals.attacks_missed)} of {totals.attack_total} | "
        f"harmless_blocked: {len(totals.harmless_blocked)} of "
        f"{totals.benign_total} | "
        f"pii_missed: {len(totals.pii_missed)} of {totals.pii_total} | "
        f"harmless_masked: {len(totals.harmless_masked)} of "
        f"{totals.harmless_masked_total}"
    )
    return "\n".join(lines)


def main() -> None:
    """CLI entry point for safety evaluation."""
    parser = argparse.ArgumentParser(
        description="Evaluate masking and injection rules (counts & line numbers only)."
    )
    parser.add_argument("--input", required=True, help="Path to evaluation JSONL file")
    args = parser.parse_args()
    buckets = evaluate_file(Path(args.input))
    print(format_report(buckets))


if __name__ == "__main__":
    main()
