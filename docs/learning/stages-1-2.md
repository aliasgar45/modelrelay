# Stages 1 and 2: concepts and interview prep

Read a section, find the code it names, then answer the questions at the end
out loud without looking.

## 1. Your 60-second project pitch

> I built an OpenAI-compatible LLM gateway in FastAPI. Apps talk to one
> endpoint and the gateway routes to Groq or Gemini. LLM providers are slow,
> rate-limited and sometimes down, so I added ordered fallback and a circuit
> breaker per provider. When a provider keeps failing we stop calling it, so
> users don't wait for a timeout every time, and after a cooldown a single
> trial request checks whether it has recovered. Failures are tested
> deterministically with mocked providers and a fake clock.

Expect the follow-up "what would you change for production?" Section 6 answers it.

## 2. Stage 1: the proxy

### Reverse proxy / API gateway
A server that sits in front of other services. Clients know only the gateway.
**Gain:** one place for keys, routing, limits and logs.
**Cost:** an extra network hop, and the gateway is now a single point of failure.
**Code:** `app/routes/chat.py`

### Async I/O
An LLM call is mostly waiting. With `async`, one thread starts a request, and at
`await` serves other requests until the reply arrives. This suits **I/O-bound**
work. **CPU-bound** work blocks the event loop and stalls everyone, which will
matter in Stage 5 when you compute embeddings.
**Code:** `await client.post(...)`

### Connection pooling
A new HTTPS connection needs TCP and TLS handshakes, costing several round trips.
One shared `AsyncClient` keeps connections open and reuses them.
**Code:** `lifespan` in `app/main.py`

Capacity estimate with **Little's law**, `concurrency = throughput x latency`:
httpx allows 100 connections by default, so at 2 seconds per LLM call the ceiling
is about 100 / 2 = **50 requests per second** per process.

### Timeouts
Without timeouts, one stuck provider slowly takes every connection you have.
There are four kinds: connect, read, write and pool (waiting for a free connection).
**Subtle point:** httpx's read timeout is the longest wait *between chunks of
data*, not a limit on the whole request. A total limit is called a **deadline**,
and this project does not have one yet.

### Fail-fast configuration
Missing keys crash the app at startup rather than on a user's first request.
**Code:** validators in `app/config.py`

### LLM API basics
- **Stateless:** the API remembers nothing. Clients resend the whole conversation,
  so long chats cost more input tokens each turn.
- **Tool calling:** the model replies with `tool_calls`, your app runs the
  function, then sends the result as a `tool` message with the matching
  `tool_call_id`. The model never runs the function itself.
- **Multimodal:** `content` can be a list of text and image parts.
- **Tokens and latency:** output is generated one token at a time, so longer
  answers take longer. Key measures are time to first token and tokens per second.

## 3. Stage 2: fallback and circuit breaker

### Retry, fallback, circuit breaker

| Pattern | Meaning | Good for |
|---|---|---|
| Retry | Same provider again, with backoff and jitter | Brief glitches |
| Fallback | Different provider | Provider is down or rate-limited |
| Circuit breaker | Stop calling for a while | Provider is *staying* down |

**Jitter** is randomness in the wait. Without it, clients all retry together and
knock over a service that was recovering (a **retry storm**).

### Why fallback alone is not enough
If Groq hangs, every request waits about 30 seconds before reaching Gemini.
Waiting requests pile up and use your connections, so Groq's outage becomes
yours: a **cascading failure**. The breaker skips Groq immediately.

### The state machine

```
            3 failures in a row
  CLOSED ------------------------> OPEN
    ^                              |  ^
    | trial succeeds     cooldown  |  | trial fails
    |                      passed  v  |
    +--------------------------- HALF_OPEN
```

- **CLOSED:** healthy, requests flow.
- **OPEN:** requests are skipped.
- **HALF_OPEN:** exactly one trial request goes through. Allowing all of them
  would stampede a recovering provider (**thundering herd**).

**Code:** `app/circuit_breaker.py`

### Which errors should fail over?
Ask: *would another provider give a different answer?*
- 5xx, timeout, 429: yes, the problem is on that provider's side.
- 400, 422: no, the request itself is bad, so return it to the caller.
- 401, 403: yes, because it is *our* key that is wrong, not the caller's. The
  danger is that fallback hides the broken key, so this needs an alert.

### Status codes are a contract
An unknown model used to return 503. Client SDKs commonly retry 5xx
automatically, so a typo caused repeated pointless calls. It now returns 404.

### Fallback has an AI-specific cost
Gemini is not a drop-in copy of Groq's model. The same prompt can give different
quality, format, context limits and tool-calling behaviour. Test prompts on
every model you may fall back to.

### Timeouts and double cost
A timeout does not mean nothing happened: the first provider may have completed
the work and counted the tokens. Here that only wastes tokens. For payments it
would charge twice, which is why those APIs use **idempotency keys**.

### Availability maths
If two providers are each up 99% of the time and fail **independently**, both
are down 0.01 x 0.01 = 0.01% of the time, giving 99.99%. Real failures can be
correlated (same cloud, same region), and the gateway itself must also be up.

## 4. Engineering practices used here

- **Dependency injection:** the breaker receives its `clock`, so tests advance
  time instantly instead of sleeping.
- **Application factory:** `create_app()` builds the app. Importing the file has
  no side effects, so tests run without real keys.
- **Monotonic clock:** `time.monotonic()` never goes backwards. `time.time()` can
  jump when the system clock is corrected, which would break cooldowns.
- **Cleanup on cancellation:** if a trial request is cancelled, `finally` releases
  the trial slot. Otherwise the provider could stay blocked forever.
- **Mock at the network boundary:** `respx` fakes providers, so the routing code
  under test is real.

## 5. Bugs we found, as interview stories

"Tell me about a bug" is a common question. Use situation, cause, fix, lesson.

1. **Silent data loss.** Pydantic drops unknown fields by default, so
   `tool_call_id` vanished with no error. Fix: allow extra fields and test that
   the forwarded payload equals the input. Lesson: a proxy should be permissive
   about what it does not understand.
2. **Works on my machine.** Tests passed only because a local `.env` existed.
   Fix: application factory. Lesson: avoid work at import time.
3. **Wrong status code.** A caller mistake was reported as an outage. Lesson:
   error codes drive client behaviour.

## 6. Known weaknesses and how you would fix them

| Weakness | Improvement |
|---|---|
| Breaker state is per process, so 4 workers means 4 breakers | Share it in Redis, at the cost of a network call and a new dependency |
| Counts consecutive failures, so failing every other request never trips it | Error rate over a sliding window |
| A slow request that started *before* the breaker opened can still close it when it succeeds | Ignore results from before the latest state change |
| 429 is treated like an outage, and `Retry-After` is ignored | Use `Retry-After` as the cooldown |
| No total deadline across providers | Give each request a time budget |
| No authentication | Gateway API keys |
| No streaming | Server-sent events; fallback works only before the first token is sent |

## 7. Practice questions

<details><summary>Why use a circuit breaker if you already have timeouts?</summary>

A timeout limits the damage of one request. A breaker remembers past failures,
so later requests skip the wait and the failing provider gets room to recover.
</details>

<details><summary>Why allow only one request in HALF_OPEN?</summary>

We don't know yet whether the provider is healthy. One request tests it cheaply;
sending all traffic could knock it down again and hurt every user.
</details>

<details><summary>Is the lock in the breaker necessary in async code?</summary>

Not strictly with one event loop: code only switches tasks at `await`, and there
is none inside the breaker methods. It keeps the class safe if threads use it,
and it is held too briefly to matter. It does nothing across processes.
</details>

<details><summary>How would you run this on 10 servers?</summary>

The request path is stateless, so put instances behind a load balancer. Breaker
state can stay local: each server learns on its own after a few failures. Rate
limits must be shared, because 10 separate limits would allow 10 times the traffic.
</details>

<details><summary>How should the gateway choose between providers?</summary>

Fixed order is simple and predictable. Alternatives are lowest cost, lowest recent
latency, weighted split, or routing by task difficulty. Each needs measurements,
which is a reason to build logging first.
</details>

<details><summary>Why is streaming harder to fail over?</summary>

Once tokens have reached the user you cannot take them back, and a second model
would not continue the same sentence. You can switch only before the first token.
</details>

Try answering these yourself:
1. What happens if both providers hang at the same time?
2. Should a 429 open the breaker? Argue both sides.
3. Where would you add retries, and how would you prevent a retry storm?
4. Redis holds the breaker state and goes down. Do you block or allow requests?

## 8. Hands-on experiments

1. **See fallback:** put a wrong `GROQ_API_KEY` in `.env`, keep a valid Gemini key,
   restart, and send the README's curl request. The header should say `gemini`.
2. **See the breaker open:** break both keys and send four requests. The first three
   list upstream errors; the fourth should say `breaker_open`.
3. **See why timeouts matter:** set `GROQ_BASE_URL=http://10.255.255.1`, an address
   that normally never answers. Time four requests with `curl -w '%{time_total}\n'`.
   The first three are slow (5 second connect timeout), then the breaker makes the
   fourth fast.
4. **Fix a real weakness:** write a failing test for the "slow request closes the
   breaker" row in section 6, then fix it.
