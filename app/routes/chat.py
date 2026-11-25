"""
POST /v1/chat/completions — passthrough proxy to Groq.

Forwards the validated (but loosely-typed) request body to Groq's
OpenAI-compatible endpoint and returns the upstream response unchanged.
"""

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse

from app.config import settings
from app.models import ChatRequest

router = APIRouter()

UPSTREAM_URL = f"{settings.GROQ_BASE_URL}/v1/chat/completions"


@router.post("/v1/chat/completions")
async def chat_completions(body: ChatRequest, request: Request):
    # ---- streaming guard ------------------------------------------------
    if body.stream:
        return JSONResponse(
            status_code=400,
            content={"error": {"message": "Streaming is not supported yet."}},
        )

    # ---- build upstream request -----------------------------------------
    payload = body.model_dump(exclude_none=True)
    headers = {
        "Authorization": f"Bearer {settings.GROQ_API_KEY}",
        "Content-Type": "application/json",
    }

    client: httpx.AsyncClient = request.app.state.http_client

    # ---- forward to Groq ------------------------------------------------
    try:
        upstream = await client.post(UPSTREAM_URL, json=payload, headers=headers)
    except httpx.TimeoutException:
        return JSONResponse(
            status_code=504,
            content={"error": {"message": "Upstream request timed out."}},
        )
    except httpx.ConnectError:
        return JSONResponse(
            status_code=502,
            content={"error": {"message": "Could not connect to upstream provider."}},
        )

    # ---- return upstream response as-is ----------------------------------
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        media_type="application/json",
    )
