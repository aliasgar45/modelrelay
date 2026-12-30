"""Event log tests: what gets recorded, and how it behaves when storage is slow or broken."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import httpx
import pytest
import respx

from app import event_log as event_log_module
from app.event_log import SCHEMA, EventLog, RequestEvent
from tests.conftest import AUTH_HEADERS, make_test_app, make_test_settings

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
CHAT = "/v1/chat/completions"
BODY = {"model": "fast", "messages": [{"role": "user", "content": "my private prompt"}]}
OK = {
    "choices": [{"message": {"role": "assistant", "content": "my private reply"}}],
    "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
}


def read_rows(path) -> list[dict]:
    connection = sqlite3.connect(path)
    connection.row_factory = sqlite3.Row
    rows = [dict(r) for r in connection.execute("SELECT * FROM request_events ORDER BY rowid")]
    connection.close()
    return rows


@asynccontextmanager
async def running(app):
    with respx.mock(assert_all_called=False) as mock:
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                yield client, mock


@pytest.fixture
def db_path(tmp_path):
    return str(tmp_path / "nested" / "events.db")


async def test_records_fallback_request_with_usage_but_no_content(db_path) -> None:
    app = make_test_app(make_test_settings(EVENT_DB_PATH=db_path))
    async with running(app) as (client, mock):
        mock.post(GROQ_URL).mock(return_value=httpx.Response(500))
        mock.post(GEMINI_URL).mock(return_value=httpx.Response(200, json=OK))
        resp = await client.post(CHAT, json=BODY)

    # Leaving the block shut the app down, which must save queued events.
    [row] = read_rows(db_path)
    assert row["request_id"] == resp.headers["X-Request-ID"]
    assert (row["client"], row["model"], row["provider"]) == ("test-app", "fast", "gemini")
    assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == (7, 5, 12)
    assert row["status_code"] == 200
    assert row["latency_ms"] > 0
    assert json.loads(row["failed_attempts"]) == [{"provider": "groq", "reason": "upstream_500"}]
    assert "private" not in str(row)


async def test_records_rejected_requests(db_path) -> None:
    settings = make_test_settings(EVENT_DB_PATH=db_path, RATE_LIMIT_CAPACITY=2)
    async with running(make_test_app(settings)) as (client, _):
        responses = [
            await client.post(CHAT, json=BODY, headers={"Authorization": "Bearer wrong"}),
            await client.post(CHAT, json={"model": "fast"}),
            await client.post(CHAT, json={**BODY, "model": "x" * 5000}),
            await client.post(CHAT, json=BODY),
        ]
        await client.get("/health")

    rows = read_rows(db_path)
    assert [r["status_code"] for r in rows] == [401, 422, 404, 429]
    assert [r["client"] for r in rows] == [None, "test-app", "test-app", "test-app"]
    assert len(rows[2]["model"]) == 200
    assert [r["request_id"] for r in rows] == [r.headers["X-Request-ID"] for r in responses]


async def test_records_a_crash_as_500(db_path) -> None:
    app = make_test_app(make_test_settings(EVENT_DB_PATH=db_path))
    async with running(app) as (client, mock):
        mock.post(GROQ_URL).mock(side_effect=RuntimeError("bug"))
        assert (await client.post(CHAT, json=BODY)).status_code == 500
    assert [r["status_code"] for r in read_rows(db_path)] == [500]


@pytest.mark.parametrize(
    "upstream",
    [
        httpx.Response(200, content=b"not json"),
        httpx.Response(200, json=["list"]),
        httpx.Response(200, json={"usage": None}),
        httpx.Response(200, json={"usage": {"prompt_tokens": "7"}}),
    ],
)
async def test_unusual_provider_bodies_are_still_returned(upstream) -> None:
    async with running(make_test_app()) as (client, mock):
        mock.post(GROQ_URL).mock(return_value=upstream)
        resp = await client.post(CHAT, json=BODY)
    assert resp.status_code == 200
    assert resp.content == upstream.content


async def test_blocked_database_does_not_delay_requests() -> None:
    app = make_test_app()
    unblock = threading.Event()
    async with running(app) as (client, mock):
        mock.post(GROQ_URL).mock(return_value=httpx.Response(200, json=OK))
        log = app.state.event_log
        real_write = log._write
        log._write = lambda batch: (unblock.wait(5), real_write(batch))
        try:
            for _ in range(3):
                resp = await asyncio.wait_for(client.post(CHAT, json=BODY), timeout=1)
                assert resp.status_code == 200
            assert log._connection.execute(
                "SELECT count(*) FROM request_events"
            ).fetchone() == (0,)
        finally:
            unblock.set()
        await log.flush()
        assert log._connection.execute("SELECT count(*) FROM request_events").fetchone() == (3,)


async def test_full_queue_drops_and_counts(db_path, caplog) -> None:
    log = EventLog(db_path, queue_size=2, batch_size=10)
    await log.start()
    # No await between calls, so the worker cannot drain the queue.
    for _ in range(5):
        log.record(RequestEvent())
    assert log.dropped == 3
    assert caplog.text.count("queue is full") == 1
    await log.close()
    assert len(read_rows(db_path)) == 2


async def test_worker_survives_a_failed_write(db_path) -> None:
    log = EventLog(db_path, queue_size=10, batch_size=10)
    await log.start()
    log._connection.execute("DROP TABLE request_events")
    log.record(RequestEvent())
    await log.flush()
    assert log.dropped == 1

    log._connection.executescript(SCHEMA)
    log.record(RequestEvent())
    await log.close()
    assert len(read_rows(db_path)) == 1


async def test_events_are_written_in_batches(db_path) -> None:
    log = EventLog(db_path, queue_size=100, batch_size=10)
    await log.start()
    sizes = []
    real_write = log._write
    log._write = lambda batch: (sizes.append(len(batch)), real_write(batch))
    for _ in range(25):
        log.record(RequestEvent())
    await log.close()
    assert sizes == [10, 10, 5]


async def test_shutdown_gives_up_on_a_stuck_database(db_path, monkeypatch, caplog) -> None:
    monkeypatch.setattr(event_log_module, "SHUTDOWN_TIMEOUT_SECONDS", 0.05)
    log = EventLog(db_path, queue_size=10, batch_size=10)
    await log.start()
    unblock = threading.Event()
    log._write = lambda batch: unblock.wait(5)
    log.record(RequestEvent())
    try:
        await asyncio.wait_for(log.close(), timeout=1)
    finally:
        unblock.set()
    assert "did not finish in time" in caplog.text


def test_many_processes_can_start_on_a_new_database(tmp_path) -> None:
    """Regression: simultaneous first starts used to crash with 'database is locked'."""
    workers = 4
    for attempt in range(5):
        path = str(tmp_path / f"{attempt}.db")
        barrier = threading.Barrier(workers)

        async def start_and_log() -> None:
            log = EventLog(path, queue_size=10, batch_size=10)
            barrier.wait()
            await log.start()
            log.record(RequestEvent())
            await log.close()
            assert log.dropped == 0

        # Threads with separate connections contend for SQLite's file lock just
        # like separate processes do.
        with ThreadPoolExecutor(workers) as pool:
            for future in [pool.submit(asyncio.run, start_and_log()) for _ in range(workers)]:
                future.result()
        assert len(read_rows(path)) == workers
