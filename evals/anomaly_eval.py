"""
Measure the anomaly detector on simulated traffic with known problems.

Run: python -m evals.anomaly_eval

Each run simulates three days of 5-minute windows: a daily busy and quiet cycle,
random noise, a client with a large daily job, and a bad hour on day two. The
detector runs from day two, leaving its own alerts out of the history as the
gateway does, and day three is scored. Problems of random size are injected there, so we know which
alerts are right.

  caught       = problems with at least one alert while they lasted
  false alarms = separate alerts per day with no problem behind them

The threshold is chosen on the tuning runs. The holdout runs use different
random traffic and only check that choice.
"""

from __future__ import annotations

import math
import os
import random
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from itertools import repeat
from statistics import fmean, stdev

from app.anomaly import HISTORY_WINDOWS as DAY
from app.anomaly import SIGNALS, THRESHOLD, Verdict, Window, judge

INCIDENT_WINDOWS = 4  # 20 minutes


def simulate(seed: int):
    """Return ({signal: windows}, {signal: set of windows with a problem})."""
    rng = random.Random(seed)
    series = {name: [] for name in SIGNALS}
    series["client_tokens (daily job)"] = []
    # One problem per signal on day three, at a random time and size.
    slots = rng.sample(range(2 * DAY + 5, 3 * DAY - 10, 12), 4)
    incidents = {n: set(range(s, s + INCIDENT_WINDOWS)) for n, s in zip(SIGNALS, slots)}
    size = {
        "error_rate": rng.uniform(0.15, 0.60),
        "fallback_rate": rng.uniform(0.30, 1.00),
        "p95_latency_ms": rng.uniform(2, 6),  # times slower
        "client_tokens": rng.uniform(30_000, 150_000),  # extra, from a runaway script
    }
    bad_hour = set(range(DAY + 100, DAY + 112))

    for t in range(3 * DAY):
        busy = 0.55 - 0.45 * math.cos(2 * math.pi * t / DAY)  # 0.1 at night, 1.0 at peak
        n = max(0, round(rng.gauss(120 * busy, 4 + 15 * busy)))

        def problem(name):
            return t in incidents[name] or t in bad_hour

        errors = size["error_rate"] if problem("error_rate") else 0.01
        failed = sum(rng.random() < errors for _ in range(n))
        series["error_rate"].append(Window(failed / n if n else 0, n))

        fallback = size["fallback_rate"] if problem("fallback_rate") else 0.03
        fell_back = sum(rng.random() < fallback for _ in range(n))
        series["fallback_rate"].append(Window(fell_back / n if n else 0, n))

        slow = size["p95_latency_ms"] if problem("p95_latency_ms") else 1
        times = sorted(slow * rng.lognormvariate(6.2, 0.45) for _ in range(n))
        p95 = times[math.ceil(0.95 * n) - 1] if n else 0
        series["p95_latency_ms"].append(Window(p95, n))

        extra = size["client_tokens"] if problem("client_tokens") else 0
        tokens = extra + sum(rng.lognormvariate(6, 0.7) for _ in range(n // 3))
        series["client_tokens"].append(Window(tokens, n))
        job = 60_000 * rng.uniform(0.9, 1.1) if t % DAY in (30, 31) else 0
        series["client_tokens (daily job)"].append(Window(job, 0))
    return series, incidents


def judge_with_mean(signal, current, history, threshold) -> Verdict:
    """The textbook version, for comparison: mean and standard deviation."""
    past = [w.value for w in history if w.samples >= signal.min_samples]
    if current.samples < signal.min_samples or len(past) < 12:
        return Verdict("unknown")
    increase = current.value - fmean(past)
    unusual = increase >= signal.min_increase and increase > threshold * stdev(past)
    return Verdict("abnormal" if unusual else "normal")


def score(seed: int, threshold: float, method) -> tuple[Counter, Counter]:
    caught, false_alarms = Counter(), Counter()
    series, incidents = simulate(seed)
    for name, windows in series.items():
        signal = SIGNALS[name.split(" ")[0]]
        alerts = set()
        for t in range(DAY, 3 * DAY):
            history = [windows[i] for i in range(t - DAY, t) if i not in alerts]
            if method(signal, windows[t], history, threshold).status == "abnormal":
                alerts.add(t)
        alerts = {t for t in alerts if t >= 2 * DAY}
        truth = incidents.get(name, set())
        caught[name] += bool(alerts & truth)
        wrong = alerts - truth
        # Neighbouring windows are one alert, not several.
        false_alarms[name] += sum(t - 1 not in wrong for t in wrong)
    return caught, false_alarms


def measure(pool, seeds, threshold: float, method=judge) -> tuple[Counter, Counter]:
    caught, false_alarms = Counter(), Counter()
    for c, f in pool.map(score, seeds, repeat(threshold), repeat(method)):
        caught.update(c)
        false_alarms.update(f)
    return caught, false_alarms


def main(pool: ProcessPoolExecutor) -> None:
    tuning, holdout = range(24), range(2000, 2024)
    total = len(tuning) * len(SIGNALS)

    print("TUNING              median + MAD              mean + standard deviation")
    print("threshold     caught  false alarms/day      caught  false alarms/day")
    for threshold in (2, 3, 4, 5, 6, 8):
        cells = []
        for method in (judge, judge_with_mean):
            caught, wrong = measure(pool, tuning, threshold, method)
            cells.append(f"{caught.total():>3}/{total}  {wrong.total() / len(tuning):>10.2f}")
        print(f"{threshold:>6}        {cells[0]}            {cells[1]}")

    caught, wrong = measure(pool, holdout, THRESHOLD)
    print(f"\nHOLDOUT at the chosen threshold, {THRESHOLD:g}")
    print(f"{'signal':<28}caught  false alarms/day")
    for name in [*SIGNALS, "client_tokens (daily job)"]:
        found = f"{caught[name]}/{len(holdout)}" if name in SIGNALS else "-"
        print(f"{name:<28}{found:>6}  {wrong[name] / len(holdout):>10.2f}")


if __name__ == "__main__":
    # Leave two cores free so the computer stays usable.
    with ProcessPoolExecutor(max(1, (os.cpu_count() or 4) - 2)) as workers:
        main(workers)
