"""
Admin dashboard. The page itself is public but holds no data: it asks for the
admin key and sends it with every API request.
"""

from __future__ import annotations

import asyncio
import hmac
import secrets
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from app import metrics
from app.errors import GatewayError

PAGE = (Path(__file__).parent.parent / "static" / "dashboard.html").read_text()


async def require_admin(request: Request) -> None:
    scheme, _, key = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        key.strip().encode(), request.app.state.admin_key.encode()
    ):
        raise GatewayError(
            status_code=401,
            message="Missing or invalid admin API key.",
            error_type="invalid_request_error",
            code="invalid_api_key",
            headers={"WWW-Authenticate": "Bearer"},
        )


router = APIRouter(prefix="/dashboard")


@router.get("", response_class=HTMLResponse)
async def page() -> HTMLResponse:
    # Model names come from callers. The page never inserts them as HTML, and
    # this policy blocks any script that isn't ours if that ever goes wrong.
    nonce = secrets.token_urlsafe(16)
    return HTMLResponse(
        PAGE.replace("__NONCE__", nonce),
        headers={
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            ),
            "Cache-Control": "no-store",
        },
    )


# The queries block, so they run in a thread instead of on the event loop.


@router.get("/api/summary", dependencies=[Depends(require_admin)])
async def get_summary(request: Request, range: Literal["1h", "24h", "7d"] = "1h"):
    result = await asyncio.to_thread(metrics.summary, request.app.state.event_log.db_path, range)
    result["anomaly_detection"] = request.app.state.anomaly_detection
    return result


@router.get("/api/requests/{request_id}", dependencies=[Depends(require_admin)])
async def get_request(request: Request, request_id: str):
    result = await asyncio.to_thread(
        metrics.trace, request.app.state.event_log.db_path, request_id
    )
    if result is None:
        raise GatewayError(404, "Request not found.", "invalid_request_error", "not_found")
    return result
