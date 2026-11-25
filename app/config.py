"""
Configuration loaded from environment / .env file.

pydantic-settings reads .env automatically — no python-dotenv needed.
"""

from pydantic_settings import BaseSettings
from pydantic import Field


class Settings(BaseSettings):
    """App-wide settings.  Validated once at import time."""

    GROQ_API_KEY: str = Field(min_length=1, description="Groq API key (required)")
    GROQ_BASE_URL: str = "https://api.groq.com/openai"
    UPSTREAM_TIMEOUT_SECONDS: float = 30.0

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}


# Singleton — import this everywhere.
# If GROQ_API_KEY is missing or empty the app crashes immediately with a
# clear validation error instead of starting a broken proxy.
settings = Settings()
