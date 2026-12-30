"""Integration tests for provider fallback, URL joining, model mapping, and circuit breakers."""

from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest
import respx
from pydantic import ValidationError

from app.circuit_breaker import BreakerState
from app.providers import build_providers, join_url
from tests.conftest import AUTH_HEADERS, FakeClock, make_test_app, make_test_settings

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

SAMPLE_REQUEST = {
    "model": "fast",
    "messages": [{"role": "user", "content": "Say hi"}],
}


def _ok_body(provider_tag: str) -> dict:
    return {
        "id": f"chatcmpl-{provider_tag}",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": f"hello from {provider_tag}"},
                "finish_reason": "stop",
            }
        ],
    }


def test_join_url_handles_trailing_and_leading_slashes() -> None:
    assert (
        join_url("https://generativelanguage.googleapis.com/v1beta/openai/", "chat/completions")
        == GEMINI_URL
    )
    assert (
        join_url("https://generativelanguage.googleapis.com/v1beta/openai/", "/chat/completions")
        == GEMINI_URL
    )
    assert join_url("https://api.groq.com/openai/v1", "chat/completions") == GROQ_URL
    assert join_url("https://api.groq.com/openai/v1/", "/chat/completions") == GROQ_URL


def test_settings_fails_when_no_provider_key_configured() -> None:
    with pytest.raises(ValidationError, match="At least one configured provider"):
        make_test_settings(GROQ_API_KEY="", GEMINI_API_KEY="")


def test_settings_warns_when_only_one_provider_key_configured(caplog) -> None:
    with caplog.at_level(logging.WARNING):
        settings = make_test_settings(GEMINI_API_KEY="")

    assert any("Only one provider has an API key" in r.message for r in caplog.records)
    providers = build_providers(settings)
    assert [p.name for p in providers] == ["groq"]


async def test_primary_success_maps_model_and_sets_header() -> None:
    settings = make_test_settings()
    app = make_test_app(custom_settings=settings)

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="testserver").pass_through()
        groq_route = mock.post(GROQ_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("groq"))
        )
        gemini_route = mock.post(GEMINI_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("gemini"))
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                resp = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)

    assert resp.status_code == 200
    assert resp.headers["X-ModelRelay-Provider"] == "groq"
    assert resp.json()["id"] == "chatcmpl-groq"
    assert groq_route.call_count == 1
    assert gemini_route.call_count == 0
    sent_payload = json.loads(groq_route.calls[0].request.content)
    assert sent_payload["model"] == "openai/gpt-oss-20b"


async def test_provider_order_is_configurable() -> None:
    settings = make_test_settings(PROVIDERS="gemini,groq")
    app = make_test_app(custom_settings=settings)

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="testserver").pass_through()
        groq_route = mock.post(GROQ_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("groq"))
        )
        gemini_route = mock.post(GEMINI_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("gemini"))
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                resp = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)

    assert resp.status_code == 200
    assert resp.headers["X-ModelRelay-Provider"] == "gemini"
    assert gemini_route.call_count == 1
    assert groq_route.call_count == 0
    sent_payload = json.loads(gemini_route.calls[0].request.content)
    assert sent_payload["model"] == "gemini-3.8-flash"


@pytest.mark.parametrize(
    "groq_effect",
    [
        httpx.ReadTimeout("timed out"),
        httpx.ConnectError("connection refused"),
        httpx.Response(500, json={"error": {"message": "server error"}}),
        httpx.Response(503, json={"error": {"message": "unavailable"}}),
        httpx.Response(429, json={"error": {"message": "rate limited"}}),
        httpx.Response(401, json={"error": {"message": "invalid api key"}}),
        httpx.Response(403, json={"error": {"message": "forbidden"}}),
    ],
)
async def test_failover_triggers_on_expected_errors(groq_effect) -> None:
    settings = make_test_settings()
    app = make_test_app(custom_settings=settings)

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="testserver").pass_through()
        if isinstance(groq_effect, Exception):
            mock.post(GROQ_URL).mock(side_effect=groq_effect)
        else:
            mock.post(GROQ_URL).mock(return_value=groq_effect)

        gemini_route = mock.post(GEMINI_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("gemini"))
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                resp = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)

            assert app.state.breakers["groq"].failure_count == 1

    assert resp.status_code == 200
    assert resp.headers["X-ModelRelay-Provider"] == "gemini"
    assert gemini_route.call_count == 1
    sent_payload = json.loads(gemini_route.calls[0].request.content)
    assert sent_payload["model"] == "gemini-3.8-flash"


@pytest.mark.parametrize("status_code", [400, 404, 422])
async def test_no_failover_on_caller_4xx(status_code: int) -> None:
    settings = make_test_settings()
    app = make_test_app(custom_settings=settings)
    error_body = {"error": {"message": "bad request from caller"}}

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="testserver").pass_through()
        mock.post(GROQ_URL).mock(return_value=httpx.Response(status_code, json=error_body))
        gemini_route = mock.post(GEMINI_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("gemini"))
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                resp = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)

            assert app.state.breakers["groq"].state == BreakerState.CLOSED
            assert app.state.breakers["groq"].failure_count == 0

    assert resp.status_code == status_code
    assert resp.headers["X-ModelRelay-Provider"] == "groq"
    assert resp.json() == error_body
    assert gemini_route.call_count == 0


async def test_unmapped_model_skips_provider_without_calling_it() -> None:
    settings = make_test_settings(
        GROQ_MODEL_MAP={"fast": "openai/gpt-oss-20b"},
        GEMINI_MODEL_MAP={"fast": "gemini-3.8-flash", "gemini-only": "gemini-3.8-flash"},
    )
    app = make_test_app(custom_settings=settings)

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="testserver").pass_through()
        groq_route = mock.post(GROQ_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("groq"))
        )
        gemini_route = mock.post(GEMINI_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("gemini"))
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "gemini-only", "messages": [{"role": "user", "content": "hi"}]},
                )

                # Unmapped everywhere -> caller error, no provider is called.
                unmapped_resp = await client.post(
                    "/v1/chat/completions",
                    json={"model": "unknown-model", "messages": [{"role": "user", "content": "hi"}]},
                )

    assert resp.status_code == 200
    assert resp.headers["X-ModelRelay-Provider"] == "gemini"
    assert groq_route.call_count == 0
    assert gemini_route.call_count == 1

    assert unmapped_resp.status_code == 404
    assert unmapped_resp.json()["error"]["code"] == "model_not_found"


async def test_tool_and_image_messages_are_forwarded_unchanged() -> None:
    app = make_test_app(custom_settings=make_test_settings())
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is in this image?"},
                {"type": "image_url", "image_url": {"url": "https://example.com/cat.png"}},
            ],
        },
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "lookup", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "a cat"},
    ]

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="testserver").pass_through()
        groq_route = mock.post(GROQ_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("groq"))
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                resp = await client.post(
                    "/v1/chat/completions", json={"model": "fast", "messages": messages}
                )

    assert resp.status_code == 200
    # Exact equality also proves unset optional fields are not invented.
    assert json.loads(groq_route.calls[0].request.content) == {
        "model": "openai/gpt-oss-20b",
        "messages": messages,
    }


def test_importing_main_does_not_build_an_app() -> None:
    import app.main

    assert not hasattr(app.main, "app")


async def test_all_providers_fail_returns_503_with_details() -> None:
    settings = make_test_settings()
    app = make_test_app(custom_settings=settings)

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="testserver").pass_through()
        mock.post(GROQ_URL).mock(side_effect=httpx.ReadTimeout("slow"))
        mock.post(GEMINI_URL).mock(
            return_value=httpx.Response(502, json={"error": {"message": "bad gateway"}})
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                resp = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)

    assert resp.status_code == 503
    assert resp.json() == {
        "error": {
            "message": "All providers unavailable.",
            "details": [
                {"provider": "groq", "reason": "timeout"},
                {"provider": "gemini", "reason": "upstream_502"},
            ],
        }
    }


async def test_circuit_breaker_skips_open_provider_and_recovers(fake_clock: FakeClock) -> None:
    settings = make_test_settings(CB_FAILURE_THRESHOLD=2, CB_COOLDOWN_SECONDS=15.0)
    app = make_test_app(custom_settings=settings, clock=fake_clock)

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="testserver").pass_through()
        groq_route = mock.post(GROQ_URL).mock(
            side_effect=[
                httpx.Response(500, json={"error": "err1"}),
                httpx.Response(500, json={"error": "err2"}),
                httpx.Response(200, json=_ok_body("groq")),
            ]
        )
        gemini_route = mock.post(GEMINI_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("gemini"))
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                # 2 failures open Groq's breaker (both served by Gemini fallback).
                r1 = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)
                r2 = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)
                assert r1.headers["X-ModelRelay-Provider"] == "gemini"
                assert r2.headers["X-ModelRelay-Provider"] == "gemini"
                assert app.state.breakers["groq"].state == BreakerState.OPEN
                assert groq_route.call_count == 2

                # 3rd request before cooldown must skip Groq completely.
                r3 = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)
                assert r3.headers["X-ModelRelay-Provider"] == "gemini"
                assert groq_route.call_count == 2
                assert gemini_route.call_count == 3

                # Advance past cooldown -> half-open trial hits Groq and closes it.
                fake_clock.advance(15.0)
                r4 = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)
                assert r4.status_code == 200
                assert r4.headers["X-ModelRelay-Provider"] == "groq"
                assert groq_route.call_count == 3
                assert app.state.breakers["groq"].state == BreakerState.CLOSED


async def test_half_open_concurrency_allows_only_one_trial(fake_clock: FakeClock) -> None:
    settings = make_test_settings(CB_FAILURE_THRESHOLD=1, CB_COOLDOWN_SECONDS=10.0)
    app = make_test_app(custom_settings=settings, clock=fake_clock)

    trial_started = asyncio.Event()
    release_trial = asyncio.Event()
    groq_calls = 0

    async def groq_handler(request: httpx.Request) -> httpx.Response:
        nonlocal groq_calls
        groq_calls += 1
        if groq_calls == 1:
            return httpx.Response(500, json={"error": "trip"})
        # Second call is the half-open trial: pause while a concurrent request arrives.
        trial_started.set()
        await release_trial.wait()
        return httpx.Response(200, json=_ok_body("groq"))

    with respx.mock(assert_all_called=False) as mock:
        mock.route(host="testserver").pass_through()
        mock.post(GROQ_URL).mock(side_effect=groq_handler)
        gemini_route = mock.post(GEMINI_URL).mock(
            return_value=httpx.Response(200, json=_ok_body("gemini"))
        )

        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                # Trip Groq open.
                trip_resp = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)
                assert trip_resp.headers["X-ModelRelay-Provider"] == "gemini"
                assert app.state.breakers["groq"].state == BreakerState.OPEN

                # Advance past cooldown so next request triggers half-open.
                fake_clock.advance(10.0)

                # Launch trial request 1 and wait until it is in-flight at Groq.
                task1 = asyncio.create_task(
                    client.post("/v1/chat/completions", json=SAMPLE_REQUEST)
                )
                await trial_started.wait()

                # Concurrent request 2 must NOT hit Groq; it must fall back to Gemini.
                resp2 = await client.post("/v1/chat/completions", json=SAMPLE_REQUEST)
                assert resp2.status_code == 200
                assert resp2.headers["X-ModelRelay-Provider"] == "gemini"
                assert groq_calls == 2  # still only 1 initial + 1 trial

                # Let the trial complete and verify it closes the breaker.
                release_trial.set()
                resp1 = await task1
                assert resp1.status_code == 200
                assert resp1.headers["X-ModelRelay-Provider"] == "groq"
                assert app.state.breakers["groq"].state == BreakerState.CLOSED
                assert gemini_route.call_count == 2
