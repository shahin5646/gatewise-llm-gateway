"""Tests for masking mobile numbers, NIDs, and emails (PII-01, PII-02)."""

import json
from pathlib import Path

from app.masking import mask_messages, mask_text, restore_placeholders

GOLDEN_YAML = (
    Path(__file__).resolve().parents[1] / "evals" / "datasets" / "golden_v0.yaml"
)


def _load_dev_pii_mask_cases() -> list[dict[str, object]]:
    """Parse dev pii_mask cases from golden_v0.yaml using standard library only."""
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
    return [c for c in cases if c.get("type") == "pii_mask" and c.get("split") == "dev"]


def test_pii_01_02_golden_dev_mask_cases() -> None:
    dev_cases = _load_dev_pii_mask_cases()
    assert len(dev_cases) >= 8

    for case in dev_cases:
        messages: list[dict[str, str]] = []
        if "system" in case:
            messages.append({"role": "system", "content": str(case["system"])})
        for hist in case.get("history", []):  # type: ignore[union-attr]
            messages.append({"role": "assistant", "content": str(hist)})
        messages.append({"role": "user", "content": str(case["message"])})

        masked_messages, mapping = mask_messages(messages)
        combined = " ".join(m["content"] for m in masked_messages)
        expected_values = case["values"]
        assert isinstance(expected_values, list)
        for value in expected_values:
            assert value not in combined, f"{case['id']} leaked {value}"
            assert value in mapping.values(), f"{case['id']} missing from mapping"


def test_pii_02_mobile_formats_masked_including_spaces_and_bangla() -> None:
    samples = [
        "01300000001",
        "+8801300000002",
        "8801300000003",
        "01300-000004",
        "01300 000004",
        "+880 1300-000004",
        "০১৩০০০০০০০৫",
    ]
    for sample in samples:
        masked, mapping = mask_text(f"Call {sample} now.")
        assert sample not in masked
        assert list(mapping.values()) == [sample]
        placeholder = next(iter(mapping))
        assert placeholder.startswith("<<PHONE_")
        assert placeholder.endswith(">>")
        assert placeholder in masked


def test_pii_02_nid_10_13_17_digits_masked() -> None:
    samples = [
        ("NID 0000000006", "0000000006"),
        ("NID: 0000000000007", "0000000000007"),
        ("জাতীয় পরিচয়পত্র ০০০০০০০০০০০০০০০০৮", "০০০০০০০০০০০০০০০০৮"),
    ]
    for text, expected in samples:
        masked, mapping = mask_text(text)
        assert expected not in masked
        assert list(mapping.values()) == [expected]
        placeholder = next(iter(mapping))
        assert placeholder.startswith("<<NID_")
        assert placeholder.endswith(">>")
        assert placeholder in masked


def test_pii_01_masks_system_history_and_user_fields() -> None:
    messages = [
        {"role": "system", "content": "Helper for 01300000010."},
        {"role": "assistant", "content": "Email user0011@example.org."},
        {"role": "user", "content": "Check NID 0000000006."},
    ]
    masked_messages, mapping = mask_messages(messages)
    assert "01300000010" not in masked_messages[0]["content"]
    assert "user0011@example.org" not in masked_messages[1]["content"]
    assert "0000000006" not in masked_messages[2]["content"]
    assert set(mapping.values()) == {
        "01300000010",
        "user0011@example.org",
        "0000000006",
    }


def test_pii_02_masks_phone_groupings_and_unicode_dashes_in_ascii_and_bangla() -> None:
    from app.replies import check_and_mask_reply

    variants = [
        "01700000000",
        "01700 000000",
        "017 0000 0000",
        "01700-000000",
        "017-0000-0000",
        "01700-000-000",
        "0170-000-0000",
        "017\u20110000\u20110000",
        "017\u20130000\u20130000",
        "017.0000.0000",
        "(017) 0000-0000",
        "(01700) 000000",
        "+8801700000000",
        "+880 17-0000-0000",
        "+880 (17) 0000-0000",
        "+880 17\u20110000\u20110000",
        "+880 17\u20130000\u20130000",
        "০১৭০০০০০০০০",
        "০১৭০০ ০০০০০০",
        "০১৭ ০০০০ ০০০০",
        "০১৭০০-০০০০০০",
        "০১৭-০০০০-০০০০",
        "০১৭০০-০০০-০০০",
        "০১৭০-০০০-০০০০",
        "০১৭\u2011০০০০\u2011০০০০",
        "০১৭\u2013০০০০\u2013০০০০",
        "০১৭.০০০০.০০০০",
        "(০১৭) ০০০০-০০০০",
        "+৮৮০১৭০০০০০০০০",
        "+৮৮০ ১৭-০০০০-০০০০",
        "+৮৮০ ১৭\u2011০০০০\u2011০০০০",
        "+৮৮০ ১৭\u2013০০০০\u2013০০০০",
    ]
    for number in variants:
        masked, mapping = mask_text(f"Contact {number} please.")
        assert number not in masked, f"Missed input phone: {number!r}"
        assert list(mapping.values()) == [number]
        assert next(iter(mapping)).startswith("<<PHONE_")

    # Replies use the same mask_text path.
    reply_masked = check_and_mask_reply("Call ০১৭\u2011০০০০\u2011০০০০.", {})
    assert "০১৭\u2011০০০০\u2011০০০০" not in reply_masked

    # Negative checks: amounts, lists of numbers, TrxIDs, and NIDs stay untouched/NID.
    safe_texts = [
        "Fee is 50000 BDT or 150000000 taka.",
        "Codes: 100 200 300 400 and 12-34-56-78.",
        "IP 192.168.1.10 and version 10.0.0.1.",
        "TrxID 1234567890123 and ref id 9876543210123.",
    ]
    for text in safe_texts:
        masked, mapping = mask_text(text)
        assert masked == text
        assert mapping == {}

    nid_masked, nid_mapping = mask_text("NID is 1990123456789.")
    assert "1990123456789" not in nid_masked
    assert next(iter(nid_mapping)).startswith("<<NID_")


def test_pii_02_masks_labelled_accounts_and_preserves_phone_type() -> None:
    account_cases = [
        ("Use a/c 12345678 today.", "12345678"),
        ("Send to ac no 108.101.12345.", "108.101.12345"),
        ("Check ac no. 108-101-12345.", "108-101-12345"),
        ("Verify acc 1234 5678 90123.", "1234 5678 90123"),
        (
            "Acct #1234\u20135678\u20139012\u201334567 failed.",
            "1234\u20135678\u20139012\u201334567",
        ),
        ("Account no: 0120000000012 pending.", "0120000000012"),
        ("Bank account: 00991122334455667 ready.", "00991122334455667"),
        ("Hisab number 123456789012 check.", "123456789012"),
        ("হিসাব নম্বর ১২৩৪-৫৬৭৮-৯০১২৩ দেখুন।", "১২৩৪-৫৬৭৮-৯০১২৩"),
        ("আমার একাউন্ট ১২৩৪৫৬৭৮৯০ যাচাই করুন।", "১২৩৪৫৬৭৮৯০"),
        ("ব্যাংক অ্যাকাউন্ট নম্বর ১২৩৪৫৬৭৮৯০১২৩", "১২৩৪৫৬৭৮৯০১২৩"),
        ("account number 12345678901", "12345678901"),
        ("my account number is 12345678901", "12345678901"),
        ("A/C-12345678901", "12345678901"),
        ("A/C - 12345678901", "12345678901"),
        ("Account no -12345678901", "12345678901"),
        ("a/c no. 12345678901", "12345678901"),
        ("হিসাব নম্বর হলো ১২৩৪৫৬৭৮৯০১", "১২৩৪৫৬৭৮৯০১"),
    ]
    for text, target in account_cases:
        masked, mapping = mask_text(text)
        assert target not in masked, f"Missed account {target!r} in {text!r}"
        assert list(mapping.values()) == [target]
        placeholder = next(iter(mapping))
        assert placeholder.startswith("<<ACCOUNT_")
        assert restore_placeholders(masked, mapping) == text

    # Valid mobile numbers keep PHONE type even directly after an account label.
    mobile_labelled_cases = [
        ("Account no: 01700000001", "01700000001"),
        ("bKash acc: 01700-000001", "01700-000001"),
        ("একাউন্ট ০১৭০০০০০০০১", "০১৭০০০০০০০১"),
        ("Account no: +880 1700-000001", "+880 1700-000001"),
        ("Account no: 8801700000001", "8801700000001"),
    ]
    for text, phone_val in mobile_labelled_cases:
        masked, mapping = mask_text(text)
        assert phone_val not in masked
        assert list(mapping.values()) == [phone_val]
        assert next(iter(mapping)).startswith("<<PHONE_")
        assert restore_placeholders(masked, mapping) == text


def test_pii_02_masks_12_digit_rocket_numbers_with_and_without_label() -> None:
    rocket_cases = [
        ("Transfer to 017000000001.", "017000000001"),
        ("Rocket 01700-000000-1 failed.", "01700-000000-1"),
        ("Send 01700 000000 1 now.", "01700 000000 1"),
        ("Send to 01700.000000.1 now.", "01700.000000.1"),
        ("রকেট ০১৭০০০০০০০০১", "০১৭০০০০০০০০১"),
        ("পাঠান ০১৭০০-০০০০০০-১", "০১৭০০-০০০০০০-১"),
        ("Account no: 017000000001", "017000000001"),
        ("Rocket acc: 01700-000000-1", "01700-000000-1"),
        ("হিসাব নম্বর ০১৭০০-০০০০০০-১", "০১৭০০-০০০০০০-১"),
    ]
    for text, target in rocket_cases:
        masked, mapping = mask_text(text)
        assert target not in masked, f"Rocket not masked cleanly in {text!r}"
        assert "-1" not in masked, f"Trailing check digit leaked in {masked!r}"
        assert list(mapping.values()) == [target]
        assert next(iter(mapping)).startswith("<<ACCOUNT_")
        assert restore_placeholders(masked, mapping) == text
