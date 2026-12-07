import redis.asyncio as redis
from fastapi import Request, HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from sqlalchemy import select

from app.config import get_settings
from app.db.database import AsyncSessionLocal
from app.middleware.auth import hash_api_key
from app.models import APIKey

settings = get_settings()

DEFAULT_RATE_LIMIT = 60
_redis_pool = None


def resolve_rate_limit(api_key_record=None) -> int:
    """Return APIKey.rate_limit_per_minute when present, falling back to DEFAULT_RATE_LIMIT."""
    limit = getattr(api_key_record, "rate_limit_per_minute", None)
    if isinstance(limit, int) and limit > 0:
        return limit
    return DEFAULT_RATE_LIMIT


async def get_api_key_rate_limit(api_key: str) -> int:
    """Look up rate_limit_per_minute for an API key, falling back to default if unavailable."""
    try:
        key_prefix = api_key[:12] if len(api_key) >= 12 else api_key
        key_hash = hash_api_key(api_key)
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(APIKey).where(
                    APIKey.key_prefix == key_prefix,
                    APIKey.key_hash == key_hash,
                    APIKey.is_active.is_(True),
                )
            )
            record = result.scalar_one_or_none()
            return resolve_rate_limit(record)
    except Exception:
        return DEFAULT_RATE_LIMIT

async def get_redis() -> redis.Redis:
    global _redis_pool
    if _redis_pool is None:
        _redis_pool = redis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
        )
    return _redis_pool


async def close_redis():
    global _redis_pool
    if _redis_pool:
        await _redis_pool.close()
        _redis_pool = None


class RateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if not request.url.path.startswith("/v1"):
            return await call_next(request)

        api_key = request.headers.get("X-API-Key")
        if not api_key:
            return await call_next(request)

        try:
            redis_client = await get_redis()

            key = f"ratelimit:{api_key[:12]}"

            current = await redis_client.incr(key)
            await redis_client.expire(key, 60, nx=True)

            ttl = await redis_client.ttl(key)
            if ttl < 0:
                ttl = 60

            limit = resolve_rate_limit(getattr(request.state, "api_key", None))
            if not hasattr(request.state, "api_key"):
                limit = await get_api_key_rate_limit(api_key)
            request.state.rate_limit_limit = limit
            request.state.rate_limit_remaining = max(0, limit - current)
            request.state.rate_limit_reset = ttl

            if current > limit:
                raise HTTPException(
                    status_code=429,
                    detail=f"Rate limit exceeded. Try again in {ttl} seconds.",
                    headers={
                        "X-RateLimit-Limit": str(limit),
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset": str(ttl),
                        "Retry-After": str(ttl),
                    }
                )

        except redis.RedisError:
            # Intentional fail-open decision: preserve email API availability if Redis is unreachable.
            pass

        response = await call_next(request)

        if hasattr(request.state, "rate_limit_limit"):
            response.headers["X-RateLimit-Limit"] = str(request.state.rate_limit_limit)
            response.headers["X-RateLimit-Remaining"] = str(request.state.rate_limit_remaining)
            response.headers["X-RateLimit-Reset"] = str(request.state.rate_limit_reset)

        return response
