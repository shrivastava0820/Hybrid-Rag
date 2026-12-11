"""Per-key rate limiting (in-memory sliding window with optional Redis backend)."""

from collections import defaultdict, deque
from collections.abc import Callable
import math
import secrets
import threading
import time

from fastapi import HTTPException, Response, status

import config
from db import ApiKey


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by API key."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int, int]:
        """Record a request if under limit; returns (allowed, remaining, retry_after_s)."""
        now = self._clock()
        cutoff = now - window_seconds

        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= limit:
                retry_after = max(1, math.ceil(bucket[0] + window_seconds - now))
                return False, 0, retry_after

            bucket.append(now)
            remaining = max(0, limit - len(bucket))
            return True, remaining, 0

    def reset(self) -> None:
        """Clear all recorded rate-limit counters."""
        with self._lock:
            self._hits.clear()


class RedisRateLimiter:
    """Sliding-window rate limiter backed by Redis sorted sets."""

    def __init__(self, redis_url: str) -> None:
        import redis  # optional dependency when REDIS_URL is configured

        self._client = redis.Redis.from_url(redis_url, decode_responses=True)

    def allow(self, key: str, limit: int, window_seconds: int) -> tuple[bool, int, int]:
        now = time.time()
        cutoff = now - window_seconds
        redis_key = f"ratelimit:{key}"

        pipe = self._client.pipeline()
        pipe.zremrangebyscore(redis_key, 0, cutoff)
        pipe.zcard(redis_key)
        _, current_count = pipe.execute()

        if current_count >= limit:
            oldest = self._client.zrange(redis_key, 0, 0, withscores=True)
            oldest_ts = oldest[0][1] if oldest else now
            retry_after = max(1, math.ceil(oldest_ts + window_seconds - now))
            return False, 0, retry_after

        member = f"{now:.6f}:{secrets.token_hex(4)}"
        pipe = self._client.pipeline()
        pipe.zadd(redis_key, {member: now})
        pipe.expire(redis_key, window_seconds)
        pipe.execute()
        return True, max(0, limit - (current_count + 1)), 0

    def reset(self) -> None:
        pass


_limiter: SlidingWindowRateLimiter | RedisRateLimiter | None = None
_limiter_redis_url: str | None = None


def get_rate_limiter() -> SlidingWindowRateLimiter | RedisRateLimiter:
    """Return the configured rate limiter instance."""
    global _limiter, _limiter_redis_url
    redis_url = config.REDIS_URL.strip()
    if _limiter is None or _limiter_redis_url != redis_url:
        if redis_url:
            _limiter = RedisRateLimiter(redis_url)
        else:
            _limiter = SlidingWindowRateLimiter()
        _limiter_redis_url = redis_url
    return _limiter


def reset_rate_limiter() -> None:
    """Reset the active rate limiter state (intended for tests)."""
    if _limiter is not None:
        _limiter.reset()


def enforce_rate_limit(api_key: ApiKey, response: Response) -> None:
    """Enforce per-key request rate limit or raise HTTP 429."""
    limit = (
        api_key.rate_limit_per_minute
        if api_key.rate_limit_per_minute is not None
        else config.RATE_LIMIT_REQUESTS
    )
    window = config.RATE_LIMIT_WINDOW_SECONDS

    allowed, remaining, retry_after = get_rate_limiter().allow(
        key=f"api_key:{api_key.id}",
        limit=limit,
        window_seconds=window,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded",
            headers={
                "Retry-After": str(retry_after),
                "X-RateLimit-Limit": str(limit),
                "X-RateLimit-Remaining": "0",
            },
        )

    response.headers["X-RateLimit-Limit"] = str(limit)
    response.headers["X-RateLimit-Remaining"] = str(remaining)



# --- LLM call budget ----------------------------------------------------------
#
# Separate from the per-key *request* limit above: these caps count outbound
# LLM calls (every HTTP attempt to Gemini, including retries and fallback),
# so the shared free-tier quota cannot be exhausted by one user, nor by all
# users together.

LLM_WINDOW_SECONDS = 60
LLM_DAY_SECONDS = 24 * 60 * 60
GLOBAL_LLM_BUCKET = "llm:global"
GLOBAL_LLM_DAY_BUCKET = "llm:global:day"


def llm_call_budget(api_key_id: int | None) -> Callable[[], None]:
    """Return a hook that reserves one LLM call or raises LLMRateLimitedError.

    The per-key LLM cap is checked first so one key hitting its own cap does
    not consume global capacity.
    """
    import llm  # local import: llm must not depend on the auth/db layer

    def _reserve() -> None:
        limiter = get_rate_limiter()
        per_key = config.LLM_PER_KEY_MAX_CALLS_PER_MINUTE
        if per_key > 0 and api_key_id is not None:
            allowed, _, retry_after = limiter.allow(f"llm:key:{api_key_id}", per_key, LLM_WINDOW_SECONDS)
            if not allowed:
                raise llm.LLMRateLimitedError("per-key LLM call limit reached", retry_after, scope="key")
        global_cap = config.LLM_GLOBAL_MAX_CALLS_PER_MINUTE
        if global_cap > 0:
            allowed, _, retry_after = limiter.allow(GLOBAL_LLM_BUCKET, global_cap, LLM_WINDOW_SECONDS)
            if not allowed:
                raise llm.LLMRateLimitedError("global LLM call limit reached", retry_after, scope="global")
        # Checked last: once the day is used up nothing gets through anyway, so a
        # minute slot spent on a refused call costs nothing.
        daily_cap = config.LLM_GLOBAL_MAX_CALLS_PER_DAY
        if daily_cap > 0:
            allowed, _, retry_after = limiter.allow(GLOBAL_LLM_DAY_BUCKET, daily_cap, LLM_DAY_SECONDS)
            if not allowed:
                raise llm.LLMRateLimitedError("daily LLM call limit reached", retry_after, scope="daily")

    return _reserve
