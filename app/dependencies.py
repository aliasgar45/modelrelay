"""FastAPI dependencies that run before a request reaches a provider."""

from __future__ import annotations

import hmac

from fastapi import Depends, Request

from app.errors import GatewayError
from app.rate_limiter import RateLimitDecision


def bearer_token(request: Request) -> str:
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def same_key(supplied: str, expected: str) -> bool:
    # Constant-time compare: `==` can leak how many characters matched.
    return hmac.compare_digest(supplied.encode(), expected.encode())


async def reject_bad_key(request: Request, message: str) -> None:
    """
    Raise a 401, or a 429 once this address has sent too many wrong keys.

    Only wrong keys are counted and refused. A valid key always works, because
    many people can share one address (an office, or a proxy in front of us).
    """
    address = request.client.host if request.client else "unknown"
    decision = await request.app.state.auth_failure_limiter.check(address)
    if not decision.allowed:
        event = getattr(request.state, "event", None)
        if event is not None:
            event.discard = True  # or a flood of bad requests would fill the disk
        raise GatewayError(
            status_code=429,
            message="Too many requests with an invalid API key.",
            error_type="rate_limit_error",
            code="too_many_invalid_keys",
            headers={"Retry-After": str(decision.retry_after)},
        )
    raise GatewayError(
        status_code=401,
        message=message,
        error_type="invalid_request_error",
        code="invalid_api_key",
        headers={"WWW-Authenticate": "Bearer"},
    )


async def require_client(request: Request) -> str:
    """Return the client name that owns the bearer key, or raise a 401."""
    supplied = bearer_token(request)
    for known_key, client in request.app.state.gateway_keys.items():
        if same_key(supplied, known_key):
            request.state.event.client = client
            return client
    await reject_bad_key(request, "Missing or invalid gateway API key.")


async def require_admin(request: Request) -> None:
    if not same_key(bearer_token(request), request.app.state.admin_key):
        await reject_bad_key(request, "Missing or invalid admin API key.")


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
