# Stage 6: tracing and dashboard

## 1. Your 30-second pitch

> I added tracing and a dashboard. Each request is split into timed spans: rate
> limit, cache lookup and every provider attempt. So I can see *why* a request was
> slow, for example five seconds waiting for Groq to time out before Gemini
> answered. The dashboard shows p50, p95 and p99 latency, error rates, tokens per
> client and provider failures, behind a separate admin key.

## 2. How it works

```
request -> with event.span("provider:groq") -> background queue -> SQLite
                                                                     |
        browser <- /dashboard/api/summary <- read-only queries <-----+
```

**Code:** `Span` in `app/event_log.py`, `app/metrics.py`, `app/routes/dashboard.py`,
`app/static/dashboard.html`

## 3. Concepts

### Logs, metrics and traces
The three "pillars of observability":

| | Answers | Example here |
|---|---|---|
| Metrics | Is something wrong? | Error rate jumped to 12% |
| Traces | Where is it wrong? | 5 s inside the Groq span |
| Logs | What exactly happened? | `timeout`, request ID, client |

Work in that order: a metric alerts you, a trace locates it, a log explains it.

### Why averages mislead
95 requests take 100 ms and 5 take 10 s. The average is 595 ms, a time nobody had.
- **p50** (median): the typical request.
- **p95 / p99:** the slow tail. These are often your most active users, because
  someone making 100 requests will probably hit the p99.

### You cannot average percentiles
Server A has a p95 of 200 ms and server B 400 ms. The overall p95 is **not** 300 ms.
It depends on how much traffic each has and the shape of each distribution. You
need the raw values, or **histograms**, which count requests per latency range and
can be added together. Prometheus works that way.

### Choose what goes into a number
Rejected requests finish in about 1 ms. Including them would make latency look
*better* during a flood of 429s. So latency covers successful requests only, and
caller mistakes (4xx) are counted apart from our failures (5xx).

### Spans and OpenTelemetry
Ours are deliberately simple. The industry standard adds:

| Here | OpenTelemetry |
|---|---|
| `request_id` | Trace ID, sent between services in a `traceparent` header |
| Flat list of spans | Tree: each span has a parent |
| `status`, `detail` | Status and attributes |
| Our queue and SQLite | Exporter to Jaeger, Tempo, Datadog and others |
| Every request kept | **Sampling**, such as 1% plus all errors |

### RED and SLOs
- **RED** for request-driven services: Rate, Errors, Duration. Our top row is RED.
- **SLO:** a target such as "99% of requests succeed each month". The 1% you may
  fail is the **error budget**: spend it on releases, stop when it runs out.

### AI-specific observability
Teams also track tokens and cost per client, time to first token, cache hit rate,
fallback rate, and answer **quality** (user ratings or scored samples). An LLM can
return 200 quickly and still be wrong, which RED cannot see.

### Dashboard security
- **Separate admin key:** least privilege. A client's key can't see other clients.
- **XSS:** callers choose the model name, and it appears on an admin's screen. The
  page inserts text only, never HTML, and a Content Security Policy blocks any
  script that isn't ours. Two layers are called **defence in depth**.
- **Read-only connection:** a dashboard bug can't damage the log.

## 4. Bug stories from this stage

1. **Wrong numbers that looked right.** Failure reasons were split into odd groups.
   `GROUP BY provider` used the table's column (who *answered*) rather than the
   query's own name (who *failed*). Tests passed; looking at the page showed it.
   **Lesson:** look at real output, and avoid reusing column names.
2. **A slow query that a small database hid.** With 200,000 rows, the one-hour view
   took about 400 ms because it read every span ever saved. Starting from recent
   events and storing each request's spans together cut it to 26 ms.
   **Lesson:** test with realistic amounts of data.

## 5. Weaknesses and improvements

| Weakness | Improvement |
|---|---|
| The 7-day view took about 5 s for 200,000 requests | **Rollups:** store per-minute summaries and read those |
| Data grows forever | Delete raw rows after 30 days, keep rollups |
| Every request is traced | Sampling |
| You must look at the page to notice a problem | Alerts: Stage 7 |
| One shared admin key | Real accounts and single sign-on |

## 6. Practice questions

<details><summary>Users say it's slow, but average latency is fine. What do you do?</summary>

Look at p95 and p99, then split by client, model and provider to find the group
affected. Open traces of slow requests and see which span takes the time.
</details>

<details><summary>How would you store metrics at very large scale?</summary>

Aggregate before storing: counters and histograms per minute, in a time-series
database. Keep raw traces only for a sample and for errors. Avoid labels with
endless values, such as request ID, because each creates a new series
(**high cardinality**).
</details>

<details><summary>What is the difference between p99 and maximum?</summary>

The maximum is one request, often a fluke. p99 describes the slowest 1% as a group,
so it is steadier. With fewer than 100 requests, p99 *is* the maximum.
</details>

<details><summary>Which alerts would you set?</summary>

Alert on what users feel: error rate and p95 above target for several minutes. Not
on causes such as high CPU, which may not hurt anyone and lead to alert fatigue.
</details>

Try these yourself:
1. The fallback rate doubled but the error rate didn't change. Is it a problem?
2. How would you choose which traces to keep if you could store only 1%?
3. Which chart would you look at first after a deploy?

## 7. Hands-on experiments

1. **See a fallback:** set `GROQ_BASE_URL=http://10.255.255.1`, restart, send a
   request, and open its timeline.
2. **Watch the breaker save time:** send four more. The first ones wait for Groq;
   later ones show it as `skipped: breaker_open` and finish much faster.
3. **See the average mislead:** compare it with p95 for the same data:
   ```bash
   sqlite3 data/events.db "SELECT avg(latency_ms) FROM request_events WHERE status_code < 400"
   ```
4. **Attack your own dashboard:** send a request with the model name
   `<img src=x onerror=alert(1)>` and check that it appears as plain text.
