"""
Measure the delay the gateway adds, and whether requests survive an outage.

Run: python -m benchmarks.gateway      (about a minute, needs Redis)

It starts a fake provider and a real gateway as separate processes, then sends
the same request directly to the provider and through the gateway. The
difference is the gateway's cost: auth, rate limiting, event logging and
proxying. Set BENCH_REDIS_URL to use a Redis other than localhost:6379.

These are local numbers. There is no real network, and everything shares one
computer, so quote them as a local benchmark and not as production latency.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parent.parent
PROVIDER = "http://127.0.0.1:8901"
GATEWAY = "http://127.0.0.1:8902"
DIRECT_URL = f"{PROVIDER}/groq/chat/completions"
GATEWAY_URL = f"{GATEWAY}/v1/chat/completions"
REQUEST = {
    "json": {"model": "fast", "messages": [{"role": "user", "content": "Explain circuit breakers."}]},
    "headers": {"Authorization": "Bearer bench-key"},
}
RUNS = 3


def percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


async def send(client: httpx.AsyncClient, url: str) -> tuple[float, httpx.Response]:
    start = time.perf_counter()
    response = await client.post(url, **REQUEST)
    return (time.perf_counter() - start) * 1000, response


async def send_many(client, url: str, total: int, concurrency: int):
    results = []
    remaining = iter(range(total))

    async def worker():
        for _ in remaining:
            results.append(await send(client, url))

    await asyncio.gather(*(worker() for _ in range(concurrency)))
    return results


def times(results) -> list[float]:
    failed = [r.status_code for _, r in results if r.status_code != 200]
    if failed:
        raise RuntimeError(f"{len(failed)} requests failed, for example with {failed[0]}")
    return [ms for ms, _ in results]


async def one_at_a_time(client) -> None:
    print("\nOne request at a time: added ms")
    await client.post(f"{PROVIDER}/control")
    for run in range(1, RUNS + 1):
        direct, gateway = [], []
        for i in range(1000):
            # Alternate the order so neither side always benefits from going second.
            for url in (DIRECT_URL, GATEWAY_URL) if i % 2 else (GATEWAY_URL, DIRECT_URL):
                (direct if url == DIRECT_URL else gateway).append(await send(client, url))
        added = [g - d for g, d in zip(times(gateway), times(direct))]
        print(f"  run {run}: median {percentile(added, 0.5):5.1f}   p95 {percentile(added, 0.95):5.1f}")


async def under_load(client) -> None:
    print("\n20 at once, provider takes 200 ms: added ms")
    await client.post(f"{PROVIDER}/control", params={"delay": 0.2})
    for run in range(1, RUNS + 1):
        direct = times(await send_many(client, DIRECT_URL, 600, 20))
        gateway = times(await send_many(client, GATEWAY_URL, 600, 20))
        median, p95 = (percentile(gateway, p) - percentile(direct, p) for p in (0.5, 0.95))
        print(f"  run {run}: median {median:5.1f}   p95 {p95:5.1f}")


async def outage(client) -> None:
    print("\nGroq starts failing part-way through 1,000 requests")
    await client.post(f"{PROVIDER}/control", params={"delay": 0.2})
    load = asyncio.create_task(send_many(client, GATEWAY_URL, 1000, 20))
    await asyncio.sleep(3)
    await client.post(f"{PROVIDER}/control", params={"delay": 0.2, "groq_up": False})
    results = await load
    succeeded = [r for _, r in results if r.status_code == 200]
    answered_by = Counter(r.headers["X-ModelRelay-Provider"] for r in succeeded)
    print(f"  {len(succeeded)} of {len(results)} succeeded, answered by {dict(answered_by)}")


def start(module: str, port: int, cwd: str, *extra: str, **env: str) -> subprocess.Popen:
    command = [sys.executable, "-m", "uvicorn", module, "--port", str(port), *extra]
    return subprocess.Popen(
        [*command, "--log-level", "warning"],
        cwd=cwd,  # not the repo, so your real .env and API keys are never read
        env={**os.environ, "PYTHONPATH": str(REPO), **env},
    )


async def wait_until_ready(client) -> None:
    for _ in range(60):
        try:
            ready = (await client.get(f"{GATEWAY}/ready")).json()
            await client.post(f"{PROVIDER}/control")
        except httpx.TransportError:
            await asyncio.sleep(0.25)
            continue
        if ready["redis"] != "ok":
            # Without Redis the rate limiter is skipped, which would flatter the result.
            raise SystemExit("Redis is not reachable. Start it, or set BENCH_REDIS_URL.")
        return
    raise SystemExit("The gateway did not start. Are ports 8901 and 8902 free?")


async def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        processes = [start("benchmarks.fake_provider:app", 8901, folder)]
        processes.append(
            start(
                "app.main:create_app",
                8902,
                folder,
                "--factory",
                GROQ_API_KEY="fake",
                GEMINI_API_KEY="fake",
                GROQ_BASE_URL=f"{PROVIDER}/groq",
                GEMINI_BASE_URL=f"{PROVIDER}/gemini",
                GATEWAY_API_KEYS=json.dumps({"bench-key": "benchmark"}),
                REDIS_URL=os.environ.get("BENCH_REDIS_URL", "redis://localhost:6379/14"),
                RATE_LIMIT_CAPACITY="1000000",
                RATE_LIMIT_REFILL_PER_MINUTE="1000000",
                EVENT_DB_PATH=str(Path(folder) / "events.db"),
            )
        )
        try:
            async with httpx.AsyncClient(timeout=20) as client:
                await wait_until_ready(client)
                # Warm up connections and code paths before measuring.
                await send_many(client, DIRECT_URL, 300, 5)
                await send_many(client, GATEWAY_URL, 300, 5)
                await one_at_a_time(client)
                await under_load(client)
                await outage(client)
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                process.wait()


if __name__ == "__main__":
    asyncio.run(main())
