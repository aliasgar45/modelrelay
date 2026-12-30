"""Shared test helpers and fixtures."""

from __future__ import annotations

import time

import fakeredis
import pytest
from fastapi import FastAPI

from app.config import Settings
from app.main import create_app

AUTH_HEADERS = {"Authorization": "Bearer test-gateway-key"}


class FakeClock:
    """Deterministic monotonic clock for testing circuit breaker cooldowns."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture(autouse=True)
def ignore_developer_environment(monkeypatch) -> None:
    """Settings exported in the shell must not change what the tests do."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


def make_test_settings(**overrides) -> Settings:
    """Create isolated Settings without reading the workspace .env file."""
    defaults = {
        "GATEWAY_API_KEYS": {"test-gateway-key": "test-app", "other-key": "other-app"},
        "PROVIDERS": "groq,gemini",
        "GROQ_API_KEY": "test-groq-key",
        "GROQ_BASE_URL": "https://api.groq.com/openai/v1",
        "GROQ_MODEL_MAP": {
            "fast": "openai/gpt-oss-20b",
            "smart": "openai/gpt-oss-120b",
        },
        "GEMINI_API_KEY": "test-gemini-key",
        "GEMINI_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "GEMINI_MODEL_MAP": {
            "fast": "gemini-3.8-flash",
            "smart": "gemini-3.8-flash",
        },
        "UPSTREAM_TIMEOUT_SECONDS": 5.0,
        "EVENT_DB_PATH": ":memory:",
        "ANOMALY_DETECTION_ENABLED": False,  # tests call it directly
        "CB_FAILURE_THRESHOLD": 3,
        "CB_COOLDOWN_SECONDS": 30.0,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)


def make_test_app(
    custom_settings: Settings | None = None, clock=time.monotonic, embedder=None
) -> FastAPI:
    """Build an app with its own in-memory Redis, so tests never share buckets."""
    return create_app(
        custom_settings=custom_settings or make_test_settings(),
        clock=clock,
        embedder=embedder,
        redis_client=fakeredis.FakeAsyncRedis(server=fakeredis.FakeServer()),
    )
