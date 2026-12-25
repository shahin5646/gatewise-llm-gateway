"""Mask mobile numbers, account numbers, NIDs, and emails (PII-01, PII-02)."""

import re
import secrets
from collections.abc import Callable

BANGLA_TO_LATIN = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")

EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_PHONE_SEP = r"[\s.\-\u2010-\u2014\u2212]?"
_HORIZ_SEP = r"[ \t.\-\u2010-\u2014\u2212]"
# PII-02: match mobile numbers before 13-digit NIDs so 8801XXXXXXXXX is PHONE.
PHONE_RE = re.compile(
    rf"(?<!\d)(?:\+?880{_PHONE_SEP}\(?0?1|\(?01)[3-9](?:\)?{_PHONE_SEP}\d){{8}}(?!\d)"
)
# Unlabelled 12-digit Rocket numbers (11-digit BD mobile prefix + 1 check digit).
ROCKET_RE = re.compile(
    rf"(?<!\d)(?:\+?880{_HORIZ_SEP}?\(?0?1|\(?01)[3-9](?:\)?{_HORIZ_SEP}?\d){{9}}(?!\d)"
)
_ACCT_LABEL = (
    r"(?<![A-Za-z0-9_\u0980-\u09FF/])"
    r"(?:"
    r"(?:bank[ \t]+)?(?:account|acct\.?|acc\.?)(?![A-Za-z0-9_])"
    r"(?:[ \t]+(?:no\.?|number|num|নম্বর|নং|নাম্বার)(?![A-Za-z0-9_\u0980-\u09FF]))?"
    r"|"
    r"(?:bank[ \t]+)?a/c(?![A-Za-z0-9_/])"
    r"(?:[ \t]+(?:no\.?|number|num)(?![A-Za-z0-9_]))?"
    r"|"
    r"(?:bank[ \t]+)?a\.?c(?:[ \t]*\.[ \t]*|[ \t]+)(?:no\.?|number|num)(?![A-Za-z0-9_])"
    r"|"
    r"hish?ab[ \t]+(?:no\.?|number|num|নম্বর|নং|নাম্বার)(?![A-Za-z0-9_\u0980-\u09FF])"
    r"|"
    r"(?:ব্যাংক[ \t]+)?হিসাব[ \t]+(?:নম্বর|নং|নাম্বার)(?:টি)?(?![A-Za-z0-9_\u0980-\u09FF])"
    r"|"
    r"(?:ব্যাংক[ \t]+)?(?:একাউন্ট|অ্যাকাউন্ট)(?:টি|ের)?(?![A-Za-z0-9_\u0980-\u09FF])"
    r"(?:[ \t]+(?:নম্বর|নং|নাম্বার|no\.?|number)(?![A-Za-z0-9_\u0980-\u09FF]))?"
    r")"
)
_ACCT_CONNECTOR = (
    r"(?:[ \t]+(?:is|হলো|হল|হয়|holo|hocche)(?![A-Za-z0-9_\u0980-\u09FF]))?"
    r"(?:"
    r"[ \t]*[:#=\-\u2010-\u2014\u2212]+[ \t]*"
    r"|(?<=\.)[ \t]*"
    r"|[ \t]+"
    r")"
)
ACCOUNT_CONTEXT_RE = re.compile(
    rf"{_ACCT_LABEL}{_ACCT_CONNECTOR}(\d(?:{_HORIZ_SEP}?\d){{7,}})",
    re.IGNORECASE,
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
_TRAILING_AMOUNT_UNIT_RE = re.compile(
    r"^[ \t]*(?:BDT|TK|৳|টাকা|taka|%|lakhs?|হাজার|crore|কোটি)"
    r"(?![A-Za-z0-9_\u0980-\u09FF])",
    re.IGNORECASE,
)
_TRAILING_ROCKET_UNIT_RE = re.compile(
    r"^[ \t]*(?:BDT|TK|৳|টাকা|taka|%|lakhs?|হাজার|crore|কোটি|times?|জন|বার)"
    r"(?![A-Za-z0-9_\u0980-\u09FF])",
    re.IGNORECASE,
)
_TRAILING_SPACED_DATE_RE = re.compile(
    r"[ \t]+(?:\d{4}[.\-\u2010-\u2014\u2212]\d{2}[.\-\u2010-\u2014\u2212]\d{2}"
    r"|\d{2}[.\-\u2010-\u2014\u2212]\d{2}[.\-\u2010-\u2014\u2212](?:19|20)\d{2})$"
)
_TRAILING_SPACED_NUM_RE = re.compile(r"([ \t]+\d+(?:\.\d+)?)$")
_DATE_LIKE_RE = re.compile(
    r"^(?:"
    r"\d{4}[.\-\u2010-\u2014\u2212](?:0?[1-9]|1[0-2])[.\-\u2010-\u2014\u2212]"
    r"(?:0?[1-9]|[12]\d|3[01])"
    r"|(?:0?[1-9]|[12]\d|3[01])[.\-\u2010-\u2014\u2212](?:0?[1-9]|1[0-2])"
    r"[.\-\u2010-\u2014\u2212](?:19|20)\d{2}"
    r"|(?:0?[1-9]|1[0-2])[.\-\u2010-\u2014\u2212](?:0?[1-9]|[12]\d|3[01])"
    r"[.\-\u2010-\u2014\u2212](?:19|20)\d{2}"
    r")$"
)
# Streaming prefix holdback patterns matching incomplete label/digit tails up to '$'.
_STREAM_CONN_WORD = (
    r"(?:account|id|no\.?|number|num|is|holo|hocche|"
    r"পরিচয়পত্র|হিসাব(?:টি)?|একাউন্ট(?:টি|ের)?|অ্যাকাউন্ট(?:টি|ের)?|"
    r"নম্বর(?:টি)?|নং|নাম্বার|হলো|হল|হয়)"
)
_STREAM_PENDING_LABEL_RE = re.compile(
    r"(?<![A-Za-z0-9_\u0980-\u09FF/])"
    r"(?:"
    r"bank|account|acct\.?|acc\.?|a/c|a\.?c\.?|hish?ab|"
    r"ব্যাংক|হিসাব|একাউন্ট|অ্যাকাউন্ট|"
    r"nid|national[ \t]+id|জাতীয়[ \t]*পরিচয়পত্র|জাতীয়|এনআইডি"
    r")"
    rf"(?:[ \t]+{_STREAM_CONN_WORD})*"
    r"(?:[ \t]*[:#=\-.\u2010-\u2014\u2212/])*[ \t]*"
    r"(?:[0-9০-৯][ \t.\-\u2010-\u2014\u2212]*)*$",
    re.IGNORECASE,
)
_STREAM_PENDING_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+?880[ \t.\-\u2010-\u2014\u2212]*\(?0?1|\(?01)"
    r"[3-9][0-9০-৯() \t.\-\u2010-\u2014\u2212]*$"
)


def _has_protected_prefix(normalised: str, start: int) -> bool:
    return bool(PROTECTED_PREFIX_RE.search(normalised[max(0, start - 40) : start]))


def _account_span_if_valid(
    normalised: str, start: int, end: int
) -> tuple[int, int] | None:
    """Validate/trim a labelled account span, keeping phones/decimals/dates safe."""
    cand = normalised[start:end]
    date_tail = _TRAILING_SPACED_DATE_RE.search(cand)
    if date_tail:
        cand = cand[: date_tail.start()]
        end = start + len(cand)

    if _TRAILING_AMOUNT_UNIT_RE.match(normalised[end:]):
        num_tail = _TRAILING_SPACED_NUM_RE.search(cand)
        if num_tail and not re.fullmatch(r"\d{1,3}(?:[ \t]\d{3})+", cand):
            cand = cand[: num_tail.start()]
            end = start + len(cand)
        else:
            return None

    if not cand or _has_protected_prefix(normalised, start):
        return None
    if cand.count(".") == 1:
        return None
    if _DATE_LIKE_RE.match(cand):
        return None
    if re.match(r"^[.,/]\d|^[A-Za-z_]", normalised[end:]):
        return None
    if _TRAILING_AMOUNT_UNIT_RE.match(normalised[end:]):
        return None

    digits = re.sub(r"\D", "", cand)
    if not (8 <= len(digits) <= 17):
        return None
    if PHONE_RE.fullmatch(cand) is not None:
        return None
    return (start, end)


def _iter_account_spans(normalised: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for match in ACCOUNT_CONTEXT_RE.finditer(normalised):
        valid = _account_span_if_valid(normalised, *match.span(1))
        if valid is not None:
            spans.append(valid)
    return spans


def _iter_rocket_spans(normalised: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for match in ROCKET_RE.finditer(normalised):
        start, end = match.span()
        cand = normalised[start:end]
        if _has_protected_prefix(normalised, start):
            continue
        if cand.count(".") == 1:
            continue
        if re.match(r"^[.,/]\d|^[A-Za-z0-9_]", normalised[end:]):
            continue
        if re.search(r"[ \t]\d$", cand) and (
            _TRAILING_ROCKET_UNIT_RE.match(normalised[end:])
            or re.match(r"^[.)]", normalised[end:])
        ):
            continue
        spans.append((start, end))
    return spans


def _replace_spans(
    text: str,
    spans: list[tuple[int, int]],
    kind: str,
    mapping: dict[str, str],
    tag: str,
) -> str:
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
        if not (skip_protected and _has_protected_prefix(normalised, m.start(group)))
    ]
    return _replace_spans(text, spans, kind, mapping, tag)


def _apply_span_finder(
    text: str,
    finder: Callable[[str], list[tuple[int, int]]],
    kind: str,
    mapping: dict[str, str],
    tag: str,
) -> str:
    normalised = text.translate(BANGLA_TO_LATIN)
    return _replace_spans(text, finder(normalised), kind, mapping, tag)


def pii_stream_hold_index(pending: str, limit: int) -> int:
    """Clamp streaming release limit so multi-word or partial PII spans stay intact."""
    if limit <= 0 or not pending:
        return limit

    normalised = pending.translate(BANGLA_TO_LATIN)
    held = limit

    for match in _STREAM_PENDING_LABEL_RE.finditer(normalised):
        if match.start() < held:
            held = match.start()
            break

    for match in _STREAM_PENDING_PHONE_RE.finditer(normalised):
        if match.start() < held:
            held = match.start()
            break

    for match in ACCOUNT_CONTEXT_RE.finditer(normalised):
        valid = _account_span_if_valid(normalised, *match.span(1))
        if valid is None:
            continue
        full_start, full_end = match.start(), valid[1]
        if full_start < held and (full_end >= held or full_end == len(normalised)):
            held = full_start

    for match in NID_10_CONTEXT_RE.finditer(normalised):
        full_start, full_end = match.span()
        if full_start < held and (full_end >= held or full_end == len(normalised)):
            held = full_start

    for pattern, protected in (
        (EMAIL_RE, False),
        (ROCKET_RE, True),
        (PHONE_RE, False),
        (NID_13_17_RE, True),
    ):
        for match in pattern.finditer(normalised):
            if protected and _has_protected_prefix(normalised, match.start()):
                continue
            start, end = match.span()
            if start < held and (end >= held or end == len(normalised)):
                held = start

    return max(0, held)


def mask_text(
    text: str,
    mapping: dict[str, str] | None = None,
    tag: str | None = None,
) -> tuple[str, dict[str, str]]:
    """Mask emails, accounts, Rocket numbers, phones, and NIDs in one text string."""
    active_mapping = mapping if mapping is not None else {}
    active_tag = tag if tag is not None else secrets.token_hex(4)
    # Order: email -> labelled account -> 12-digit Rocket -> mobile -> NID.
    masked = _apply_pattern(text, EMAIL_RE, "EMAIL", active_mapping, active_tag)
    masked = _apply_span_finder(
        masked, _iter_account_spans, "ACCOUNT", active_mapping, active_tag
    )
    masked = _apply_span_finder(
        masked, _iter_rocket_spans, "ACCOUNT", active_mapping, active_tag
    )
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
