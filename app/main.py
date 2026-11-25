"""
FastAPI application entry-point.

Creates one shared httpx.AsyncClient in the lifespan context manager
(connection pooling, explicit timeouts) and tears it down on shutdown.
"""

from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app.config import settings
from app.routes.chat import router as chat_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage the shared HTTP client's lifecycle."""
    timeout = httpx.Timeout(
        connect=5.0,
        read=settings.UPSTREAM_TIMEOUT_SECONDS,
        write=5.0,
        pool=5.0,
    )
    app.state.http_client = httpx.AsyncClient(timeout=timeout)
    yield
    await app.state.http_client.aclose()


app = FastAPI(title="ModelRelay", version="0.1.0", lifespan=lifespan)

app.include_router(chat_router)


@app.get("/health")
async def health():
    return {"status": "ok"}
