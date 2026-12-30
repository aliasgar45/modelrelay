"""
FastAPI application entry-point.

Creates one shared httpx.AsyncClient, ordered provider configs, and per-provider
circuit breakers in the lifespan context manager, storing them on app.state.
"""

from __future__ import annotations

import time
from contextlib import asynccontextmanager
from typing import Callable

import httpx
from fastapi import FastAPI

from app.circuit_breaker import CircuitBreaker
from app.config import Settings, get_settings
from app.providers import build_providers
from app.routes.chat import router as chat_router


def create_app(
    custom_settings: Settings | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> FastAPI:
    """
    Build a configured FastAPI app instance.

    Run with `uvicorn app.main:create_app --factory`. There is deliberately no
    module-level `app`: importing this file must not require real API keys.
    """
    resolved_settings = custom_settings or get_settings()
    providers = build_providers(resolved_settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        timeout = httpx.Timeout(
            connect=5.0,
            read=resolved_settings.UPSTREAM_TIMEOUT_SECONDS,
            write=5.0,
            pool=5.0,
        )
        app.state.http_client = httpx.AsyncClient(timeout=timeout)
        app.state.providers = providers
        app.state.breakers = {
            p.name: CircuitBreaker(
                failure_threshold=resolved_settings.CB_FAILURE_THRESHOLD,
                cooldown_seconds=resolved_settings.CB_COOLDOWN_SECONDS,
                clock=clock,
            )
            for p in providers
        }
        yield
        await app.state.http_client.aclose()

    application = FastAPI(title="ModelRelay", version="0.2.0", lifespan=lifespan)
    application.include_router(chat_router)

    @application.get("/health")
    async def health():
        return {"status": "ok"}

    return application
