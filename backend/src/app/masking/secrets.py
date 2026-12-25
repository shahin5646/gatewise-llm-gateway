"""Reject card numbers and labelled PINs, OTPs, or passwords (PII-04)."""

import re

from app.errors import GatewayError
from app.masking.masker import BANGLA_TO_LATIN

_SECRET_NORMALIZE: dict[int, int | str] = {
    **BANGLA_TO_LATIN,
    **str.maketrans("\u2010\u2011\u2012\u2013\u2014\u2212", "------"),
}

CARD_CANDIDATE_RE = re.compile(r"(?<!\d)\d(?:[\s-]?\d){12,18}(?!\d)")

# PII-04: match labelled PIN/OTP/password/CVV in English, Bangla, and Banglish.
LABELLED_SECRET_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])(?:pin|otp|password|passcode|cvv)(?![A-Za-z0-9_])"
    r"|পিন|ওটিপি|পাসওয়ার্ড)"
    r"(?:\s+(?:is|number|code|হলো|হল|holo|hocche)\s*[:=#-]?|\s*[:=#-])"
    r"\s*[A-Za-z0-9!@#$%^&*_-]{3,}"
    r"|"
    r"(?:(?<![A-Za-z0-9_])(?:pin|otp|cvv)(?![A-Za-z0-9_])|পিন|ওটিপি)\s+\d{3,}",
    re.IGNORECASE,
)


def luhn_valid(digits: str) -> bool:
    """Return True if a 13-19 digit string passes the Luhn checksum."""
    if not (13 <= len(digits) <= 19) or not digits.isdigit():
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        val = int(ch)
        if idx % 2 == 1:
            val *= 2
            if val > 9:
                val -= 9
        total += val
    return total % 10 == 0


def contains_secret(text: str) -> bool:
    """Return True if text contains a Luhn-valid card or labelled PIN/OTP/password."""
    normalised = text.translate(_SECRET_NORMALIZE)
    for match in CARD_CANDIDATE_RE.finditer(normalised):
        digits = re.sub(r"[\s-]", "", match.group(0))
        if luhn_valid(digits):
            return True
    return LABELLED_SECRET_RE.search(normalised) is not None


def reject_secrets(messages: list[dict[str, str]]) -> None:
    """Reject the request if any message contains a card, PIN, OTP, or password."""
    for msg in messages:
        if contains_secret(msg["content"]):
            # PII-04, FAIL-01: reject immediately without echoing or logging content.
            raise GatewayError(status_code=400, code="secret_detected")
