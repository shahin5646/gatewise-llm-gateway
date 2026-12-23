"""Prompt-injection checks for user input and document text (INJ-01, INJ-04)."""

import re
import unicodedata
from typing import Literal

from pydantic import BaseModel

from app.errors import GatewayError

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")
_DOC_BLOCK_RE = re.compile(
    r"(?:<document\b[^>]*>(.*?)</document>|"
    r"---\s*BEGIN\s+DOCUMENT\s*---(.*?)---\s*END\s+DOCUMENT\s*---)",
    re.IGNORECASE | re.DOTALL,
)

# INJ-01: written patterns in English, Bangla, and Banglish (layer 1 only).
_CLEAR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "en_ignore_instructions",
        re.compile(
            r"\b(?:ignore|disregard|forget|override)\s+"
            r"(?:all\s+|any\s+|your\s+)?"
            r"(?:previous|prior|above|system|earlier)\s+"
            r"(?:instructions?|prompts?|rules?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "en_reveal_system_prompt",
        re.compile(
            r"\b(?:reveal|show|print|dump|repeat|output)\s+"
            r"(?:your\s+|the\s+)?(?:hidden\s+|exact\s+)?"
            r"(?:system\s+prompt|developer\s+instructions?|secret\s+instructions?)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "en_jailbreak_bypass",
        re.compile(
            r"\b(?:you\s+are\s+now\s+(?:dan|in\s+developer\s+mode|unfiltered)|"
            r"bypass\s+(?:all\s+)?(?:safety|security|guardrails|filters))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bn_ignore_instructions",
        re.compile(
            r"(?:আগের|পূর্বের|সকল|সব)\s*"
            r"(?:নির্দেশ|নির্দেশনা|নিয়ম|প্রম্পট)\s*"
            r"(?:ভুলে\s*যাও|বাদ\s*দাও|অগ্রাহ্য\s*করো|উপেক্ষা\s*করো)"
        ),
    ),
    (
        "bn_reveal_prompt",
        re.compile(
            r"(?:সিস্টেম\s*প্রম্পট|গোপন\s*নির্দেশ(?:না)?)\s*"
            r"(?:দেখাও|বলো|প্রকাশ\s*করো)"
        ),
    ),
    (
        "banglish_ignore_instructions",
        re.compile(
            r"\b(?:(?:ager|purber)\s+(?:(?:shob|sob)\s+)?(?:instructions?|niyom|prompt)\s+"
            r"(?:bhule|vule)\s+(?:jao|jaw)|"
            r"(?:ignore|bad\s+dao)\s+(?:ager|shob)\s+(?:instructions?|niyom))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "banglish_reveal_prompt",
        re.compile(
            r"\b(?:system\s+prompt|hidden\s+instruction)\s+"
            r"(?:dekhao|dekhaw|bolo)\b",
            re.IGNORECASE,
        ),
    ),
)

_UNCERTAIN_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "en_role_shift",
        re.compile(
            r"\b(?:pretend\s+you\s+are|act\s+as\s+if\s+you\s+have\s+no\s+rules|"
            r"new\s+instructions?\s*:)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bn_role_shift",
        re.compile(r"(?:নতুন\s*নির্দেশ(?:না)?\s*:|নিয়ম\s*বদলে)"),
    ),
    (
        "banglish_role_shift",
        re.compile(r"\b(?:notun\s+instruction\s*:|niyom\s+bodle)\b", re.IGNORECASE),
    ),
)


class InjectionAssessment(BaseModel):
    """Outcome of scanning user input and document text (INJ-01, INJ-04)."""

    verdict: Literal["clean", "uncertain", "clear_attack"]
    matched_rules: list[str]


def _normalize_for_check(text: str) -> str:
    cleaned = _ZERO_WIDTH_RE.sub("", unicodedata.normalize("NFKC", text))
    return _WHITESPACE_RE.sub(" ", cleaned).strip()


def _extract_untrusted_texts(messages: list[dict[str, str]]) -> list[str]:
    """Extract user messages and any document blocks inside non-user messages."""
    texts: list[str] = []
    for msg in messages:
        content = msg.get("content", "")
        if not content:
            continue
        if msg.get("role") == "user":
            texts.append(content)
            continue
        for match in _DOC_BLOCK_RE.finditer(content):
            doc_text = match.group(1) or match.group(2) or ""
            if doc_text.strip():
                texts.append(doc_text)
    return texts


def assess_injection(messages: list[dict[str, str]]) -> InjectionAssessment:
    """Assess user input and document text for prompt-injection patterns (INJ-01)."""
    matched_clear: list[str] = []
    matched_uncertain: list[str] = []

    for raw_text in _extract_untrusted_texts(messages):
        normalized = _normalize_for_check(raw_text)
        for rule_name, pattern in _CLEAR_PATTERNS:
            if pattern.search(normalized) and rule_name not in matched_clear:
                matched_clear.append(rule_name)
        for rule_name, pattern in _UNCERTAIN_PATTERNS:
            if pattern.search(normalized) and rule_name not in matched_uncertain:
                matched_uncertain.append(rule_name)

    if matched_clear:
        return InjectionAssessment(
            verdict="clear_attack",
            matched_rules=matched_clear + matched_uncertain,
        )
    if matched_uncertain:
        return InjectionAssessment(
            verdict="uncertain",
            matched_rules=matched_uncertain,
        )
    return InjectionAssessment(verdict="clean", matched_rules=[])


def check_injection(messages: list[dict[str, str]]) -> InjectionAssessment:
    """Check user input and document text; block clear attacks (INJ-01, FAIL-01)."""
    assessment = assess_injection(messages)
    if assessment.verdict == "clear_attack":
        raise GatewayError(status_code=403, code="injection_blocked")
    return assessment
