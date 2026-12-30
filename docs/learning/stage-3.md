# Stage 3: rate limiting and API keys

Same method as before: read a section, find the code, then answer the questions
at the end out loud.

## 1. Your 30-second pitch

> I added per-client rate limiting with a token bucket in Redis. Each gateway
> key maps to a client, and each client has a bucket that allows short bursts
> but caps the long-run rate. The check runs as a Lua script, so it is atomic
> even with many gateway processes. If Redis is down we fail open, because a
> broken limiter shouldn't cause an outage. I tested it with 50 simultaneous
> requests against a real Redis.

## 2. Request order

```
request -> valid key? -> token available? -> known model? -> provider
              | no            | no               | no
             401             429                404
```

Cheap checks come first, so rejected traffic never costs a provider call.
**Code:** `app/dependencies.py`

## 3. Concepts

### Authentication, authorization, rate limiting
- **Authentication:** who are you? The gateway key answers this.
- **Authorization:** what may you do? For example, which models. Not built yet.
- **Rate limiting:** how much may you do? It needs an identity first. Limiting by
  IP address is weaker: an office shares one IP, and attackers use many.

### Token bucket
Capacity 10, refill 30 per minute:
- A quiet client can send 10 at once (the **burst**).
- After that it gets one request every 2 seconds (the **sustained rate**).
- Most it can send in the first minute: 10 + 30 = **40**, not 30. Interviewers
  like this detail.

**Lazy refill:** nothing runs in the background. Each check calculates
`elapsed time x refill rate`. Only two numbers are stored per client.

| Algorithm | Memory | Weakness |
|---|---|---|
| Fixed window counter | 1 number | Up to double the limit across a boundary |
| Sliding window log | One entry per request | Expensive at high volume |
| Sliding window counter | 2 numbers | Approximate |
| Token bucket | 2 numbers | Allows bursts, which may not be wanted |
| Leaky bucket (queue) | A queue | Smooth output, but adds waiting time |

### Race conditions and atomicity
Without protection, with one token left:

```
request A: read tokens -> 1
request B: read tokens -> 1
request A: 1 is enough, write 0, allow
request B: 1 is enough, write 0, allow     <- two requests, one token
```

This is a **check-then-act** race. Redis runs a Lua script as one uninterrupted
step, so B always sees A's write. A Python lock would only protect one process.

### Shared state
With 4 workers and in-memory limits of 30 per minute, one client could get
4 x 30 = **120**. Redis gives all workers one shared bucket. The cost is a network
call per request and a new thing that can fail.

### Fail open or fail closed
- **Fail open** (used here): Redis is down, so allow requests. Good availability,
  no limits for a while.
- **Fail closed:** reject requests. Right when the limit protects security or
  money, such as login attempts.

Authentication does not use Redis, so it still works. The Redis timeout is 0.25
seconds, so a hung Redis adds only a small delay to each request.

### Clocks
Servers' clocks disagree slightly (**clock skew**). The script uses Redis's clock,
so there is one source of time.

### Good 429 responses
`Retry-After` tells clients exactly when to return, so they don't guess and
retry too early. `X-RateLimit-Remaining` lets them slow down before being blocked.

### Security details
- **Constant-time comparison:** `==` can stop at the first different character,
  which leaks timing information. `hmac.compare_digest` does not.
- **Key separation:** callers never see the provider keys, and their gateway key is
  never sent to a provider.
- **Key rotation:** two keys can map to one client, so you add the new key, move
  the client over, then remove the old one.

## 4. AI-specific: requests are a poor unit

"Hi" and a 100-page document both count as one request, but their costs differ
hugely. LLM providers usually limit both **requests per minute** and **tokens per
minute**. Token limits are harder because the output length is unknown beforehand.
A common solution is to reserve an estimate, then correct it with the real usage.

## 5. Weaknesses and improvements

| Weakness | Improvement |
|---|---|
| Counts requests, not LLM tokens | Token budget, once Stage 4 records usage |
| Keys are plain text in `.env` | Store hashes in a database |
| Same limit for every client | Per-client plans |
| Wrong keys are not limited | Limit failed attempts by IP |
| While Redis hangs, every request waits 0.25 s | Reuse the Stage 2 circuit breaker around Redis |
| Fail open means no limit at all | Fall back to a rough in-memory limit |

## 6. Practice questions

<details><summary>Design a rate limiter for 10 servers. Where do you start?</summary>

Clarify what is limited (user, IP, key), the rate, and whether bursts are allowed.
Choose token bucket, keep state in Redis, make the check atomic with Lua, return
429 with Retry-After, and decide what happens when Redis fails.
</details>

<details><summary>Why not use Redis INCR with EXPIRE?</summary>

That is a fixed window: simple and often good enough. But a client can send the
full limit just before the window resets and again just after, so double the rate
in a short time.
</details>

<details><summary>What if one Redis cannot handle the load?</summary>

Buckets are independent, so shard them by client with Redis Cluster. Each script
touches one key, so it works there. One extremely busy client is still a hot key;
give each server a small batch of tokens in advance, trading some accuracy.
</details>

<details><summary>Client gets a 429: what should it do?</summary>

Wait for Retry-After, then retry with a little jitter and a maximum number of
attempts. Otherwise many clients return at the same moment.
</details>

Try these yourself:
1. A provider returns 429 to the gateway. How is that different from *our* 429?
2. When would you choose fail closed for this gateway?
3. Should a request that ends in a 503 get its token back?

## 7. Hands-on experiments

1. **Burst:** send 12 quick requests. About 10 pass, then you get 429.
2. **Look inside:** `docker exec modelrelay-redis redis-cli hgetall ratelimit:my-app`
   (replace `my-app` with your client name). Run it again after more requests.
3. **Fail open:** `docker stop modelrelay-redis`, send requests, read the server
   log, then `docker start modelrelay-redis`.
4. **Break it on purpose:** rewrite `check` as separate Redis reads and writes in
   Python, then run `pytest tests/test_rate_limiter.py`. The concurrency test should
   fail. Undo it afterwards.
