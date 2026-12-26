"""Hash-vector cache helpers (CAC-01..08)."""

from app.cache.store import (
    CACHE_COLLECTION,
    CachedReply,
    build_context_hash,
    build_guard_signature,
    clear_cache,
    embed_text_local,
    ensure_cache_collection,
    get_qdrant_client,
    is_cache_eligible,
    lookup_cache,
    save_cache,
)

__all__ = [
    "CACHE_COLLECTION",
    "CachedReply",
    "build_context_hash",
    "build_guard_signature",
    "clear_cache",
    "embed_text_local",
    "ensure_cache_collection",
    "get_qdrant_client",
    "is_cache_eligible",
    "lookup_cache",
    "save_cache",
]
