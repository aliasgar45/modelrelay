"""Tracing, metrics queries and dashboard access."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
import pytest
import respx
from pydantic import ValidationError

from app import metrics
from app.event_log import EventLog, RequestEvent, Span
from tests.conftest import AUTH_HEADERS, make_test_app, make_test_settings

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
CHAT = "/v1/chat/completions"
BODY = {"model": "fast", "messages": [{"role": "user", "content": "hi"}]}
ADMIN = {"Authorization": "Bearer admin-key"}
NOW = 1_800_000_000


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "events.db")


@asynccontextmanager
async def running(db_path, **settings):
    options = {"EVENT_DB_PATH": db_path, "ADMIN_API_KEY": "admin-key", **settings}
    app = make_test_app(make_test_settings(**options))
    with respx.mock(assert_all_called=False) as mock:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as client:
                yield client, mock, app


async def save(db_path, *events: RequestEvent) -> None:
    log = EventLog(db_path, queue_size=10_000, batch_size=1000)
    await log.start()
    for event in events:
        log.record(event)
    await log.close()


def event_at(seconds_ago=0, status_code=200, latency_ms=10.0, **fields) -> RequestEvent:
    created_at = datetime.fromtimestamp(NOW - seconds_ago, timezone.utc).isoformat()
    return RequestEvent(
        created_at=created_at, status_code=status_code, latency_ms=latency_ms, **fields
    )


# --- tracing ---


async def test_trace_shows_each_step_of_a_fallback(db_path) -> None:
    async def slow_failure(request):
        await asyncio.sleep(0.03)
        raise httpx.ReadTimeout("slow")

    async with running(db_path) as (client, mock, app):
        mock.post(GROQ_URL).mock(side_effect=slow_failure)
        mock.post(GEMINI_URL).mock(return_value=httpx.Response(200, json={}))
        resp = await client.post(CHAT, json=BODY, headers=AUTH_HEADERS)
        await app.state.event_log.flush()
        request_id = resp.headers["X-Request-ID"]
        result = (await client.get(f"/dashboard/api/requests/{request_id}", headers=ADMIN)).json()

    steps = [(s["name"], s["status"], s["detail"]) for s in result["spans"]]
    assert steps == [
        ("rate limit", "ok", "allowed"),
        ("provider:groq", "error", "timeout"),
        ("provider:gemini", "ok", "200"),
    ]
    limit, groq, gemini = result["spans"]
    assert groq["duration_ms"] >= 29
    assert limit["start_ms"] <= groq["start_ms"]
    assert gemini["start_ms"] >= groq["start_ms"] + groq["duration_ms"] - 0.02  # rounding
    assert result["latency_ms"] >= gemini["start_ms"] + gemini["duration_ms"] - 0.02


async def test_skipped_and_crashed_steps_are_traced(db_path) -> None:
    async with running(db_path, CB_FAILURE_THRESHOLD=1) as (client, mock, app):
        mock.post(GROQ_URL).mock(return_value=httpx.Response(500))
        mock.post(GEMINI_URL).mock(side_effect=RuntimeError("bug"))
        await client.post(CHAT, json=BODY, headers=AUTH_HEADERS)
        crashed = await client.post(CHAT, json=BODY, headers=AUTH_HEADERS)
        assert crashed.status_code == 500
        await app.state.event_log.flush()
        recent = metrics.summary(db_path, "1h")["recent"]
        spans = metrics.trace(db_path, recent[0]["request_id"])["spans"]
    assert [(s["name"], s["status"], s["detail"]) for s in spans[1:]] == [
        ("provider:groq", "skipped", "breaker_open"),
        ("provider:gemini", "error", None),
    ]


# --- metrics ---


async def test_percentiles_ignore_rejected_requests(db_path) -> None:
    good = [event_at(latency_ms=float(i)) for i in range(1, 101)]
    rejected = [event_at(status_code=429, latency_ms=0.1) for _ in range(500)]
    await save(db_path, *good, *rejected)
    totals = metrics.summary(db_path, "1h", now=NOW)["totals"]
    assert (totals["p50"], totals["p95"], totals["p99"]) == (50, 95, 99)
    assert (totals["requests"], totals["rejected"], totals["failed"]) == (600, 500, 0)


async def test_percentiles_with_very_few_requests(db_path) -> None:
    await save(db_path, event_at(latency_ms=10), event_at(latency_ms=30))
    totals = metrics.summary(db_path, "1h", now=NOW)["totals"]
    assert (totals["p50"], totals["p95"], totals["p99"]) == (10, 30, 30)


@pytest.mark.parametrize("name", ["1h", "24h", "7d"])
async def test_chart_buckets_cover_the_range_and_add_up(db_path, name) -> None:
    length, step = metrics.RANGES[name]
    await save(
        db_path,
        event_at(0),
        event_at(step, status_code=503),
        event_at(length - step, status_code=401),
        event_at(length + step),  # too old
    )
    result = metrics.summary(db_path, name, now=NOW)
    series = result["series"]
    assert len(series) == length // step
    assert {b["start"] - a["start"] for a, b in zip(series, series[1:])} == {step}
    assert series[-1]["ok"] == 1 and series[-1]["p50"] == 10
    assert series[-2]["failed"] == 1 and series[-2]["p50"] is None
    assert series[0]["rejected"] == 1
    assert result["totals"]["requests"] == 3


async def test_client_and_provider_breakdown(db_path) -> None:
    await save(
        db_path,
        event_at(client="a", total_tokens=5, cache="miss", spans=[
            Span("provider:groq", 0, 100, "error", "timeout"),
            Span("provider:gemini", 100, 20, "ok", "200"),
        ]),
        event_at(client="b", total_tokens=50, cache="hit"),
        event_at(client="b", status_code=429, spans=[Span("provider:groq", 0, 0, "skipped", "breaker_open")]),
        event_at(status_code=401),
    )
    result = metrics.summary(db_path, "1h", now=NOW)
    assert [(c["client"], c["tokens"], c["rate_limited"]) for c in result["clients"]] == [
        ("b", 50, 1), ("a", 5, 0), ("(unknown key)", 0, 0),
    ]
    assert result["providers"] == [
        {"provider": "gemini", "attempts": 1, "failures": 0, "p95": 20},
        {"provider": "groq", "attempts": 1, "failures": 1, "p95": 100},
    ]
    assert {(r["reason"], r["count"]) for r in result["reasons"]} == {("timeout", 1), ("breaker_open", 1)}
    # Regression: reasons were once split by which provider finally answered.
    await save(db_path, event_at(provider="gemini", spans=[Span("provider:groq", 0, 9, "error", "timeout")]))
    reasons = metrics.summary(db_path, "1h", now=NOW)["reasons"]
    assert [r["count"] for r in reasons if r["reason"] == "timeout"] == [2]
    assert (result["totals"]["cache_hits"], result["totals"]["cache_lookups"]) == (1, 2)


async def test_empty_database(db_path) -> None:
    await save(db_path)
    result = metrics.summary(db_path, "24h", now=NOW)
    assert result["totals"]["requests"] == 0
    assert result["totals"]["p95"] is None
    assert result["recent"] == []


# --- access ---


@pytest.mark.parametrize("path", ["/dashboard/api/summary", "/dashboard/api/requests/x"])
@pytest.mark.parametrize("headers", [{}, AUTH_HEADERS, {"Authorization": "Bearer "}, {"Authorization": "admin-key"}])
async def test_data_needs_the_admin_key(db_path, path, headers) -> None:
    async with running(db_path) as (client, _, _app):
        assert (await client.get(path, headers=headers)).status_code == 401


async def test_page_has_no_secrets_and_a_strict_policy(db_path) -> None:
    async with running(db_path) as (client, _, _app):
        first, second = await client.get("/dashboard"), await client.get("/dashboard")
    policy = first.headers["Content-Security-Policy"]
    nonce = policy.split("script-src 'nonce-")[1].split("'")[0]
    assert f'<script nonce="{nonce}">' in first.text
    assert "__NONCE__" not in first.text and "admin-key" not in first.text.replace("modelrelay-admin-key", "")
    assert "innerHTML" not in first.text
    assert policy != second.headers["Content-Security-Policy"]


async def test_admin_key_cannot_send_chat_requests(db_path) -> None:
    async with running(db_path) as (client, _, _app):
        assert (await client.post(CHAT, json=BODY, headers=ADMIN)).status_code == 401


async def test_api_errors(db_path) -> None:
    async with running(db_path) as (client, _, _app):
        assert (await client.get("/dashboard/api/requests/nope", headers=ADMIN)).status_code == 404
        assert (await client.get("/dashboard/api/summary?range=99y", headers=ADMIN)).status_code == 422


@pytest.mark.parametrize("key", ["", "   "])
async def test_dashboard_is_off_without_an_admin_key(db_path, key) -> None:
    async with running(db_path, ADMIN_API_KEY=key) as (client, _, _app):
        for path in ("/dashboard", "/dashboard/api/summary"):
            assert (await client.get(path, headers={"Authorization": "Bearer "})).status_code == 404


def test_admin_key_must_differ_from_gateway_keys() -> None:
    with pytest.raises(ValidationError, match="ADMIN_API_KEY"):
        make_test_settings(ADMIN_API_KEY="test-gateway-key")
