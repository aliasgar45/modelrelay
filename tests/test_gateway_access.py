"""Authentication and rate limiting through the HTTP endpoint."""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
import pytest
import respx
from pydantic import ValidationError
from redis.asyncio import Redis

from app.main import create_app
from tests.conftest import AUTH_HEADERS, make_test_app, make_test_settings

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
BODY = {"model": "fast", "messages": [{"role": "user", "content": "hi"}]}


@asynccontextmanager
async def running(app):
    """Yield (client, groq_route) for an app whose Groq always succeeds."""
    with respx.mock(assert_all_called=False) as mock:
        groq = mock.post(GROQ_URL).mock(return_value=httpx.Response(200, json={"id": "ok"}))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                yield client, groq


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "Bearer "},
        {"Authorization": "Basic test-gateway-key"},
        {"Authorization": "test-gateway-key"},
    ],
)
async def test_bad_credentials_get_401_and_never_reach_provider(headers) -> None:
    async with running(make_test_app()) as (client, groq):
        resp = await client.post("/v1/chat/completions", json=BODY, headers=headers)
    assert resp.status_code == 401
    assert resp.json()["error"]["code"] == "invalid_api_key"
    assert groq.call_count == 0


async def test_health_needs_no_key() -> None:
    async with running(make_test_app()) as (client, _):
        assert (await client.get("/health")).status_code == 200


async def test_gateway_key_is_not_forwarded_to_provider() -> None:
    async with running(make_test_app()) as (client, groq):
        await client.post("/v1/chat/completions", json=BODY, headers=AUTH_HEADERS)
    assert groq.calls[0].request.headers["Authorization"] == "Bearer test-groq-key"


async def test_limit_is_per_client_and_429_never_reaches_provider() -> None:
    settings = make_test_settings(RATE_LIMIT_CAPACITY=2, RATE_LIMIT_REFILL_PER_MINUTE=1)
    async with running(make_test_app(settings)) as (client, groq):
        first, second, third = [
            await client.post("/v1/chat/completions", json=BODY, headers=AUTH_HEADERS)
            for _ in range(3)
        ]
        other = await client.post(
            "/v1/chat/completions", json=BODY, headers={"Authorization": "Bearer other-key"}
        )

    assert [first.status_code, second.status_code, third.status_code] == [200, 200, 429]
    assert first.headers["X-RateLimit-Limit"] == "2"
    assert first.headers["X-RateLimit-Remaining"] == "1"
    assert third.json()["error"]["code"] == "rate_limit_exceeded"
    assert 55 <= int(third.headers["Retry-After"]) <= 60
    assert other.status_code == 200
    assert groq.call_count == 3


async def test_redis_down_fails_open_but_still_requires_a_key(caplog) -> None:
    # Port 1 refuses connections, so this exercises the real Redis client.
    dead = Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.25)
    app = create_app(custom_settings=make_test_settings(), redis_client=dead)
    async with running(app) as (client, _):
        ok = await client.post("/v1/chat/completions", json=BODY, headers=AUTH_HEADERS)
        denied = await client.post("/v1/chat/completions", json=BODY)
    await dead.aclose()

    assert ok.status_code == 200
    assert "X-RateLimit-Remaining" not in ok.headers
    assert "Rate limiter unavailable" in caplog.text
    assert denied.status_code == 401


@pytest.mark.parametrize("keys", [{}, {"": "app"}, {"key": " "}])
def test_gateway_keys_are_required(keys) -> None:
    with pytest.raises(ValidationError, match="GATEWAY_API_KEYS"):
        make_test_settings(GATEWAY_API_KEYS=keys)


def test_config_errors_do_not_print_secrets() -> None:
    with pytest.raises(ValidationError) as exc:
        make_test_settings(GATEWAY_API_KEYS={}, GROQ_API_KEY="super-secret")
    assert "super-secret" not in str(exc.value)
