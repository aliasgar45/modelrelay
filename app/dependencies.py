"""FastAPI dependencies that run before a request reaches a provider."""

from __future__ import annotations

import hmac

from fastapi import Depends, Request

from app.errors import GatewayError
from app.rate_limiter import RateLimitDecision


async def require_client(request: Request) -> str:
    """Return the client name that owns the bearer key, or raise a 401."""
    scheme, _, key = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() == "bearer":
        supplied = key.strip().encode()
        for known_key, client in request.app.state.gateway_keys.items():
            # Constant-time compare: `==` can leak how many characters matched.
            if hmac.compare_digest(supplied, known_key.encode()):
                request.state.event.client = client
                return client
    raise GatewayError(
        status_code=401,
        message="Missing or invalid gateway API key.",
        error_type="invalid_request_error",
        code="invalid_api_key",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def enforce_rate_limit(
    request: Request, client: str = Depends(require_client)
) -> RateLimitDecision:
    """Charge the client one token, or raise a 429 if its bucket is empty."""
    with request.state.event.span("rate limit") as span:
        decision = await request.app.state.rate_limiter.check(client)
        if decision.remaining is None:
            span.status, span.detail = "error", "redis_unavailable"
        else:
            span.detail = "allowed" if decision.allowed else "rejected"
    if not decision.allowed:
        raise GatewayError(
            status_code=429,
            message=f"Rate limit exceeded. Retry in {decision.retry_after} seconds.",
            error_type="rate_limit_error",
            code="rate_limit_exceeded",
            headers=decision.headers,
        )
    return decision
