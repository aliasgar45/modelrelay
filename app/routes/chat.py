"""
POST /v1/chat/completions — provider-ordered proxy with circuit breaker fallback.

Tries configured providers in order, maps the requested model per provider,
skips providers whose circuit breaker is open or that lack a model mapping,
and fails over on transport errors, 401/403, 429, and 5xx responses.
"""

from __future__ import annotations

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
    """Send the request to the first healthy provider that supports the model."""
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
    client: httpx.AsyncClient = request.app.state.http_client
    providers: list[ProviderConfig] = request.app.state.providers
    breakers: dict[str, CircuitBreaker] = request.app.state.breakers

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

    attempts = event.failed_attempts

    for provider in providers:
        # Check model mapping before touching the breaker so an unmapped model
        # never consumes a half-open trial slot.
        mapped_model = provider.resolve_model(body.model)
        if mapped_model is None:
            attempts.append({"provider": provider.name, "reason": "unmapped_model"})
            continue

        breaker = breakers[provider.name]
        if not breaker.allow_request():
            attempts.append({"provider": provider.name, "reason": "breaker_open"})
            continue

        payload = {**base_payload, "model": mapped_model}
        headers = {
            "Authorization": f"Bearer {provider.api_key}",
            "Content-Type": "application/json",
        }

        outcome_recorded = False
        try:
            upstream = await client.post(
                provider.chat_completions_url,
                json=payload,
                headers=headers,
            )

            if upstream.status_code in FAILOVER_STATUS_CODES or upstream.status_code >= 500:
                breaker.record_failure()
                outcome_recorded = True
                attempts.append(
                    {"provider": provider.name, "reason": f"upstream_{upstream.status_code}"}
                )
                continue

            # 2xx / 3xx / caller-error 4xx (except 401/403/429): provider is healthy.
            breaker.record_success()
            outcome_recorded = True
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
        except httpx.TimeoutException:
            breaker.record_failure()
            outcome_recorded = True
            attempts.append({"provider": provider.name, "reason": "timeout"})
            continue
        except httpx.ConnectError:
            breaker.record_failure()
            outcome_recorded = True
            attempts.append({"provider": provider.name, "reason": "connect_error"})
            continue
        except httpx.RequestError:
            breaker.record_failure()
            outcome_recorded = True
            attempts.append({"provider": provider.name, "reason": "request_error"})
            continue
        finally:
            if not outcome_recorded:
                breaker.release_trial()

    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "message": "All providers unavailable.",
                "details": attempts,
            }
        },
    )
