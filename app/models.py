"""
Request schemas for the /v1/chat/completions endpoint.

Only `model` and `messages` are validated; every other field the caller sends
is passed through to the upstream provider untouched (extra = "allow").
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel


class ChatMessage(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    """OpenAI-compatible chat completion request (subset we validate)."""

    model: str
    messages: list[ChatMessage]
    temperature: Optional[float] = None
    max_tokens: Optional[int] = None
    stream: Optional[bool] = None

    model_config = {"extra": "allow"}
