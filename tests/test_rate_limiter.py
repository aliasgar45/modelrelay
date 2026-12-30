"""
Token bucket tests, run against an in-memory fake and a real Redis.

The real run is skipped if Redis is not reachable. Elapsed time is simulated by
backdating the bucket's timestamp, so no test needs to sleep.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import fakeredis
import pytest
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.rate_limiter import RateLimiter

TEST_REDIS_URL = os.environ.get("TEST_REDIS_URL", "redis://localhost:6379/15")


@pytest.fixture(params=["fake", "real"])
async def redis(request):
    if request.param == "fake":
        client = fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer())
    else:
        client = Redis.from_url(TEST_REDIS_URL, socket_connect_timeout=0.5)
        try:
            await client.ping()
        except RedisError:
            await client.aclose()
            if os.environ.get("REQUIRE_REDIS"):  # set in CI, so a skip can't hide there
                raise
            pytest.skip("Redis is not running")
    yield client
    await client.aclose()


@pytest.fixture
async def name(redis):
    """A unique client name whose bucket is removed afterwards."""
    value = f"test-{uuid.uuid4()}"
    yield value
    await redis.delete(f"ratelimit:{value}")


async def pass_time(redis, name: str, seconds: float) -> None:
    await redis.hincrbyfloat(f"ratelimit:{name}", "updated_at", -seconds)


async def test_burst_then_reject_with_retry_after(redis, name) -> None:
    limiter = RateLimiter(redis, capacity=3, refill_per_minute=6)  # one per 10s

    results = [await limiter.check(name) for _ in range(4)]

    assert [r.allowed for r in results] == [True, True, True, False]
    assert [r.remaining for r in results] == [2, 1, 0, 0]
    assert results[3].retry_after == 10


async def test_refills_over_time_but_never_above_capacity(redis, name) -> None:
    limiter = RateLimiter(redis, capacity=2, refill_per_minute=6)
    for _ in range(2):
        await limiter.check(name)
    assert (await limiter.check(name)).allowed is False

    await pass_time(redis, name, 10)
    assert (await limiter.check(name)).allowed is True
    assert (await limiter.check(name)).allowed is False

    await pass_time(redis, name, 3600)
    assert [(await limiter.check(name)).allowed for _ in range(3)] == [True, True, False]


async def test_rejected_requests_do_not_delay_recovery(redis, name) -> None:
    limiter = RateLimiter(redis, capacity=1, refill_per_minute=6)
    await limiter.check(name)

    await pass_time(redis, name, 5)
    assert (await limiter.check(name)).allowed is False  # half a token
    await pass_time(redis, name, 5)
    assert (await limiter.check(name)).allowed is True


async def test_concurrent_requests_cannot_overspend(redis, name) -> None:
    limiter = RateLimiter(redis, capacity=5, refill_per_minute=1)

    results = await asyncio.gather(*(limiter.check(name) for _ in range(50)))

    assert sum(r.allowed for r in results) == 5


async def test_idle_buckets_expire(redis, name) -> None:
    limiter = RateLimiter(redis, capacity=10, refill_per_minute=30)
    await limiter.check(name)
    assert 0 < await redis.ttl(f"ratelimit:{name}") <= 21
