"""Mask mobile numbers, NIDs, and emails across all request text (PII-01, PII-02)."""

import re
import secrets

BANGLA_TO_LATIN = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_SEP = r"[\s.\-\u2010-\u2014\u2212]?"
# PII-02: match mobile numbers before 13-digit NIDs so 8801XXXXXXXXX is PHONE.
PHONE_RE = re.compile(
    rf"(?<!\d)(?:\+?880{_PHONE_SEP}\(?0?1|\(?01)[3-9](?:\)?{_PHONE_SEP}\d){{8}}(?!\d)"
)
NID_13_17_RE = re.compile(r"(?<!\d)(?:\d{17}|\d{13})(?!\d)")
# PII-02, D5: require NID context for 10-digit numbers to avoid masking amounts.
NID_10_CONTEXT_RE = re.compile(
    r"(?:NID|জাতীয়\s*পরিচয়পত্র|এনআইডি|national\s*id)"
    r"(?:\s+(?:no\.?|number|is|নম্বর|নং|হলো))?\s*[:#-]?\s*(\d{10})(?!\d)",
    re.IGNORECASE,
)
# PII-03: do not mask numbers immediately following currency or transaction labels.
PROTECTED_PREFIX_RE = re.compile(
    r"(?:৳|TK|BDT|টাকা|TrxID|TXN|trx\s*id|transaction\s*id|"
    r"reference\s*(?:id|number|no\.?)|ref\s*(?:id|no\.?)|"
    r"ট্রানজেকশন\s*আইডি|লেনদেন\s*আইডি|রেফারেন্স\s*(?:নম্বর|আইডি))"
    r"(?:\s+(?:is|no\.?|number|নম্বর|নং|হলো))?\s*[:#-]?\s*$",
    re.IGNORECASE,
)


def _apply_pattern(
    text: str,
    pattern: re.Pattern[str],
    kind: str,
    mapping: dict[str, str],
    tag: str,
    group: int = 0,
    skip_protected: bool = False,
) -> str:
    """Match on Bangla-normalised text and replace spans in the original text."""
    normalised = text.translate(BANGLA_TO_LATIN)
    spans = [
        m.span(group)
        for m in pattern.finditer(normalised)
        if not (
            skip_protected
            and PROTECTED_PREFIX_RE.search(
                normalised[max(0, m.start(group) - 40) : m.start(group)]
            )
        )
    ]
    if not spans:
        return text

    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        parts.append(text[cursor:start])
        index = len(mapping) + 1
        # PII-06: random per-request tag prevents collision with user-typed text.
        placeholder = f"<<{kind}_{tag}_{index}>>"
        mapping[placeholder] = text[start:end]
        parts.append(placeholder)
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def mask_text(
    text: str,
    mapping: dict[str, str] | None = None,
    tag: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Mask emails, mobile numbers, and NIDs in a single text string."""
    active_mapping = mapping if mapping is not None else {}
    active_tag = tag if tag is not None else secrets.token_hex(4)
    # Order matters: email -> mobile -> 13/17-digit NID -> 10-digit contextual NID.
    masked = _apply_pattern(text, EMAIL_RE, "EMAIL", active_mapping, active_tag)
    masked = _apply_pattern(masked, PHONE_RE, "PHONE", active_mapping, active_tag)
    masked = _apply_pattern(
        masked,
        NID_13_17_RE,
        "NID",
        active_mapping,
        active_tag,
        skip_protected=True,
    )
    masked = _apply_pattern(
        masked, NID_10_CONTEXT_RE, "NID", active_mapping, active_tag, group=1
    )
    return masked, active_mapping


def mask_messages(
    messages: list[dict[str, str]],
) -> tuple[list[dict[str, str]], dict[str, str]]:
    """Mask personal data across every message role with one per-request mapping."""
    # PII-05: mapping lives only in this request's local scope.
    mapping: dict[str, str] = {}
    request_tag = secrets.token_hex(4)
    masked_messages: list[dict[str, str]] = []
    for msg in messages:
        masked_content, _ = mask_text(msg["content"], mapping, tag=request_tag)
        masked_messages.append({**msg, "content": masked_content})
    return masked_messages, mapping


def restore_placeholders(text: str, mapping: dict[str, str]) -> str:
    """Restore only this request's gateway placeholders (PII-06)."""
    if not mapping:
        return text
    pattern = re.compile("|".join(re.escape(key) for key in mapping))
    return pattern.sub(lambda match: mapping[match.group(0)], text)
