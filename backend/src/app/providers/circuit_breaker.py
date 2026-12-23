"""Redis-backed per-provider circuit breaker (RTE-07)."""

from redis.asyncio import Redis
from redis.exceptions import RedisError


async def is_circuit_open(redis_client: Redis | None, provider: str) -> bool:
    """Return True if the provider's circuit breaker is currently open."""
    if redis_client is None:
        return False
    try:
        return bool(await redis_client.exists(f"cb:open:{provider}"))
    except RedisError:
        return False


async def record_provider_failure(
    redis_client: Redis | None,
    provider: str,
    *,
    failure_threshold: int,
    cooldown_seconds: int,
) -> None:
    """Increment failure count and open the circuit when threshold is reached."""
    if redis_client is None or failure_threshold < 1 or cooldown_seconds < 1:
        return
    fail_key = f"cb:failures:{provider}"
    open_key = f"cb:open:{provider}"
    try:
        count = int(await redis_client.incr(fail_key))
        await redis_client.expire(fail_key, cooldown_seconds * 2)
        if count >= failure_threshold:
            await redis_client.set(open_key, "1", ex=cooldown_seconds)
    except RedisError:
        return


async def record_provider_success(
    redis_client: Redis | None,
    provider: str,
) -> None:
    """Reset failure counter and close the circuit after a successful call."""
    if redis_client is None:
        return
    try:
        await redis_client.delete(f"cb:failures:{provider}", f"cb:open:{provider}")
    except RedisError:
        return
