# ModelRelay

An OpenAI-compatible LLM gateway built with FastAPI. Apps call one endpoint;
ModelRelay picks a provider, translates the model name, and fails over when a
provider is down. It is a learning project, built in stages
(see [PROJECT_BRIEF.md](PROJECT_BRIEF.md)).

**Done:** passthrough proxy, provider fallback, circuit breakers.
**Next:** rate limiting.

```
client -> POST /v1/chat/completions -> ModelRelay -> Groq
                                                 \-> Gemini (if Groq fails)
```

## Setup

Requires Python 3.11+.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env   # then add at least one API key
```

## Run

```bash
uvicorn app.main:create_app --factory --reload
```

```bash
curl -i http://localhost:8000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "Say hi"}]}'
```

The `X-ModelRelay-Provider` response header shows which provider answered.
Use the aliases `fast` or `smart` as the model name.

## Behaviour

| Situation | Result |
|---|---|
| Timeout, connection error, 401, 403, 429 or 5xx from a provider | Try the next provider |
| Any other provider response, including other 4xx | Returned to the caller |
| Model alias not configured on any provider | 404 `model_not_found` |
| Every provider failed or was skipped | 503 with a reason per provider |
| `"stream": true` | 400, not supported yet |

After `CB_FAILURE_THRESHOLD` consecutive failures a provider is skipped for
`CB_COOLDOWN_SECONDS`, then one trial request decides whether it is healthy.

## Limitations

- No authentication: do not expose it publicly, callers would spend your API keys.
- Circuit breaker state is in memory, so each worker process has its own.

## Test

```bash
pytest
```

Providers are mocked, so tests need no API keys or network.

## Learn

[Stages 1 and 2: concepts and interview questions](docs/learning/stages-1-2.md)
