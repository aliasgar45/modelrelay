"""
Anomaly detection: compare the last few minutes with what is usual here.

Every minute a background task looks at the last 5 minutes and at the 24 hours
before. `judge` decides whether a value is unusual; `check` reads the data and
opens or closes alerts.
"""

from __future__ import annotations

import asyncio
import logging
import math
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from statistics import median
from typing import Iterable

from app.metrics import percentile

logger = logging.getLogger(__name__)

WINDOW_SECONDS = 300
HISTORY_WINDOWS = 24 * 3600 // WINDOW_SECONDS
# With less history than this (one hour), "usual" isn't known yet.
MIN_HISTORY = 12
CHECK_EVERY_SECONDS = 60
# Alerts open at once but close slowly, so they don't flicker on and off.
CLOSE_AFTER_NORMAL_SECONDS = 300
# With no traffic we can't tell if the problem is fixed, so wait much longer.
CLOSE_AFTER_UNKNOWN_SECONDS = 3600

# How many "usual variations" away from usual counts as unusual. Chosen with
# `python -m evals.anomaly_eval`.
THRESHOLD = 6.0


@dataclass(frozen=True)
class Signal:
    min_increase: float  # smaller changes don't matter, however unusual
    min_spread: float  # stops tiny wobbles in very steady data from alerting
    min_samples: int = 20  # 1 failure in 2 requests is not a 50% outage
    relative_spread: float = 0.0  # the same, as a share of the usual value
    is_rate: bool = False
    # Used until there is enough history. None: stay silent until then.
    cold_start_limit: float | None = None
    # Must also be this many times the highest window in the history. For bursty
    # values, where a daily job is far from the median but still normal.
    record_factor: float = 0.0


SIGNALS = {
    "error_rate": Signal(0.10, 0.02, is_rate=True, cold_start_limit=0.25),
    "fallback_rate": Signal(0.20, 0.03, is_rate=True, cold_start_limit=0.50),
    "p95_latency_ms": Signal(500, 50, relative_spread=0.15),
    "client_tokens": Signal(
        20_000, 1_000, min_samples=0, relative_spread=0.25, record_factor=1.25
    ),
}


@dataclass(frozen=True)
class Window:
    value: float
    samples: int


@dataclass(frozen=True)
class Verdict:
    status: str  # normal, abnormal, or unknown (not enough data to say)
    value: float | None = None
    usual: float | None = None


def judge(
    signal: Signal,
    current: Window | None,
    history: Iterable[Window],
    threshold: float = THRESHOLD,
) -> Verdict:
    """Decide whether the current window is unusually high."""
    if current is None or current.samples < signal.min_samples:
        return Verdict("unknown")
    value = current.value
    past = [w.value for w in history if w.samples >= signal.min_samples]

    if len(past) < MIN_HISTORY:
        if signal.cold_start_limit is None:
            return Verdict("unknown", value)
        return Verdict("abnormal" if value >= signal.cold_start_limit else "normal", value)

    # Median and MAD instead of mean and standard deviation: a bad hour
    # yesterday barely moves them, so it can't hide a problem today.
    usual = median(past)
    # 1.4826 scales MAD to match a standard deviation for bell-shaped data.
    spread = 1.4826 * median(abs(v - usual) for v in past)
    spread = max(spread, signal.min_spread, signal.relative_spread * usual)
    if signal.is_rate:
        # A rate from few requests is noisy by nature (binomial standard error).
        p = min(max(usual, 0.01), 0.99)
        spread = max(spread, math.sqrt(p * (1 - p) / current.samples))

    increase = value - usual
    abnormal = (
        increase >= signal.min_increase
        and increase / spread >= threshold
        and value >= signal.record_factor * max(past)
    )
    return Verdict("abnormal" if abnormal else "normal", value, usual)


# --- reading windows from the event log ---

# signal, subject -> {windows ago: Window}. The subject is a client name for
# per-client signals, otherwise "".
Series = dict[tuple[str, str], dict[int, Window]]


def read_series(db: sqlite3.Connection, now: int) -> Series:
    since = now - (HISTORY_WINDOWS + 1) * WINDOW_SECONDS
    limits = (_iso(since), _iso(now + 1))
    # 0 is the current window, 1 the one before, and so on.
    ago = f"({now} - CAST(strftime('%s', created_at) AS INTEGER)) / {WINDOW_SECONDS}"
    series: Series = defaultdict(dict)

    # Rejected requests (4xx) are the caller's doing, so they are left out.
    # A fallback means a provider failed or was skipped by its breaker. An
    # unmapped model is just configuration.
    for age, served, failed, tried, fell_back in db.execute(
        f"""SELECT {ago} AS age, count(*), sum(status_code >= 500),
                   sum(coalesce(cache, '') != 'hit'),
                   sum(failed_attempts != '[]' AND EXISTS (
                       SELECT 1 FROM json_each(failed_attempts)
                       WHERE json_extract(value, '$.reason') != 'unmapped_model'))
            FROM request_events
            WHERE created_at > ? AND created_at < ?
              AND (status_code < 400 OR status_code >= 500)
            GROUP BY age""",
        limits,
    ):
        series["error_rate", ""][age] = Window(failed / served, served)
        if tried:
            series["fallback_rate", ""][age] = Window(fell_back / tried, tried)

    for age, p95, samples in db.execute(
        f"""SELECT age, {percentile(95)}, max(n) FROM (
                SELECT age, value, count(*) OVER (PARTITION BY age) AS n,
                       row_number() OVER (PARTITION BY age ORDER BY value) AS rank
                FROM (SELECT {ago} AS age, latency_ms AS value FROM request_events
                      WHERE created_at > ? AND created_at < ? AND status_code < 400))
            GROUP BY age""",
        limits,
    ):
        series["p95_latency_ms", ""][age] = Window(p95, samples)

    for client, age, tokens, samples in db.execute(
        f"""SELECT client, {ago} AS age, coalesce(sum(total_tokens), 0), count(*)
            FROM request_events
            WHERE created_at > ? AND created_at < ? AND client IS NOT NULL
            GROUP BY client, age""",
        limits,
    ):
        series["client_tokens", client][age] = Window(tokens, samples)
    for (signal, _), windows in series.items():
        if signal == "client_tokens":
            # Quiet periods are real zeros, from the client's first request on.
            for age in range(max(windows)):
                windows.setdefault(age, Window(0, 0))
    return series


# --- alerts ---


def check(db_path: str, now: float | None = None) -> None:
    """Judge every signal and update alerts. Safe to run from several processes."""
    now = int(time.time() if now is None else now)
    with closing(sqlite3.connect(db_path)) as db:
        series = read_series(db, now)
        incidents = defaultdict(list)
        for signal, subject, opened, last_abnormal, closed in db.execute(
            """SELECT signal, subject, opened_at, last_abnormal_at, closed_at FROM alerts
               WHERE last_abnormal_at > ?""",
            (now - (HISTORY_WINDOWS + 2) * WINDOW_SECONDS,),
        ):
            end = now if closed is None else last_abnormal
            incidents[signal, subject].append((opened - WINDOW_SECONDS, end))
            series.setdefault((signal, subject), {})  # still judge open alerts

        for key, windows in series.items():
            # Don't learn from incidents, or a long outage would become "usual"
            # and its alert would close while things are still broken.
            history = [
                window
                for age, window in windows.items()
                if age > 0 and not _during_incident(age, now, incidents[key])
            ]
            _update_alert(db, *key, judge(SIGNALS[key[0]], windows.get(0), history), now)


def _during_incident(age: int, now: int, incidents: list[tuple[int, int]]) -> bool:
    end = now - age * WINDOW_SECONDS
    return any(start < end and end - WINDOW_SECONDS < stop for start, stop in incidents)


def _update_alert(
    db: sqlite3.Connection, signal: str, subject: str, verdict: Verdict, now: int
) -> None:
    name = f"{signal} ({subject})" if subject else signal
    with db:
        if verdict.status == "abnormal":
            # A unique index allows one open alert per signal and subject, so
            # only one process opens it.
            opened = db.execute(
                """INSERT OR IGNORE INTO alerts
                       (signal, subject, opened_at, last_abnormal_at, usual, peak)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (signal, subject, now, now, verdict.usual, verdict.value),
            ).rowcount
            if opened:
                logger.warning(
                    "ALERT opened: %s is %.4g, usually %s",
                    name,
                    verdict.value,
                    "unknown (new gateway)" if verdict.usual is None else f"{verdict.usual:.4g}",
                )
            else:
                db.execute(
                    """UPDATE alerts SET last_abnormal_at = ?, peak = max(peak, ?)
                       WHERE signal = ? AND subject = ? AND closed_at IS NULL""",
                    (now, verdict.value, signal, subject),
                )
            return

        # Based on time, not on a count of checks, so running more gateway
        # processes doesn't close alerts sooner.
        wait = (
            CLOSE_AFTER_NORMAL_SECONDS
            if verdict.status == "normal"
            else CLOSE_AFTER_UNKNOWN_SECONDS
        )
        closed = db.execute(
            """UPDATE alerts SET closed_at = ?
               WHERE signal = ? AND subject = ? AND closed_at IS NULL
                 AND last_abnormal_at <= ?""",
            (now, signal, subject, now - wait),
        ).rowcount
        if closed:
            logger.warning("ALERT closed: %s", name)


def _iso(seconds: int) -> str:
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat()


class AnomalyMonitor:
    """Runs `check` in the background for as long as the gateway is up."""

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(check, self._db_path)
            except Exception:
                # Keep going: a monitor that dies quietly is worse than none.
                logger.exception("Anomaly check failed")
            await asyncio.sleep(CHECK_EVERY_SECONDS)
