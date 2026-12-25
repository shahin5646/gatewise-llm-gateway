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


def test_pii_02_03_nid_labels_masked_and_transaction_reference_ids_kept() -> None:
    must_mask_cases = [
        ("Please check my NID is 5556667778 today.", "5556667778"),
        ("আমার এনআইডি নম্বর ৪৪৪৫৫৫৬৬৬৭ যাচাই করুন।", "৪৪৪৫৫৫৬৬৬৭"),
        ("এনআইডি ৩৩৩৪৪৪৫৫৫৬ আপডেট করতে চাই।", "৩৩৩৪৪৪৫৫৫৬"),
        ("Unlabelled thirteen digit 2223334445556 here.", "2223334445556"),
        ("Unlabelled seventeen digit 22233344455566677 here.", "22233344455566677"),
    ]
    for text, target in must_mask_cases:
        masked, mapping = mask_text(text)
        assert target not in masked, f"Missed {target} in: {text}"
        assert target in mapping.values()

    must_keep_cases = [
        "Transaction ID is 9998887776665 and still pending.",
        "আমার ট্রানজেকশন আইডি ১১১২২২৩৩৩৪৪৪৫ চেক করুন।",
        "Reference number 7776665554443 for my support ticket.",
    ]
    for text in must_keep_cases:
        masked, mapping = mask_text(text)
        assert masked == text, f"False mask in: {text}"
        assert mapping == {}


def test_pii_02_03_nid_and_unlabelled_13_17_after_trx_or_amount_still_masked() -> None:
    cases = [
        (
            "TrxID 1112223334445 paid, my 2223334445556 is blocked.",
            "1112223334445",
            "2223334445556",
        ),
        (
            "Paid TK 500, NID is 5556667778.",
            "TK 500",
            "5556667778",
        ),
        (
            "ট্রানজেকশন আইডি ৯৯৯৮৮৮৭৭৭৬৬৬৫ এবং ৭৭৭৬৬৬৫৫৫৪৪৪৩৩৩২২",
            "৯৯৯৮৮৮৭৭৭৬৬৬৫",
            "৭৭৭৬৬৬৫৫৫৪৪৪৩৩৩২২",
        ),
        (
            "500 taka disi, kintu 6667778889990 number ta ki?",
            "500 taka",
            "6667778889990",
        ),
    ]
    for text, must_keep, must_mask in cases:
        masked, mapping = mask_text(text)
        assert must_keep in masked, f"Over-masked {must_keep} in: {text}"
        assert must_mask not in masked, f"Missed {must_mask} in: {text}"
        assert list(mapping.values()) == [must_mask]


def test_pii_03_account_rules_do_not_mask_non_accounts_or_decimals() -> None:
    must_keep = [
        "Please accept 12345678 immediately.",
        "Accepted 1234567890 for settlement.",
        "Unlabelled 108.101.12345 should stay.",
        "Account no: 12345678.50",
        "Account 12345678.50 BDT balance.",
        "Account limit is 50000000 BDT.",
        "What is the daily limit for your account? 50000000",
        "Account no: 50000000 BDT",
        "Account: 12345678 টাকা",
        "Account: 1,50,00,000 BDT",
        "Account TrxID 1234567890123",
        "Account opened 2026-12-25",
        "Account 2026-12-25",
        "Account 25.12.2026",
        "Account no: 1234567",
        "Account no: 123456789012345678",
        "Account balance: -12345678",
        "Account: -12345678 BDT",
        "হিসাব ৫০০০০০০০ টাকা",
        "Call 01700000001.\n1. Open the app.",
        "Call 01700000001 2 times",
    ]
    for text in must_keep:
        masked, mapping = mask_text(text)
        if "01700000001" in text:
            assert list(mapping.values()) == ["01700000001"]
            assert "\n1. Open the app." in masked or " 2 times" in masked
        else:
            assert masked == text, f"Unexpectedly masked: {text!r} -> {masked!r}"
            assert mapping == {}

    # Mixed account followed by a space-separated date or amount masks only the account.
    masked_amt, map_amt = mask_text("Account no 12345678 500 BDT")
    assert "500 BDT" in masked_amt
    assert list(map_amt.values()) == ["12345678"]

    masked_date, map_date = mask_text("Account no 12345678 2026-12-25")
    assert "2026-12-25" in masked_date
    assert list(map_date.values()) == ["12345678"]
