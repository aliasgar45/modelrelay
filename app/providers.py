"""
Provider registry and model-name mapping.

Each configured provider speaks the OpenAI chat-completions protocol, with its
own base URL, API key, and alias-to-provider model mapping.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings


def join_url(base_url: str, path: str) -> str:
    """Join a provider base URL and endpoint path without double or missing slashes."""
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


@dataclass(frozen=True)
class ProviderConfig:
    """Configuration for a single upstream LLM provider."""

    name: str
    base_url: str
    api_key: str
    model_map: dict[str, str]

    @property
    def chat_completions_url(self) -> str:
        return join_url(self.base_url, "chat/completions")

    def resolve_model(self, requested_model: str) -> str | None:
        """Return the provider-specific model name, or None if unmapped."""
        return self.model_map.get(requested_model)


def build_providers(settings: Settings) -> list[ProviderConfig]:
    """Build the ordered list of active providers from settings."""
    specs = {
        "groq": (
            settings.GROQ_BASE_URL,
            settings.GROQ_API_KEY.strip(),
            settings.GROQ_MODEL_MAP,
        ),
        "gemini": (
            settings.GEMINI_BASE_URL,
            settings.GEMINI_API_KEY.strip(),
            settings.GEMINI_MODEL_MAP,
        ),
    }

    providers: list[ProviderConfig] = []
    seen: set[str] = set()
    for name in settings.provider_order:
        if name in seen:
            continue
        seen.add(name)
        base_url, api_key, model_map = specs[name]
        if not api_key:
            continue
        providers.append(
            ProviderConfig(
                name=name,
                base_url=base_url,
                api_key=api_key,
                model_map=dict(model_map),
            )
        )
    return providers
