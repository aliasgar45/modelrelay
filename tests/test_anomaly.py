"""Anomaly detection: the judgement, reading windows from the log, and alert lifecycle."""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timezone

import pytest

from app import anomaly, metrics
from app.anomaly import SIGNALS, AnomalyMonitor, Window, check, judge
from app.event_log import EventLog, RequestEvent

NOW = 1_800_000_000
ERRORS, TOKENS = SIGNALS["error_rate"], SIGNALS["client_tokens"]
LATENCY = SIGNALS["p95_latency_ms"]


def steady(value, count=288, samples=100) -> list[Window]:
    return [Window(value, samples)] * count


# --- judgement ---


@pytest.mark.parametrize(
    ("signal", "value", "samples", "history", "expected"),
    [
        (ERRORS, 0.40, 100, steady(0.01), "abnormal"),
        (ERRORS, 0.02, 100, steady(0.01), "normal"),
        # Unusual, but too small to matter.
        (ERRORS, 0.09, 5000, steady(0.0), "normal"),
        # Too few requests to say.
        (ERRORS, 1.0, 5, steady(0.0), "unknown"),
        # A few failures in few requests can be chance; the same share of many can't.
        (ERRORS, 0.12, 25, steady(0.01), "normal"),
        (ERRORS, 0.16, 1000, steady(0.01), "abnormal"),
        # What is terrible elsewhere may be usual here.
        (ERRORS, 0.40, 100, steady(0.40), "normal"),
        (LATENCY, 5000, 100, steady(800), "abnormal"),
        (LATENCY, 100, 100, steady(800), "normal"),  # faster is not a problem
    ],
)
def test_judge(signal, value, samples, history, expected) -> None:
    assert judge(signal, Window(value, samples), history).status == expected


def test_one_bad_period_in_history_does_not_hide_a_new_problem() -> None:
    history = steady(0.01, 250) + steady(0.9, 38)
    assert judge(ERRORS, Window(0.5, 100), history).status == "abnormal"


def test_cold_start_uses_fixed_limits_or_stays_silent() -> None:
    little = steady(0.01, count=anomaly.MIN_HISTORY - 1)
    assert judge(ERRORS, Window(0.30, 100), little).status == "abnormal"
    assert judge(ERRORS, Window(0.20, 100), little).status == "normal"
    assert judge(LATENCY, Window(90_000, 100), little).status == "unknown"
    assert judge(ERRORS, None, []).status == "unknown"


def test_daily_job_is_normal_but_a_runaway_client_is_not() -> None:
    history = steady(0, 286) + steady(60_000, 2)
    assert judge(TOKENS, Window(66_000, 5), history).status == "normal"
    assert judge(TOKENS, Window(90_000, 5), history).status == "abnormal"


# --- end to end over a real event log ---


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "events.db")


async def add(db_path, minutes_ago, count, *, now=NOW, **fields) -> None:
    created_at = datetime.fromtimestamp(now - minutes_ago * 60, timezone.utc).isoformat()
    log = EventLog(db_path, queue_size=100_000, batch_size=10_000)
    await log.start()
    for _ in range(count):
        options = {"status_code": 200, "latency_ms": 100.0, "client": "app", **fields}
        log.record(RequestEvent(created_at=created_at, **options))
    await log.close()


async def add_history(db_path, hours=3, **fields) -> None:
    for minutes in range(7, hours * 60, 5):
        await add(db_path, minutes, 30, **fields)


def alerts(db_path) -> list[tuple]:
    db = sqlite3.connect(db_path)
    rows = db.execute("SELECT signal, subject, closed_at IS NULL FROM alerts ORDER BY id").fetchall()
    db.close()
    return rows


async def test_healthy_traffic_raises_nothing(db_path) -> None:
    await add_history(db_path)
    await add(db_path, 2, 30)
    check(db_path, NOW)
    assert alerts(db_path) == []


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"status_code": 503}, ("error_rate", "", 1)),
        (
            {"failed_attempts": [{"provider": "groq", "reason": "breaker_open"}]},
            ("fallback_rate", "", 1),
        ),
        ({"latency_ms": 5000.0}, ("p95_latency_ms", "", 1)),
        ({"total_tokens": 3000}, ("client_tokens", "app", 1)),
    ],
)
async def test_each_signal_opens_its_own_alert(db_path, fields, expected) -> None:
    await add_history(db_path, total_tokens=10)
    await add(db_path, 2, 30, **fields)
    check(db_path, NOW)
    check(db_path, NOW + 1)  # a second process must not open it twice
    assert alerts(db_path) == [expected]


async def test_rejections_and_unmapped_models_are_not_our_failures(db_path) -> None:
    await add_history(db_path)
    await add(db_path, 2, 100, status_code=429)
    await add(db_path, 2, 30, failed_attempts=[{"provider": "groq", "reason": "unmapped_model"}])
    check(db_path, NOW)
    assert alerts(db_path) == []


async def test_alert_closes_only_after_staying_normal(db_path) -> None:
    await add_history(db_path)
    await add(db_path, 1, 30, status_code=503)
    check(db_path, NOW)
    for minutes in range(1, 16):
        await add(db_path, -minutes, 30)

    check(db_path, NOW + 3 * 60)  # bad requests are still in the window: 25%
    check(db_path, NOW + 6 * 60)  # normal, but only for 3 minutes
    assert alerts(db_path) == [("error_rate", "", 1)]
    check(db_path, NOW + 9 * 60)
    assert alerts(db_path) == [("error_rate", "", 0)]


async def test_alert_stays_open_when_traffic_stops(db_path) -> None:
    await add_history(db_path)
    await add(db_path, 1, 30, status_code=503)
    check(db_path, NOW)
    check(db_path, NOW + 30 * 60)
    assert alerts(db_path) == [("error_rate", "", 1)]
    check(db_path, NOW + 61 * 60)
    assert alerts(db_path) == [("error_rate", "", 0)]


async def test_a_long_outage_does_not_become_usual(db_path) -> None:
    await add_history(db_path, hours=2)
    # The outage lasts longer than all the healthy history before it.
    for minutes in range(0, 5 * 60, 5):
        now = NOW + minutes * 60
        await add(db_path, 0, 30, now=now, status_code=503)
        check(db_path, now)
    assert alerts(db_path) == [("error_rate", "", 1)]


async def test_alerts_reach_the_dashboard(db_path) -> None:
    await add_history(db_path)
    await add(db_path, 2, 30, status_code=503)
    check(db_path, NOW)
    [alert] = metrics.summary(db_path, "1h", now=NOW)["alerts"]
    assert (alert["signal"], alert["peak"], alert["usual"]) == ("error_rate", 1.0, 0.0)


async def test_monitor_survives_a_failed_check(monkeypatch, caplog) -> None:
    calls = []

    def flaky(path):
        calls.append(path)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(anomaly, "check", flaky)
    monkeypatch.setattr(anomaly, "CHECK_EVERY_SECONDS", 0.01)
    monitor = AnomalyMonitor("x.db")
    monitor.start()
    await asyncio.sleep(0.2)
    await monitor.close()
    assert len(calls) > 1
    assert "Anomaly check failed" in caplog.text
