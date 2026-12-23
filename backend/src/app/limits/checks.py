"""Redis-backed rate limits, request ID deduplication, and size/output caps."""

import time
import uuid

from redis.asyncio import Redis, from_url
from redis.exceptions import RedisError

from app.config import Settings
from app.errors import GatewayError

RUNNING_TTL_SECONDS = 300
DONE_TTL_SECONDS = 86400


def get_redis_client(redis_url: str) -> Redis:
    """Create an async Redis client from configuration."""
    return from_url(redis_url, decode_responses=True)


async def acquire_request_id(
    redis_client: Redis,
    api_key_id: uuid.UUID,
    request_id: str,
) -> None:
    """Claim a request ID scoped to one app key; reject running/succeeded repeats."""
    key = f"req:{api_key_id}:{request_id}"
    try:
        acquired = await redis_client.set(
            key, "running", nx=True, ex=RUNNING_TTL_SECONDS
        )
    except RedisError:
        # FAIL-01: reject when Redis is unavailable for request-ID checks.
        raise GatewayError(status_code=503, code="check_unavailable") from None
    if not acquired:
        raise GatewayError(status_code=409, code="already_processed")


async def mark_request_succeeded(
    redis_client: Redis,
    api_key_id: uuid.UUID,
    request_id: str,
) -> None:
    """Mark a request ID as succeeded so future repeats return 409 (ACC-09)."""
    key = f"req:{api_key_id}:{request_id}"
    try:
        await redis_client.set(key, "done", ex=DONE_TTL_SECONDS)
    except RedisError:
        raise GatewayError(status_code=503, code="check_unavailable") from None


async def release_failed_request_id(
    redis_client: Redis,
    api_key_id: uuid.UUID,
    request_id: str,
) -> None:
    """Release a failed request ID so the caller may retry it (ACC-09)."""
    key = f"req:{api_key_id}:{request_id}"
    try:
        await redis_client.delete(key)
    except RedisError:
        # Best-effort cleanup when a request is already failing.
        pass


async def enforce_rate_limit(
    redis_client: Redis,
    app_id: uuid.UUID,
    limit_per_minute: int,
) -> None:
    """Enforce per-app requests-per-minute limit in Redis (ACC-06)."""
    now = time.time()
    bucket = int(now // 60)
    key = f"rl:{app_id}:{bucket}"
    try:
        count = int(await redis_client.incr(key))
        if count == 1:
            await redis_client.expire(key, 60)
    except RedisError:
        # FAIL-01: reject when Redis is unavailable for rate-limit checks.
        raise GatewayError(status_code=503, code="check_unavailable") from None

    if count > limit_per_minute:
        retry_after = max(1, 60 - int(now % 60))
        raise GatewayError(
            status_code=429,
            code="rate_limited",
            headers={"Retry-After": str(retry_after)},
        )


def enforce_size_and_output_limits(
    body_bytes: int,
    max_tokens: int | None,
    settings: Settings,
) -> int:
    """Enforce max request bytes and max output tokens (ACC-06, ACC-08)."""
    if body_bytes > settings.max_request_bytes:
        raise GatewayError(status_code=413, code="request_too_large")
    if max_tokens is None:
        return settings.max_output_tokens
    if max_tokens > settings.max_output_tokens:
        raise GatewayError(status_code=400, code="invalid_request")
    return max_tokens
