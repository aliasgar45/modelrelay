"""
Per-client token bucket stored in Redis.

Each client owns a bucket holding up to `capacity` tokens. A request costs one
token and tokens refill continuously. State lives in Redis so every gateway
process shares the same limit.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

# Redis runs a script atomically, so two requests can never both read the same
# last token. Redis's own clock is used because gateway servers' clocks differ.
TOKEN_BUCKET_LUA = """
local capacity = tonumber(ARGV[1])
local refill_per_second = tonumber(ARGV[2])

local time = redis.call('TIME')
local now = tonumber(time[1]) + tonumber(time[2]) / 1000000

local bucket = redis.call('HMGET', KEYS[1], 'tokens', 'updated_at')
local tokens = tonumber(bucket[1]) or capacity
local updated_at = tonumber(bucket[2]) or now

-- Refill lazily from elapsed time; no background job is needed.
local elapsed = math.max(0, now - updated_at)
tokens = math.min(capacity, tokens + elapsed * refill_per_second)

local allowed = 0
local retry_after = 0
if tokens >= 1 then
  allowed = 1
  tokens = tokens - 1
else
  retry_after = math.ceil((1 - tokens) / refill_per_second)
end

-- Explicit formatting: Lua's default number formatting would round the time.
redis.call('HSET', KEYS[1],
  'tokens', string.format('%.6f', tokens),
  'updated_at', string.format('%.6f', now))
-- By this time an idle bucket is full again, so forgetting it changes nothing.
redis.call('EXPIRE', KEYS[1], math.ceil(capacity / refill_per_second) + 1)

return {allowed, math.floor(tokens), retry_after}
"""


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    limit: int
    # None means Redis was unavailable and the request was let through.
    remaining: int | None
    retry_after: int = 0

    @property
    def headers(self) -> dict[str, str]:
        if self.remaining is None:
            return {}
        headers = {
            "X-RateLimit-Limit": str(self.limit),
            "X-RateLimit-Remaining": str(self.remaining),
        }
        if not self.allowed:
            headers["Retry-After"] = str(self.retry_after)
        return headers


class RateLimiter:
    def __init__(
        self, redis: Redis, capacity: int, refill_per_minute: float, prefix: str = "ratelimit"
    ) -> None:
        self._redis = redis
        self._prefix = prefix
        self.capacity = capacity
        self.refill_per_second = refill_per_minute / 60
        self._script = redis.register_script(TOKEN_BUCKET_LUA)

    async def is_available(self) -> bool:
        try:
            return bool(await self._redis.ping())
        except RedisError:
            return False

    async def check(self, client: str) -> RateLimitDecision:
        """Take one token from the client's bucket if one is available."""
        try:
            allowed, remaining, retry_after = await self._script(
                keys=[f"{self._prefix}:{client}"],
                args=[self.capacity, self.refill_per_second],
            )
        except RedisError as exc:
            # Fail open: a broken limiter must not take the whole gateway down.
            logger.warning("Rate limiter unavailable, allowing request: %s", type(exc).__name__)
            return RateLimitDecision(allowed=True, limit=self.capacity, remaining=None)

        return RateLimitDecision(
            allowed=bool(allowed),
            limit=self.capacity,
            remaining=int(remaining),
            retry_after=int(retry_after),
        )
