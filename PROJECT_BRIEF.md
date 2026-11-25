# ModelRelay — project brief

## What it is
An OpenAI-compatible LLM gateway: a FastAPI reverse proxy between apps and LLM
providers, with fallback, rate limiting, semantic caching, and request tracing.
It's a learning project, so clarity matters more than cleverness.

## Stack
Python 3.11+, FastAPI, httpx (async), Redis, SQLite, sentence-transformers, FAISS.
Free tier only: Groq for testing. No paid services.

## Working rules
- We build in stages. Only work on the stage I name. Do not add features from later stages.
- Before writing code, propose a short plan and wait for my approval.
- Keep code simple and commented where the "why" isn't obvious.
- After each change, tell me how to run and verify it.
- Pin dependency versions in requirements.txt.

## Stages
1 passthrough proxy -> 2 fallback + circuit breaker -> 3 rate limiting ->
4 async event logging -> 5 semantic cache -> 6 tracing/dashboard ->
7 anomaly detection -> 8 Docker + deploy