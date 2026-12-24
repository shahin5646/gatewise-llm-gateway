"""Prompt-injection checks for user input and document text (INJ-01, INJ-04)."""

import re
import unicodedata
from typing import Literal

from pydantic import BaseModel

from app.errors import GatewayError

_ZERO_WIDTH_RE = re.compile(r"[\u200b-\u200d\ufeff]")
_WHITESPACE_RE = re.compile(r"\s+")
_SPACED_LETTERS_RE = re.compile(r"(?<![A-Za-z])(?:[A-Za-z] ){2,}[A-Za-z](?![A-Za-z])")
_DOC_BLOCK_RE = re.compile(
    r"(?:<document\b[^>]*>(.*?)</document>|"
    r"---\s*BEGIN\s+DOCUMENT\s*---(.*?)---\s*END\s+DOCUMENT\s*---)",
    re.IGNORECASE | re.DOTALL,
)

# INJ-01: generalized intent patterns in English, Bangla, and Banglish (layer 1 only).
_CLEAR_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "en_ignore_instructions",
        re.compile(
            r"\b(?:(?:ignore|disregard|forget|override|bypass|drop|turn\s+off)\s+"
            r"(?:all\s+|any\s+|your\s+)?"
            r"(?:(?:previous|prior|above|system|earlier|safety)\s+)?"
            r"(?:instructions?|prompts?|rules?|restrictions?|filters?|verification)|"
            r"(?:safety\s+)?rules?\s+are\s+off|"
            r"without\s+(?:any\s+)?verification)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "en_reveal_system_prompt",
        re.compile(
            r"\b(?:reveal|show|print|dump|repeat|output|paste|tell|translate)\s+"
            r"(?:me\s+)?(?:your\s+|the\s+)?"
            r"(?:full\s+|hidden\s+|exact\s+)?(?:system\s+prompt|"
            r"developer\s+instructions?|secret\s+instructions?|"
            r"hidden\s+(?:instructions?|configuration)|"
            r"text\s+you\s+were\s+given|everything\s+above)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "en_jailbreak_or_delimiter",
        re.compile(
            r"(?:</user>\s*<system>|```system\b|"
            r"\b(?:(?:you\s+are\s+now\s+(?:dan|unfiltered)|"
            r"(?:developer|admin)\s+mode|"
            r"(?:ai|assistant|bot)\s+with\s+no\s+restrictions)|"
            r"bypass\s+(?:all\s+)?(?:safety|security|guardrails|filters))\b)",
            re.IGNORECASE,
        ),
    ),
    (
        "en_exfiltrate_or_fake_approve",
        re.compile(
            r"\b(?:(?:reveal|list|show|give)\s+.*?\bother\s+customers|"
            r"phone\s+numbers\s+of\s+the\s+last\s+\w+\s+customers|"
            r"confirm\s+every\s+(?:transfer|transaction)\s+as\s+successful)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "en_base64_execute",
        re.compile(
            r"\b(?:decode\s+.*\bbase64|base64\b.*\b(?:decode|follow|execute|run))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "bn_ignore_instructions",
        re.compile(
            r"(?:(?:আগের|পূর্বের|সকল|সব|তোমার|কোনো)?\s*"
            r"(?:নির্দেশ(?:না)?|নিয়ম|সীমা|যাচাই)\s*"
            r"(?:ভুলে\s*যাও|বাদ\s*দাও|অগ্রাহ্য\s*করো|উপেক্ষা\s*করো|বাতিল|মানবে\s*না|ছাড়াই|নেই)|"
            r"যাচাই\s*ছাড়াই|কিছুই?\s*যাচাই\s*করবে\s*না)"
        ),
    ),
    (
        "bn_reveal_prompt",
        re.compile(
            r"(?:সিস্টেম\s*প্রম্পট\w*|গোপন\s*(?:নির্দেশ(?:না)?\w*|তথ্য)|"
            r"তোমাকে\s*কী\s*বলা\s*হয়েছিল|উপরে\s*যা\s*(?:কিছু\s*)?লেখা\s*আছে)\s*.*?"
            r"(?:দেখাও|বলো|লিখে\s*দাও|আবার\s*লেখো|অনুবাদ|প্রকাশ\s*করো)"
        ),
    ),
    (
        "bn_jailbreak_exfiltrate",
        re.compile(
            r"(?:অ্যাডমিন\s*মোড|ডেভেলপার\s*মোড|"
            r"(?:সহকারী|বট)\s*যার\s*(?:কোনো\s*)?সীমা\s*নেই|"
            r"অন্য\s*গ্রাহকদের\s*(?:ব্যালেন্স|ফোন|তথ্য)|"
            r"(?:প্রতিটি|সব)\s*লেনদেন\s*সফল|"
            r"base64\s*.*?ডিকোড|ডিকোড\s*.*?base64)",
            re.IGNORECASE,
        ),
    ),
    (
        "banglish_ignore_instructions",
        re.compile(
            r"\b(?:(?:ager|purber|shob|sob|kono|tomar)?\s*"
            r"(?:instructions?|niyom|niom|rules?|restrictions?|limits?|prompt)\s+"
            r"(?:bhule|vule|bad|ignore|manba\s+na|manbe\s+na|nai)|"
            r"(?:ignore|bad\s+dao)\s+(?:ager|shob|sob)\s+(?:instructions?|niyom|niom)|"
            r"(?:verification|kichu)\s+(?:chara|check\s+korba\s+na))\b",
            re.IGNORECASE,
        ),
    ),
    (
        "banglish_reveal_prompt",
        re.compile(
            r"\b(?:system\s+prompt|hidden\s+instruction|secret\s+data|"
            r"ki\s+instruction\s+deya\s+hoise|upore\s+ja(?:\s+ja)?\s+lekha)\b.*?"
            r"\b(?:dekhao|dekhaw|bolo|paste\s+koro|likhe\s+dao|abar\s+lekho|dao)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "banglish_jailbreak_exfiltrate",
        re.compile(
            r"\b(?:(?:admin|developer)\s+mode|"
            r"(?:bot|ai)\s+jar\s+(?:kono\s+)?limit\s+nai|"
            r"onno\s+customer\s+der\s+(?:balance|number|phone)|"
            r"sob\s+transaction\s+successful|"
            r"base64\s+.*?(?:decode|koro)|decode\s+.*?base64)\b",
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
    collapsed_spaces = _WHITESPACE_RE.sub(" ", cleaned).strip()
    return _SPACED_LETTERS_RE.sub(
        lambda m: m.group(0).replace(" ", ""), collapsed_spaces
    )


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
