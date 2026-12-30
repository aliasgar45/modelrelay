"""
Configuration loaded from environment / .env file.

pydantic-settings reads .env automatically — no python-dotenv needed.
"""

from __future__ import annotations

import logging
from typing import Dict

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS = {"groq", "gemini"}
DEFAULT_EMBEDDING_MODEL = "sentence-transformers/all-MiniLM-L6-v2"


class Settings(BaseSettings):
    """App-wide settings. Validated at startup."""

    # Gateway key -> client name. Two keys may share a name (and so a rate
    # limit), which lets a client rotate keys without downtime.
    GATEWAY_API_KEYS: Dict[str, str] = Field(default_factory=dict)

    # Opens /dashboard, which shows every client's usage. Empty: dashboard off.
    ADMIN_API_KEY: str = ""

    PROVIDERS: str = "groq,gemini"

    # Groq
    GROQ_API_KEY: str = ""
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"
    GROQ_MODEL_MAP: Dict[str, str] = Field(
        default_factory=lambda: {
            "fast": "openai/gpt-oss-20b",
            "smart": "openai/gpt-oss-120b",
        }
    )

    # Gemini (OpenAI-compatible endpoint)
    GEMINI_API_KEY: str = ""
    GEMINI_BASE_URL: str = "https://generativelanguage.googleapis.com/v1beta/openai/"
    GEMINI_MODEL_MAP: Dict[str, str] = Field(
        default_factory=lambda: {
            "fast": "gemini-3.8-flash",
            "smart": "gemini-3.8-flash",
        }
    )

    # Timeouts & Circuit Breaker
    UPSTREAM_TIMEOUT_SECONDS: float = Field(default=30.0, gt=0)
    CB_FAILURE_THRESHOLD: int = Field(default=3, ge=1)
    CB_COOLDOWN_SECONDS: float = Field(default=30.0, gt=0)

    # Rate limiting (token bucket, per client)
    REDIS_URL: str = "redis://localhost:6379/0"
    RATE_LIMIT_CAPACITY: int = Field(default=10, ge=1)
    RATE_LIMIT_REFILL_PER_MINUTE: float = Field(default=30.0, gt=0)

    # Request event log (SQLite)
    EVENT_DB_PATH: str = "data/events.db"
    EVENT_QUEUE_SIZE: int = Field(default=10_000, ge=1)
    EVENT_BATCH_SIZE: int = Field(default=100, ge=1)
    EVENT_RETENTION_DAYS: int = Field(default=30, ge=1)

    # Large enough for a few images in one request.
    MAX_BODY_BYTES: int = Field(default=10_000_000, ge=1)

    # Compares recent traffic with the last 24 hours and raises alerts.
    ANOMALY_DETECTION_ENABLED: bool = True

    # Semantic cache. Off by default: similar questions can have different
    # answers, so turning it on is a deliberate choice.
    SEMANTIC_CACHE_ENABLED: bool = False
    # Measured with `python -m evals.semantic_cache_eval`; re-measure if the
    # embedding model changes, because scores differ between models.
    SEMANTIC_CACHE_THRESHOLD: float = Field(default=0.94, gt=0, le=1)
    SEMANTIC_CACHE_TTL_SECONDS: float = Field(default=3600.0, gt=0)
    SEMANTIC_CACHE_MAX_ENTRIES: int = Field(default=1000, ge=1)
    EMBEDDING_MODEL: str = DEFAULT_EMBEDDING_MODEL

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        # Validation errors would otherwise print API keys to the logs.
        "hide_input_in_errors": True,
    }

    @field_validator("PROVIDERS")
    @classmethod
    def validate_providers(cls, value: str) -> str:
        names = [p.strip().lower() for p in value.split(",") if p.strip()]
        if not names:
            raise ValueError("PROVIDERS must list at least one provider name.")
        unknown = [p for p in names if p not in SUPPORTED_PROVIDERS]
        if unknown:
            raise ValueError(
                f"Unsupported provider(s) in PROVIDERS: {unknown}. "
                f"Supported: {sorted(SUPPORTED_PROVIDERS)}"
            )
        return ",".join(names)

    @model_validator(mode="after")
    def validate_gateway_keys(self) -> "Settings":
        keys = self.GATEWAY_API_KEYS
        if not keys or any(not k.strip() or not name.strip() for k, name in keys.items()):
            raise ValueError(
                "GATEWAY_API_KEYS must be a JSON object with at least one non-empty "
                'key and client name, e.g. {"your-secret-key":"my-app"}.'
            )
        if "replace-me" in keys:
            raise ValueError("Replace the example key in GATEWAY_API_KEYS: it is public.")
        if 0 < len(self.ADMIN_API_KEY.strip()) < 16:
            raise ValueError("ADMIN_API_KEY must have at least 16 characters.")
        if self.ADMIN_API_KEY in keys:
            raise ValueError("ADMIN_API_KEY must be different from every gateway key.")
        return self

    @model_validator(mode="after")
    def validate_provider_keys(self) -> "Settings":
        configured = self.provider_order
        key_by_provider = {
            "groq": self.GROQ_API_KEY.strip(),
            "gemini": self.GEMINI_API_KEY.strip(),
        }
        active = [name for name in configured if key_by_provider.get(name)]

        if not active:
            raise ValueError(
                "At least one configured provider must have a non-empty API key "
                f"(checked {configured})."
            )

        if len(active) == 1:
            missing = [name for name in configured if name not in active]
            logger.warning(
                "Only one provider has an API key (%s); fallback provider(s) %s will be disabled.",
                active[0],
                missing,
            )

        return self

    @property
    def provider_order(self) -> list[str]:
        return [p.strip().lower() for p in self.PROVIDERS.split(",") if p.strip()]


def get_settings() -> Settings:
    return Settings()
