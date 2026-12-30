"""A stand-in for Groq and Gemini, so benchmarks need no API keys or credits."""

from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI, Response

app = FastAPI()
state = {"groq_up": True, "delay": 0.0}

REPLY = json.dumps(
    {
        "id": "fake",
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": "hello " * 60},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 60, "total_tokens": 70},
    }
)


@app.post("/{provider}/chat/completions")
async def chat(provider: str):
    if state["delay"]:
        await asyncio.sleep(state["delay"])
    if provider == "groq" and not state["groq_up"]:
        return Response('{"error": {}}', status_code=500, media_type="application/json")
    return Response(REPLY, media_type="application/json")


@app.post("/control")
async def control(groq_up: bool = True, delay: float = 0.0):
    state.update(groq_up=groq_up, delay=delay)
    return state
