"""Rolling safety buffer for SSE reply streaming (REP-01..REP-03, FAIL-05)."""

from __future__ import annotations

from collections.abc import Sequence

from app.errors import GatewayError
from app.masking.masker import pii_stream_hold_index, restore_placeholders
from app.providers.mock import MockProviderResult
from app.replies.checks import (
    CANARY_HEX_BYTES,
    UNSAFE_REPLY_PATTERNS,
    check_and_mask_reply,
    contains_canary,
    validate_allowed_links,
    validate_reply,
)

# Longest PII/URL/unsafe patterns without relying on a fixed 64-char guess:
# - Canary with spaces/dashes between every hex char: (2 * CANARY_HEX_BYTES) * 2 - 1
# - Phone with separators (+880 17-00-00-00-00): 22 chars; 17-digit NID: 17 chars
# - Unsafe tags/schemes (javascript:, data:text/html): 15 chars
_MIN_PII_OR_UNSAFE_LOOKBACK = 32
_MAX_UNBROKEN_TOKEN_CHARS = 2048
_CANARY_PREFIX_MIN_HEX = 4


class StreamGuardBuffer:
    """Buffer streamed deltas to catch split placeholders, PII, canary, and links."""

    def __init__(
        self,
        *,
        mapping: dict[str, str],
        canary_hex: str | None = None,
        allowed_domains: Sequence[str] = (),
        require_json: bool = False,
        enforce_approved_numbers: bool = False,
        approved_numbers: Sequence[str] = (),
    ) -> None:
        self.mapping = mapping
        self.canary_hex = canary_hex
        self.allowed_domains = tuple(allowed_domains)
        self.require_json = require_json
        self.enforce_approved_numbers = enforce_approved_numbers
        self.approved_numbers = tuple(approved_numbers)
        self.full_buffer_mode = require_json or enforce_approved_numbers
        self.accumulated = ""
        self.pending = ""

        canary_len = (CANARY_HEX_BYTES * 4 - 1) if canary_hex else 0
        if canary_hex:
            canary_len = max(canary_len, len(canary_hex) * 2 - 1)
        max_placeholder_len = max((len(k) for k in mapping), default=24)
        self.lookback = max(
            _MIN_PII_OR_UNSAFE_LOOKBACK,
            canary_len,
            max_placeholder_len,
        )

    def _check_accumulated_safety(self) -> None:
        for pattern in UNSAFE_REPLY_PATTERNS:
            if pattern.search(self.accumulated):
                raise GatewayError(status_code=502, code="bad_reply")
        if self.canary_hex and contains_canary(self.accumulated, self.canary_hex):
            raise GatewayError(status_code=502, code="bad_reply")

    def _release_prefix(self, candidate: str) -> str:
        validate_allowed_links(candidate, self.allowed_domains)
        masked = check_and_mask_reply(candidate, self.mapping)
        return restore_placeholders(masked, self.mapping)

    def _canary_prefix_hold_index(self, limit: int) -> int:
        if not self.canary_hex:
            return limit
        stripped_chars: list[str] = []
        orig_indices: list[int] = []
        for idx, ch in enumerate(self.pending):
            if not ch.isspace() and ch != "-":
                stripped_chars.append(ch.lower())
                orig_indices.append(idx)
        stripped = "".join(stripped_chars)
        target = self.canary_hex.lower()
        for k in range(min(len(target), len(stripped)), _CANARY_PREFIX_MIN_HEX - 1, -1):
            pos = stripped.find(target[:k])
            if pos != -1:
                return min(limit, orig_indices[pos])
        return limit

    def _last_ws_end(self, limit: int) -> int:
        for idx in range(limit - 1, -1, -1):
            if self.pending[idx].isspace():
                return idx + 1
        return 0

    def _safe_split_index(self) -> int:
        if len(self.pending) <= self.lookback:
            return 0
        limit = len(self.pending) - self.lookback
        prefix = self.pending[:limit]

        # Hold back from an unclosed '<<' placeholder start.
        open_idx = prefix.rfind("<<")
        if open_idx != -1 and ">>" not in prefix[open_idx:]:
            limit = open_idx

        limit = self._canary_prefix_hold_index(limit)
        limit = pii_stream_hold_index(self.pending, limit)
        if limit <= 0:
            if len(self.pending) >= _MAX_UNBROKEN_TOKEN_CHARS:
                raise GatewayError(status_code=502, code="bad_reply")
            return 0

        # Hold back the trailing non-whitespace token and ensure backing up to
        # whitespace never splits a multi-word PII context span; fail closed past limit.
        ws_idx = self._last_ws_end(limit)
        while ws_idx > 0:
            adjusted = pii_stream_hold_index(self.pending, ws_idx)
            if adjusted >= ws_idx:
                return ws_idx
            ws_idx = self._last_ws_end(adjusted) if adjusted > 0 else 0
        if len(self.pending) >= _MAX_UNBROKEN_TOKEN_CHARS:
            raise GatewayError(status_code=502, code="bad_reply")
        return 0

    def feed(self, delta: str) -> str:
        """Consume a provider text delta and return only vetted, safe text."""
        if not delta:
            return ""
        self.accumulated += delta
        self.pending += delta
        self._check_accumulated_safety()
        if self.full_buffer_mode:
            return ""

        split_idx = self._safe_split_index()
        if split_idx <= 0:
            return ""
        candidate = self.pending[:split_idx]
        released = self._release_prefix(candidate)
        self.pending = self.pending[split_idx:]
        return released

    def finalize(self, model: str, finish_reason: str | None) -> str:
        """Run end-of-stream checks and return the remaining vetted text."""
        full_result = MockProviderResult(
            model=model,
            content=self.accumulated,
            prompt_tokens=1,
            completion_tokens=1,
            finish_reason=finish_reason or "stop",
        )
        full_restored = validate_reply(
            full_result,
            self.mapping,
            require_json=self.require_json,
            canary_hex=self.canary_hex,
            allowed_domains=self.allowed_domains,
            enforce_approved_numbers=self.enforce_approved_numbers,
            approved_numbers=self.approved_numbers,
        )
        if self.full_buffer_mode:
            self.pending = ""
            return full_restored
        if not self.pending:
            return ""
        tail = self._release_prefix(self.pending)
        self.pending = ""
        return tail
