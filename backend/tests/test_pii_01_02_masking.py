"""Tests for masking mobile numbers, NIDs, and emails (PII-01, PII-02)."""

import json
from pathlib import Path

from app.masking import mask_messages, mask_text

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
