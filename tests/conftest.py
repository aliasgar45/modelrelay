"""Shared test helpers and fixtures."""

from __future__ import annotations

import pytest

from app.config import Settings


class FakeClock:
    """Deterministic monotonic clock for testing circuit breaker cooldowns."""

    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def fake_clock() -> FakeClock:
    return FakeClock()


def make_test_settings(**overrides) -> Settings:
    """Create isolated Settings without reading the workspace .env file."""
    defaults = {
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
        "CB_FAILURE_THRESHOLD": 3,
        "CB_COOLDOWN_SECONDS": 30.0,
    }
    defaults.update(overrides)
    return Settings(_env_file=None, **defaults)
