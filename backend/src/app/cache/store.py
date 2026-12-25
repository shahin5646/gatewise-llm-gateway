"""Qdrant-backed semantic cache with opt-in, isolation, and exact guards."""

import hashlib
import json
import math
import re
import time
import unicodedata
import uuid
from typing import Any

from pydantic import BaseModel
from qdrant_client import AsyncQdrantClient
from qdrant_client.models import (
    Condition,
    Distance,
    FieldCondition,
    Filter,
    FilterSelector,
    KeywordIndexParams,
    KeywordIndexType,
    MatchValue,
    PayloadSchemaType,
    PointStruct,
    Range,
    VectorParams,
)

from app.config import Settings

CACHE_COLLECTION = "gatewise_semantic_cache_v5"
VECTOR_SIZE = 64

_BANGLA_TO_ASCII = str.maketrans("০১২৩৪৫৬৭৮৯", "0123456789")
_UNICODE_MINUS_RE = re.compile(r"[\u2212\u2010-\u2014]")
_NUMBER_RE = re.compile(
    r"(?:[+-]\s*)?(?:[$₹৳]\s*)?(?:[+-]\s*)?\d+(?:,\d{2,3})*(?:\.\d+)?%?"
)
_DATE_RE = re.compile(
    r"\b(?:\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{2,4})\b|"
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|"
    r"january|february|march|april|june|july|august|september|october|"
    r"november|december)\b",
    re.IGNORECASE,
)
_EN_NEG_RE = re.compile(
    r"\b(?:not|no|never|none|neither|nor|without|cannot|can't|won't|don't|"
    r"doesn't|didn't|isn't|aren't|wasn't|weren't|shouldn't|wouldn't|couldn't)\b",
    re.IGNORECASE,
)
_BN_NEG_RE = re.compile(r"(?:^|\s)(না|নয়|নাই|নেই|ছাড়া|ব্যতীত)(?=$|\s|[।,.!?])")
_BANGLISH_NEG_RE = re.compile(
    r"\b(?:na|nai|nei|noy|chara|kokhono)\b",
    re.IGNORECASE,
)


class CachedReply(BaseModel):
    """Cached completion payload stored in Qdrant (CAC-01..05)."""

    model: str
    content: str
    prompt_tokens: int
    completion_tokens: int


def is_cache_eligible(cache_safe: bool, mapping: dict[str, str]) -> bool:
    """Allow caching only when opted in and nothing was masked (CAC-01, CAC-03)."""
    return cache_safe and len(mapping) == 0


def build_context_hash(
    *,
    requested_model: str,
    max_tokens: int,
    response_format: dict[str, Any] | None,
    messages: list[dict[str, str]],
) -> str:
    """Hash system prompt, history, requested model, and settings (CAC-04)."""
    # Exclude the last user message (matched by vector + guard_signature).
    history = list(messages)
    for idx in range(len(history) - 1, -1, -1):
        if history[idx].get("role") == "user":
            history.pop(idx)
            break

    payload = {
        "requested_model": requested_model,
        "max_tokens": max_tokens,
        "response_format": response_format,
        "history": history,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def build_guard_signature(text: str) -> str:
    """Extract normalized numbers, dates, and EN/BN/Banglish negations (CAC-05)."""
    normalized = unicodedata.normalize("NFKC", text).translate(_BANGLA_TO_ASCII)
    normalized = _UNICODE_MINUS_RE.sub("-", normalized)
    numbers = [
        re.sub(r"\s+", "", m.replace(",", "")) for m in _NUMBER_RE.findall(normalized)
    ]
    dates = [m.lower() for m in _DATE_RE.findall(normalized)]
    negations = (
        [m.lower() for m in _EN_NEG_RE.findall(normalized)]
        + list(_BN_NEG_RE.findall(normalized))
        + [m.lower() for m in _BANGLISH_NEG_RE.findall(normalized)]
    )
    payload = {"numbers": numbers, "dates": dates, "negations": negations}
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


_ZERO_WIDTH_CACHE_RE = re.compile(r"[\u200b-\u200d\ufeff\u2060]")
_NUMERIC_COMMA_RE = re.compile(r"(?<=\d),(?=\d)")
_CACHE_PUNCT_RE = re.compile(
    r"\.(?!\d)|(?<!\d)\.|"
    r"(?<![\w\u0980-\u09FF\d])[+-](?!\s*[$₹৳]?\s*\d)|"
    r"(?<=[\w\u0980-\u09FF])[+-](?=[\w\u0980-\u09FF])|"
    r"(?<!\d)/|/(?!\d)|"
    r"[^\w\u0980-\u09FF.%$₹৳+/-]+"
)


def _normalize_cache_text(text: str) -> str:
    """Normalize Unicode, Bangla digits, numeric commas, punctuation, and spacing."""
    cleaned = unicodedata.normalize("NFKC", text).translate(_BANGLA_TO_ASCII)
    cleaned = _UNICODE_MINUS_RE.sub("-", cleaned)
    cleaned = _ZERO_WIDTH_CACHE_RE.sub("", cleaned).lower()
    cleaned = _NUMERIC_COMMA_RE.sub("", cleaned)
    cleaned = _CACHE_PUNCT_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())


def embed_text_local(text: str) -> list[float]:
    """Deterministic unit vector for offline/mock semantic cache checks."""
    buckets = [0.0] * VECTOR_SIZE
    normalized = _normalize_cache_text(text)
    tokens = normalized.split()
    features = list(tokens)
    for i in range(max(0, len(normalized) - 2)):
        features.append(normalized[i : i + 3])

    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "big") % VECTOR_SIZE
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        buckets[idx] += sign

    norm = math.sqrt(sum(v * v for v in buckets))
    if norm == 0.0:
        buckets[0] = 1.0
        return buckets
    return [v / norm for v in buckets]


def get_qdrant_client(settings: Settings) -> AsyncQdrantClient:
    """Create an async Qdrant client from configuration (PII-08)."""
    return AsyncQdrantClient(
        url=settings.qdrant_url,
        api_key=settings.qdrant_api_key or None,
    )


async def ensure_cache_collection(client: AsyncQdrantClient) -> None:
    """Ensure semantic cache collection and tenant/guard payload indexes exist."""
    if await client.collection_exists(CACHE_COLLECTION):
        return
    await client.create_collection(
        collection_name=CACHE_COLLECTION,
        vectors_config=VectorParams(size=VECTOR_SIZE, distance=Distance.COSINE),
    )
    await client.create_payload_index(
        collection_name=CACHE_COLLECTION,
        field_name="team_id",
        field_schema=KeywordIndexParams(
            type=KeywordIndexType.KEYWORD,
            is_tenant=True,
        ),
    )
    for field_name in ("app_id", "context_hash", "guard_signature"):
        await client.create_payload_index(
            collection_name=CACHE_COLLECTION,
            field_name=field_name,
            field_schema=PayloadSchemaType.KEYWORD,
        )
    await client.create_payload_index(
        collection_name=CACHE_COLLECTION,
        field_name="expires_at",
        field_schema=PayloadSchemaType.INTEGER,
    )


async def lookup_cache(
    client: AsyncQdrantClient,
    *,
    team_id: uuid.UUID,
    app_id: uuid.UUID,
    query_text: str,
    context_hash: str,
    guard_signature: str,
    score_threshold: float = 0.95,
    now_ts: int | None = None,
) -> CachedReply | None:
    """Look up a non-expired cached reply matching tenant, context, and guards."""
    await ensure_cache_collection(client)
    current_ts = int(time.time()) if now_ts is None else now_ts
    response = await client.query_points(
        collection_name=CACHE_COLLECTION,
        query=embed_text_local(query_text),
        query_filter=Filter(
            must=[
                FieldCondition(key="team_id", match=MatchValue(value=str(team_id))),
                FieldCondition(key="app_id", match=MatchValue(value=str(app_id))),
                FieldCondition(
                    key="context_hash", match=MatchValue(value=context_hash)
                ),
                FieldCondition(
                    key="guard_signature", match=MatchValue(value=guard_signature)
                ),
                FieldCondition(key="expires_at", range=Range(gt=current_ts)),
            ]
        ),
        limit=1,
        score_threshold=score_threshold,
        with_payload=True,
    )
    if not response.points:
        return None
    payload = response.points[0].payload or {}
    return CachedReply(
        model=str(payload["model"]),
        content=str(payload["content"]),
        prompt_tokens=int(payload["prompt_tokens"]),
        completion_tokens=int(payload["completion_tokens"]),
    )


async def save_cache(
    client: AsyncQdrantClient,
    *,
    team_id: uuid.UUID,
    app_id: uuid.UUID,
    query_text: str,
    context_hash: str,
    guard_signature: str,
    reply: CachedReply,
    ttl_seconds: int = 86400,
    now_ts: int | None = None,
) -> None:
    """Store a safe, unmasked reply with expiry, context, and guard signatures."""
    await ensure_cache_collection(client)
    current_ts = int(time.time()) if now_ts is None else now_ts
    expires_at = current_ts + ttl_seconds
    await client.upsert(
        collection_name=CACHE_COLLECTION,
        points=[
            PointStruct(
                id=str(uuid.uuid4()),
                vector=embed_text_local(query_text),
                payload={
                    "team_id": str(team_id),
                    "app_id": str(app_id),
                    "context_hash": context_hash,
                    "guard_signature": guard_signature,
                    "expires_at": expires_at,
                    "model": reply.model,
                    "content": reply.content,
                    "prompt_tokens": reply.prompt_tokens,
                    "completion_tokens": reply.completion_tokens,
                },
            )
        ],
    )


async def clear_cache(
    client: AsyncQdrantClient,
    *,
    team_id: uuid.UUID | None = None,
    app_id: uuid.UUID | None = None,
) -> None:
    """Manually clear cached entries globally or per team/app (CAC-08)."""
    await ensure_cache_collection(client)
    conditions: list[Condition] = []
    if team_id is not None:
        conditions.append(
            FieldCondition(key="team_id", match=MatchValue(value=str(team_id)))
        )
    if app_id is not None:
        conditions.append(
            FieldCondition(key="app_id", match=MatchValue(value=str(app_id)))
        )
    await client.delete(
        collection_name=CACHE_COLLECTION,
        points_selector=FilterSelector(filter=Filter(must=conditions)),
        wait=True,
    )
