"""
FastAPI application entry-point.

Creates one shared httpx.AsyncClient, ordered provider configs, per-provider
circuit breakers, the Redis rate limiter, and the event log in the lifespan context manager, storing them on app.state.
"""

from __future__ import annotations

import time
from functools import partial
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING, Callable

import httpx
from fastapi import FastAPI, Request, Response
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from app import anomaly
from app.body_limit import BodyLimitMiddleware
from app.circuit_breaker import CircuitBreaker
from app.config import Settings, get_settings
from app.errors import GatewayError, gateway_error_handler
from app.event_log import EventLog, EventLogMiddleware, delete_old_events
from app.periodic import PeriodicTask
from app.providers import build_providers
from app.rate_limiter import RateLimiter
from app.routes.chat import router as chat_router
from app.routes.dashboard import router as dashboard_router


if TYPE_CHECKING:
    from app.embedder import Embedder
    from app.semantic_cache import SemanticCache


async def build_semantic_cache(
    settings: Settings, embedder: Embedder | None, clock: Callable[[], float]
) -> SemanticCache | None:
    if not settings.SEMANTIC_CACHE_ENABLED:
        return None
    # Imported here so the heavy libraries are optional when the cache is off.
    from app.embedder import ProcessEmbedder
    from app.semantic_cache import SemanticCache

    if embedder is None:
        embedder = ProcessEmbedder(settings.EMBEDDING_MODEL)
        await embedder.start()
    return SemanticCache(
        embedder,
        threshold=settings.SEMANTIC_CACHE_THRESHOLD,
        ttl_seconds=settings.SEMANTIC_CACHE_TTL_SECONDS,
        max_entries=settings.SEMANTIC_CACHE_MAX_ENTRIES,
        clock=clock,
    )


def create_app(
    custom_settings: Settings | None = None,
    clock: Callable[[], float] = time.monotonic,
    redis_client: Redis | None = None,
    embedder: Embedder | None = None,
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
        # Short timeouts and no retries: a slow Redis must not slow every request.
        redis = redis_client or Redis.from_url(
            resolved_settings.REDIS_URL,
            socket_connect_timeout=0.25,
            socket_timeout=0.25,
            retry=Retry(NoBackoff(), 0),
        )
        app.state.admin_key = resolved_settings.ADMIN_API_KEY.strip()
        app.state.gateway_keys = resolved_settings.GATEWAY_API_KEYS
        app.state.rate_limiter = RateLimiter(
            redis,
            capacity=resolved_settings.RATE_LIMIT_CAPACITY,
            refill_per_minute=resolved_settings.RATE_LIMIT_REFILL_PER_MINUTE,
        )
        app.state.auth_failure_limiter = RateLimiter(
            redis, capacity=20, refill_per_minute=10, prefix="authfail"
        )
        app.state.semantic_cache = await build_semantic_cache(
            resolved_settings, embedder, clock
        )
        app.state.event_log = EventLog(
            resolved_settings.EVENT_DB_PATH,
            queue_size=resolved_settings.EVENT_QUEUE_SIZE,
            batch_size=resolved_settings.EVENT_BATCH_SIZE,
        )
        await app.state.event_log.start()
        db_path = resolved_settings.EVENT_DB_PATH
        retention = partial(delete_old_events, db_path, resolved_settings.EVENT_RETENTION_DAYS)
        tasks = [PeriodicTask("Deleting old events", 3600, retention)]
        app.state.anomaly_detection = resolved_settings.ANOMALY_DETECTION_ENABLED
        if resolved_settings.ANOMALY_DETECTION_ENABLED:
            check = partial(anomaly.check, db_path)
            tasks.append(PeriodicTask("Anomaly check", anomaly.CHECK_EVERY_SECONDS, check))
        for task in tasks:
            task.start()
        yield
        for task in tasks:
            await task.close()
        await app.state.event_log.close()
        if app.state.semantic_cache is not None:
            app.state.semantic_cache.close()
        await app.state.http_client.aclose()
        if redis_client is None:
            await redis.aclose()

    application = FastAPI(
        title="ModelRelay",
        version="1.0.0",
        lifespan=lifespan,
        # The API docs pages would describe the admin API to anyone.
        openapi_url=None,
    )
    application.include_router(chat_router)
    if resolved_settings.ADMIN_API_KEY.strip():
        application.include_router(dashboard_router)
    application.add_middleware(EventLogMiddleware)
    # Added last, so it runs first.
    application.add_middleware(
        BodyLimitMiddleware, max_bytes=resolved_settings.MAX_BODY_BYTES
    )
    application.add_exception_handler(GatewayError, gateway_error_handler)

    @application.get("/health")
    async def health():
        """Is the process alive? If not, restart it."""
        return {"status": "ok"}

    @application.get("/ready")
    async def ready(request: Request, response: Response):
        """
        Should this instance receive traffic?

        Redis and provider problems are reported but don't fail the check. They
        affect every instance alike, so failing would remove all of them at once
        when requests could still be answered.
        """
        logging_events = request.app.state.event_log.is_running
        redis_ok = await request.app.state.rate_limiter.is_available()
        if not logging_events:
            response.status_code = 503
        return {
            "status": "ready" if logging_events else "not_ready",
            "redis": "ok" if redis_ok else "unavailable",
        }

    return application
