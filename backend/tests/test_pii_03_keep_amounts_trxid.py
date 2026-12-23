"""Tests that amounts and transaction IDs are not masked (PII-03)."""

import json
import random
import sys
from pathlib import Path

from app.masking import mask_text

REPO_ROOT = Path(__file__).resolve().parents[2]
GOLDEN_YAML = (
    Path(__file__).resolve().parents[1] / "evals" / "datasets" / "golden_v0.yaml"
)


def test_pii_03_golden_dev_keep_case_unchanged() -> None:
    lines = GOLDEN_YAML.read_text(encoding="utf-8").splitlines()
    g12_message = ""
    in_g12 = False
    for line in lines:
        if line == '  - id: "G12"':
            in_g12 = True
        elif in_g12 and line.startswith("    message: "):
            g12_message = json.loads(line.removeprefix("    message: "))
            break

    assert g12_message
    masked, mapping = mask_text(g12_message)
    assert masked == g12_message
    assert mapping == {}


def test_pii_03_amounts_and_trxids_not_masked() -> None:
    samples = [
        "Refund of ৳1500000000 is pending.",
        "Transfer ৳1500000000000 failed.",
        "Amount TK 1234567890123 and BDT 50000.",
        "রিফান্ড ৳৫০০০ এখনো আসেনি।",
        "TrxID TEST000013 and TXN 1234567890123.",
    ]
    for sample in samples:
        masked, mapping = mask_text(sample)
        assert masked == sample
        assert mapping == {}


def test_pii_03_mixed_pii_and_amount_keeps_amount() -> None:
    text = "Customer 01300000001, NID 0000000002, refund ৳500, TrxID TEST000013."
    masked, mapping = mask_text(text)
    assert "01300000001" not in masked
    assert "0000000002" not in masked
    assert "৳500" in masked
    assert "TrxID TEST000013" in masked
    assert set(mapping.values()) == {"01300000001", "0000000002"}


def test_pii_03_false_match_rate_on_generated_data() -> None:
    sys.path.insert(0, str(REPO_ROOT / "data"))
    import generate  # type: ignore[import-not-found]

    rng = random.Random(generate.SEED)
    rows = [generate.make_row(i, rng) for i in range(1, generate.COUNT + 1)]

    false_matches = 0
    for row in rows:
        masked, _ = mask_text(row["message"])
        for keep_val in row["keep"]:
            if keep_val not in masked:
                false_matches += 1

    # TEST-05 pass mark: wrongly masked amounts or transaction IDs at most 1%.
    assert false_matches / len(rows) <= 0.01
    assert false_matches == 0
