# Stage 8: Docker, deployment and the whole system

## 1. Your 30-second pitch for this stage

> The gateway ships as a small Docker image that runs as a non-root user on a
> read-only filesystem. Compose starts it with Redis. Deploys don't drop requests:
> I stopped it with 20 requests in progress and all 20 finished. Every push runs
> the tests on two Python versions against a real Redis, then starts the full stack.

## 2. Concepts

### Images, containers and layers
An **image** is a packaged filesystem; a **container** is a running copy of it.
Each Dockerfile step is a cached **layer**. Dependencies are installed before the
code is copied, so changing code reuses the slow layer.

A container is not a virtual machine: it shares the host's kernel, which is why it
starts in moments but isolates less.

### Secrets
Never copy `.env` into an image: anyone who has the image can read it, even if a
later step deletes the file, because earlier layers remain. `.dockerignore` here
lists what is *allowed*, so a new secret file can't slip in. Secrets arrive as
environment variables when the container starts.

### Least privilege
Non-root user, read-only filesystem, no extra Linux capabilities, Redis unreachable
from outside. None of these stops a break-in; they limit what an attacker gains.

### Liveness and readiness

| | Question | If it fails |
|---|---|---|
| `/health` | Is the process alive? | Restart it |
| `/ready` | Should it get traffic? | Stop sending requests, don't restart |

**Trap:** don't fail readiness because a *shared* dependency is down. If Redis
fails, every instance would leave the load balancer at once, turning a small problem
into a full outage. We report Redis but stay ready, because we can still answer.

### Graceful shutdown
1. Docker sends **SIGTERM**.
2. The server stops accepting connections, and finishes requests in progress.
3. Background tasks stop and queued events are saved.
4. If it takes too long, Docker sends **SIGKILL**, which can't be handled.

Step 4 must allow more time than step 2: ours are 45 and 35 seconds. Honest limit:
two providers timing out one after the other can take 60 seconds, so such a request
would be cut off.

### Zero-downtime deploys
- **Rolling:** replace instances one at a time.
- **Blue/green:** start a full new set, then switch all traffic.
- **Canary:** send 1% to the new version and watch the metrics first.

All need graceful shutdown, readiness checks, and database changes that work with
both the old and new code. Our Stage 5 `cache` column was added that way.

### Continuous integration
Every push runs the tests on a clean machine. This catches "works on my machine":
while building this stage we found that a pinned numpy version didn't support
Python 3.11, although the README promised it.

### Abuse limits
- **Body size:** the framework reads the body *before* checking the key, so without
  a limit anyone could exhaust the memory.
- **Wrong keys:** slowed per address and then not logged, so a flood can't fill the
  disk. Valid keys always work, because an office can share one address.
- **Retention:** data older than 30 days is deleted. Storage that only grows is an
  outage with a date you don't know yet.

## 3. Test against the real thing

Seven stages were tested only with fake providers. The first real calls showed:
- Groq worked at once, including tool calls.
- Google's `gemini-3.8-flash` returned a 503, then hung until our 30-second timeout.
  Our fakes had always answered politely.

The key and model name were valid, and a direct call without our gateway hung too.

**Lesson:** providers really do fail, which is why this project exists. Also, 30
seconds is far too long to wait when a fallback is available. The better design is
a **deadline** for the whole request, shared by all attempts.

## 4. The whole system

```
client
  |  POST /v1/chat/completions
  v
[body limit] -> [event + trace] -> [API key] -> [rate limit: Redis]
                      |                               |
                      |                       [semantic cache] -- hit --> answer
                      |                               | miss
                      |                  [breaker] -> Groq
                      |                  [breaker] -> Gemini (fallback)
                      v
        bounded queue -> SQLite -> dashboard
                               \-> anomaly checks -> alerts
```

**What fails, and what happens:**

| Failure | Result |
|---|---|
| One provider down | Fallback; the breaker then skips it |
| Both providers down | 503 with reasons; cached answers still work |
| Redis down | No rate limits, everything else works |
| Embedding process crashes | Cache skipped, then recovers |
| SQLite slow or broken | Events are dropped and counted; users don't notice |
| Gateway crashes | Down until restarted; the last few events are lost |

Notice the pattern: every optional part can fail without failing the request.

## 5. Mock interview: "Design an LLM gateway"

Give yourself 35 minutes and talk out loud.

1. **Clarify (3 min).** Who calls it? How many requests per second? Is streaming
   needed? What may never happen: lost requests, wrong answers, leaked data?
2. **Estimate (3 min).** 100 requests per second at 2 seconds each means 200 in
   progress at once (Little's law). At 1,000 tokens each: 100,000 tokens per second.
   The provider's quota is the bottleneck, not your CPU.
3. **Draw it (7 min).** The diagram above, simplest path first.
4. **Go deep on two parts (15 min).** Pick what you know best: circuit breaker,
   atomic rate limiting, or measuring the semantic cache.
5. **Break it (5 min).** Walk through the failure table.
6. **Scale it (2 min).** Next section.

### What changes at 100 times the traffic?

| Now | Then |
|---|---|
| One process | Many stateless instances behind a load balancer |
| SQLite | Queue such as Kafka, then ClickHouse or Postgres |
| Breaker per process | Still fine: each instance learns within seconds |
| Cache per process | Shared vector store |
| Request limits | Token budgets per client |
| No streaming | Server-sent events, fallback before the first token only |

### Your three strongest stories
1. **Measuring instead of guessing** (Stage 5): no similarity cutoff was safe, so
   rules were added and checked on a holdout set.
2. **A crash with no message** (Stage 5): conflicting threading libraries, a fix that
   only seemed to work, then process isolation.
3. **Bugs that tests missed** (Stages 4 and 6): two processes starting together, and
   a chart that looked right but wasn't.

Interviewers will ask what *you* did. Before using a story, redo that part yourself:
read the code, break it, and fix it, so you can answer any follow-up. Say openly that
you built this with an AI assistant; being able to explain every decision is what
counts.

## 6. Practice questions

<details><summary>Why is SQLite acceptable here, and when isn't it?</summary>

One machine, one writer in the background, and data we can afford to lose. It stops
fitting when several machines write, or when losing the disk is unacceptable.
</details>

<details><summary>You deploy a new version and errors rise. What do you do?</summary>

Roll back first, investigate second. Then compare errors before and after, open
traces of failed requests, and add a test for the cause.
</details>

<details><summary>How do you change a database column with no downtime?</summary>

Expand and contract: add the new column, write to both, copy old data, switch reads,
then remove the old column in a later release.
</details>

Try these yourself:
1. How would you roll out a stricter rate limit safely?
2. Where would you put a total deadline, and how would you split it across providers?
3. What is the first thing you would fix before real customers use this? Why?

## 7. Hands-on experiments

1. **Watch a graceful stop:** send a slow request, run `docker compose stop gateway`
   in another terminal, and check that the answer still arrives.
2. **Break it on purpose:** set `stop_grace_period: 1s` and repeat.
3. **Look inside:** `docker compose exec gateway id`, then try to create a file in
   `/srv/app`.
4. **Best next project step:** add the total deadline from section 3. It is a small
   change with a real design decision in it.
