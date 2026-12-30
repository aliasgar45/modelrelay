# Stage 4: async event logging

## 1. Your 30-second pitch

> Every gateway request produces a usage event: client, model, provider, status,
> latency and tokens. Requests put events in a bounded in-memory queue, and a
> background worker writes them to SQLite in batches, so logging never slows
> users down. If the queue fills up I drop events and count them, because losing
> an analytics row is better than failing a request. On shutdown the queue is
> flushed.

## 2. How it flows

```
request -> middleware -> auth -> rate limit -> provider -> response
               |                                              |
               +---- event filled in along the way -----------+
                                    |
                       bounded queue (never waits)
                                    |
                      one worker -> batch -> SQLite
```

**Code:** `app/event_log.py`

## 3. Concepts

### Producer/consumer
Requests **produce** events; the worker **consumes** them. The queue between them
means each side runs at its own speed. Kafka, SQS and Celery use the same idea
across machines.

### Backpressure
If events arrive faster than they can be saved, you must choose:

| Option | Cost |
|---|---|
| Unlimited queue | Memory grows until the process crashes |
| Make requests wait | Users feel a slow disk |
| **Drop new events** (used here) | Missing analytics |
| Drop oldest events | Missing analytics, but recent data survives |
| Sample, such as 1 in 10 | Numbers become estimates |
| Add consumers | More cost, and SQLite allows one writer at a time |

There is no free option. A queue handles short spikes; it cannot fix a consumer
that is *always* too slow.

### Batching
Each transaction has a fixed cost, so 100 rows in one transaction is far cheaper
than 100 transactions. The worker takes one event, then whatever else is waiting.
Quiet times give batches of 1 with no delay; busy times give bigger batches.

### Don't block the event loop
`sqlite3` is blocking. Calling it directly in async code would freeze *every*
request in the process. `asyncio.to_thread` moves it to a thread.

### Delivery guarantees
- **At most once** (used here): events may be lost, never duplicated.
- **At least once:** never lost, may repeat, so consumers must be idempotent.
- **Exactly once:** usually at-least-once delivery plus removing duplicates by ID.

A crash loses whatever is in the queue. That is fine for analytics and wrong for
billing, which needs a durable queue such as Kafka or Redis Streams.

### Graceful shutdown
Stop taking requests, flush the queue, then exit. The flush has a 5-second limit,
because deploy tools forcibly kill processes that take too long.

### Middleware
401, 422 and 429 responses never reach the route function. Middleware wraps
everything, so it sees them all. It is the usual place for **cross-cutting
concerns** such as logging, tracing and metrics.

### Request IDs
Every chat response has `X-Request-ID`. When a user reports a problem, that ID
finds the exact row. Passing it between services is the start of
**distributed tracing**.

### SQLite and WAL
Write-ahead logging lets readers continue during a write, which the Stage 6
dashboard needs. SQLite still allows only one writer at a time, and the file
lives on one machine. Many servers would need Postgres or ClickHouse.

## 4. AI-specific

- **Tokens are the cost unit.** Providers return them in `usage`. Input and output
  tokens usually have different prices, so store them separately.
- **Privacy:** prompts often contain personal data. We store none. Teams that need
  prompts for evaluation usually add consent, redaction, access control and expiry.
- **What this data unlocks:** cost per client, model comparison, token budgets,
  choosing a provider by latency.

## 5. Weaknesses and improvements

| Weakness | Improvement |
|---|---|
| A crash loses queued events | Durable queue |
| A failed batch is dropped, not retried | Retry with backoff, then a dead-letter file |
| The table grows forever | Delete or archive old rows |
| Drops appear only in the server log | Expose a metric and alert on it |
| Latency of each failed attempt is unknown | Per-attempt timing in Stage 6 |

## 6. Practice questions

<details><summary>Why not write to the database inside the request?</summary>

It adds the database's latency to every request and ties their availability
together: a locked or broken database would slow or fail user traffic.
</details>

<details><summary>Why not start a new background task per event?</summary>

It removes the wait but has no limit, so a slow database piles up tasks. It also
loses batching. A bounded queue with one worker controls both.
</details>

<details><summary>How do you size the queue?</summary>

Longest stall to survive x event rate. At 100 events per second, 10,000 slots
cover about 100 seconds. Then check the memory: 10,000 small events is only a few
megabytes.
</details>

<details><summary>Billing now wants to use these events. What changes?</summary>

Losing data becomes unacceptable. Write to a durable queue or log before
confirming, deliver at least once, and use request_id to ignore duplicates.
</details>

Try these yourself:
1. The average latency looks fine but users complain. What should you measure?
2. Why does the worker catch every exception?
3. What could go wrong if we accepted request IDs from callers?

## 7. Hands-on experiments

Send a few requests first, then:

```bash
# Latest requests
sqlite3 -header -column data/events.db \
  "SELECT created_at, client, model, provider, status_code, latency_ms, total_tokens
   FROM request_events ORDER BY created_at DESC LIMIT 10"

# Usage per client
sqlite3 -header -column data/events.db \
  "SELECT client, count(*) AS requests, sum(total_tokens) AS tokens,
          round(avg(latency_ms)) AS avg_ms
   FROM request_events GROUP BY client"
```

1. **Trace one request:** copy `X-Request-ID` from a response and find its row.
2. **See fallback in the data:** use a wrong Groq key, send a request, and look at
   `failed_attempts`.
3. **Overflow it:** set `EVENT_QUEUE_SIZE=1`, add `time.sleep(1)` to `_write`, send
   several requests quickly, and find the "Dropped" warning. Undo it afterwards.
4. **Write a query:** find the slowest 5% of successful requests.

## 8. Bug story from this stage

All the tests passed, but starting two real gateway processes together crashed one
with `database is locked`. Both were switching a brand-new SQLite file to WAL mode,
and SQLite does not wait for the lock during that switch. The fix retries for up to
5 seconds, and a new test starts several connections at once.

**Lesson:** tests that run one instance cannot find bugs between instances. Startup
is also a time when many processes do the same thing at once, especially on deploy.
