"""
POST /v1/chat/completions — provider-ordered proxy with circuit breaker fallback.

Tries configured providers in order, maps the requested model per provider,
skips providers whose circuit breaker is open or that lack a model mapping,
and fails over on transport errors, 401/403, 429, and 5xx responses.
"""

from __future__ import annotations

from typing import Any

import httpx
from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse

from app.circuit_breaker import CircuitBreaker
from app.dependencies import enforce_rate_limit
from app.event_log import RequestEvent
from app.models import ChatRequest
from app.providers import ProviderConfig
from app.rate_limiter import RateLimitDecision

router = APIRouter()

FAILOVER_STATUS_CODES = {401, 403, 429}


@router.post("/v1/chat/completions")
async def chat_completions(
    body: ChatRequest,
    request: Request,
    rate_limit: RateLimitDecision = Depends(enforce_rate_limit),
):
    response = await relay(body, request)
    response.headers.update(rate_limit.headers)
    return response


async def relay(body: ChatRequest, request: Request) -> Response:
    """Answer from the semantic cache if possible, otherwise from a provider."""
    event: RequestEvent = request.state.event
    event.model = body.model[:200]  # caller-controlled, so cap what we store

    if body.stream:
        return JSONResponse(
            status_code=400,
            content={"error": {"message": "Streaming is not supported yet."}},
        )

    # exclude_unset (not exclude_none) forwards exactly what the caller sent,
    # including explicit nulls such as `"content": null` on tool-call messages.
    base_payload = body.model_dump(exclude_unset=True)
    providers: list[ProviderConfig] = request.app.state.providers
    # A model no provider knows is the caller's mistake, not an outage. A 503
    # would make client SDKs retry a request that can never succeed.
    if all(provider.resolve_model(body.model) is None for provider in providers):
        return JSONResponse(
            status_code=404,
            content={
                "error": {
                    "message": f"Model '{body.model}' is not configured on this gateway.",
                    "type": "invalid_request_error",
                    "param": "model",
                    "code": "model_not_found",
                }
            },
        )

    cache = request.app.state.semantic_cache
    if cache is None:
        return await call_providers(body, request, base_payload)

    event.cache = "bypass"
    query = None
    # Both directives skip the cache entirely, for reading and for saving.
    cache_control = request.headers.get("Cache-Control", "").lower()
    if "no-cache" not in cache_control and "no-store" not in cache_control:
        with event.span("cache lookup") as span:
            query = await cache.prepare(event.client, base_payload)
            hit = cache.lookup(query) if query is not None else None
            if query is not None:
                event.cache = "hit" if hit is not None else "miss"
            span.detail = event.cache

        if hit is not None:
            return Response(
                content=hit.body,
                media_type="application/json",
                headers={
                    "X-ModelRelay-Cache": "hit",
                    "X-ModelRelay-Cache-Similarity": f"{hit.similarity:.3f}",
                },
            )

    response = await call_providers(body, request, base_payload)
    if query is not None and response.status_code == 200:
        cache.store(query, response.body)
    response.headers["X-ModelRelay-Cache"] = event.cache
    return response


async def call_providers(
    body: ChatRequest, request: Request, base_payload: dict[str, Any]
) -> Response:
    """Send the request to the first healthy provider that supports the model."""
    event: RequestEvent = request.state.event
    client: httpx.AsyncClient = request.app.state.http_client
    providers: list[ProviderConfig] = request.app.state.providers
    breakers: dict[str, CircuitBreaker] = request.app.state.breakers

    attempts = event.failed_attempts

    for provider in providers:
        # Check model mapping before touching the breaker so an unmapped model
        # never consumes a half-open trial slot.
        mapped_model = provider.resolve_model(body.model)
        if mapped_model is None:
            attempts.append({"provider": provider.name, "reason": "unmapped_model"})
            event.skip(f"provider:{provider.name}", "unmapped_model")
            continue

        breaker = breakers[provider.name]
        if not breaker.allow_request():
            attempts.append({"provider": provider.name, "reason": "breaker_open"})
            event.skip(f"provider:{provider.name}", "breaker_open")
            continue

        payload = {**base_payload, "model": mapped_model}
        headers = {
            "Authorization": f"Bearer {provider.api_key}",
            "Content-Type": "application/json",
        }

        reason = None  # why to try the next provider, if we should
        try:
            with event.span(f"provider:{provider.name}") as span:
                upstream = await client.post(
                    provider.chat_completions_url,
                    json=payload,
                    headers=headers,
                )
            span.detail = str(upstream.status_code)
            if upstream.status_code in FAILOVER_STATUS_CODES or upstream.status_code >= 500:
                reason = f"upstream_{upstream.status_code}"
        except httpx.TimeoutException:
            reason = "timeout"
        except httpx.ConnectError:
            reason = "connect_error"
        except httpx.RequestError:
            reason = "request_error"
        except BaseException:
            # Cancelled, or a bug on our side: that says nothing about the
            # provider's health, so only give back the half-open trial slot.
            breaker.release_trial()
            raise

        if reason is not None:
            breaker.record_failure()
            attempts.append({"provider": provider.name, "reason": reason})
            span.status, span.detail = "error", reason
            continue

        # 2xx / 3xx / caller-error 4xx (except 401/403/429): provider is healthy.
        breaker.record_success()
        event.provider = provider.name
        try:
            event.set_usage(upstream.json())
        except ValueError:
            pass  # not JSON: still return it, just without token counts
        return Response(
            content=upstream.content,
            status_code=upstream.status_code,
            media_type="application/json",
            headers={"X-ModelRelay-Provider": provider.name},
        )

    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "message": "All providers unavailable.",
                "details": attempts,
            }
        },
    )
