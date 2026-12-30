# ModelRelay

An OpenAI-compatible LLM gateway built with FastAPI. Apps call one endpoint;
ModelRelay picks a provider, translates the model name, and fails over when a
provider is down. It is a learning project, built in stages
(see [PROJECT_BRIEF.md](PROJECT_BRIEF.md)).

**Done:** passthrough proxy, provider fallback, circuit breakers, gateway API
keys, per-client rate limiting, async event logging, semantic cache,
tracing and a dashboard, anomaly detection,
Docker and CI.

```
client -> POST /v1/chat/completions -> ModelRelay -> Groq
                                                 \-> Gemini (if Groq fails)
```

## Quick start with Docker

```bash
cp .env.example .env    # add a provider key and replace the example gateway key
docker compose up --build
```

This starts the gateway on <http://localhost:8000> with its own Redis. The event
log is kept in a Docker volume. To include the semantic cache (a much larger
image):

```bash
BUILD_TARGET=with-cache SEMANTIC_CACHE_ENABLED=true docker compose up --build
```

`docker compose stop` lets requests in progress finish first.

## Setup without Docker for the gateway

Requires Python 3.11+ and Docker (for Redis).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env
docker run -d --name modelrelay-redis -p 127.0.0.1:6379:6379 redis:7-alpine
```

In `.env`, add at least one provider key and replace the example key in
`GATEWAY_API_KEYS`. Generate one with:

```bash
python3 -c "import secrets; print('mr-' + secrets.token_urlsafe(32))"
```

After a reboot, restart Redis with `docker start modelrelay-redis`.

## Run

```bash
uvicorn app.main:create_app --factory --reload
```

```bash
curl -i http://localhost:8000/v1/chat/completions \
  -H 'Authorization: Bearer YOUR_GATEWAY_KEY' \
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
| Missing or unknown gateway key | 401 `invalid_api_key` |
| Client's token bucket is empty | 429 `rate_limit_exceeded` with `Retry-After` |
| Redis unavailable | Requests are allowed without a limit, and a warning is logged |
| Model alias not configured on any provider | 404 `model_not_found` |
| Every provider failed or was skipped | 503 with a reason per provider |
| `"stream": true` | 400, not supported yet |

After `CB_FAILURE_THRESHOLD` consecutive failures a provider is skipped for
`CB_COOLDOWN_SECONDS`, then one trial request decides whether it is healthy.

Each client can burst `RATE_LIMIT_CAPACITY` requests, then continues at
`RATE_LIMIT_REFILL_PER_MINUTE`. Limits are shared by every gateway process.

## Semantic cache

Off by default. It answers a question from memory when the same client recently
asked one with the same meaning. To turn it on:

```bash
pip install -r requirements-cache.txt   # large: includes PyTorch
# then set SEMANTIC_CACHE_ENABLED=true in .env
```

The first start downloads a small model from Hugging Face. Embedding then runs
locally. Responses include `X-ModelRelay-Cache`: `hit`, `miss` or `bypass`. Send
`Cache-Control: no-cache` to skip it for one request.

**It can return a wrong answer** when two questions look alike but differ in
meaning. Keep it off for personal, time-sensitive or high-risk questions. Measure
the cutoff with `python -m evals.semantic_cache_eval`.

## Dashboard

Set `ADMIN_API_KEY` in `.env` (different from every gateway key), restart, and open
<http://localhost:8000/dashboard>. It shows traffic, errors, p50/p95/p99 latency,
tokens per client, provider failures and a timeline for each recent request.
Without that key the dashboard is off.

Latency covers successful requests only, because rejected ones finish almost
instantly and would hide slowness. The 7-day view gets slow with a few hundred
thousand requests.

## Alerts

Every minute the gateway compares the last 5 minutes with the previous 24 hours.
It raises an alert when the error rate, fallback rate, p95 latency or one client's
token use is unusually high. Alerts appear on the dashboard and in the server log
(`ALERT opened` and `ALERT closed`). Nothing is sent anywhere else.

It needs at least 20 requests in 5 minutes to judge rates and latency. Set
`ANOMALY_DETECTION_ENABLED=false` to turn it off. Measure it on simulated traffic
with `python -m evals.anomaly_eval`.

## Event log

Every chat request is recorded in `data/events.db` (SQLite): client, model,
provider, status, latency, tokens, failed attempts and cache result. Prompts and replies are
never stored. The `X-Request-ID` response header matches the `request_id` column.

Events are saved in the background. If the queue is full or a write fails they
are dropped with a warning, so do not use them for billing.

## Running it for others

- Compose listens on this computer only. Put a proxy with HTTPS in front, and set
  `FORWARDED_ALLOW_IPS` to the proxy's address so callers' real addresses are used.
- `GET /health` says the process is alive. `GET /ready` says it can take traffic.
- After 20 wrong keys, an address gets one more try every 6 seconds. Valid keys
  always work.
- Bodies over `MAX_BODY_BYTES` (10 MB) get a 413. Events older than
  `EVENT_RETENTION_DAYS` (30) are deleted.

## Limitations

- Limits count requests, not LLM tokens, so one huge prompt costs the same as a small one.
- Gateway keys are stored in plain text in `.env`.
- There is no total time limit: two providers timing out can take 60 seconds.
- No streaming.
- Circuit breaker state is in memory, so each worker process has its own.

## Test

```bash
pytest
```

Providers are mocked, so tests need no API keys. Rate limiter tests also run
against local Redis (database 15), and skip that part if it is not running.

## Learn

- [Stages 1 and 2: proxy, fallback, circuit breaker](docs/learning/stages-1-2.md)
- [Stage 3: rate limiting and API keys](docs/learning/stage-3.md)
- [Stage 4: async event logging](docs/learning/stage-4.md)
- [Stage 5: semantic cache](docs/learning/stage-5.md)
- [Stage 6: tracing and dashboard](docs/learning/stage-6.md)
- [Stage 7: anomaly detection](docs/learning/stage-7.md)
- [Stage 8: Docker, deployment and a mock interview](docs/learning/stage-8.md)
