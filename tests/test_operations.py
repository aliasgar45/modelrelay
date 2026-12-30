"""Things that matter in production: probes, abuse limits, retention, background tasks."""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import httpx
import pytest
import respx
from pydantic import ValidationError
from redis.asyncio import Redis

from app.event_log import EventLog, RequestEvent, Span, delete_old_events
from app.main import create_app
from app.periodic import PeriodicTask
from tests.conftest import AUTH_HEADERS, make_test_app, make_test_settings

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
CHAT = "/v1/chat/completions"
BODY = {"model": "fast", "messages": [{"role": "user", "content": "hi"}]}
WRONG = {"Authorization": "Bearer wrong"}
NOW = 1_800_000_000


@asynccontextmanager
async def running(app):
    with respx.mock(assert_all_called=False) as mock:
        mock.post(GROQ_URL).mock(return_value=httpx.Response(200, json={}))
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://testserver"
            ) as client:
                yield client


# --- probes ---


async def test_ready_reports_redis_but_does_not_depend_on_it() -> None:
    async with running(make_test_app()) as client:
        resp = await client.get("/ready")
        assert (resp.status_code, resp.json()) == (200, {"status": "ready", "redis": "ok"})

    dead = Redis.from_url("redis://127.0.0.1:1", socket_connect_timeout=0.25)
    async with running(create_app(make_test_settings(), redis_client=dead)) as client:
        resp = await client.get("/ready")
        assert (resp.status_code, resp.json()["redis"]) == (200, "unavailable")
    await dead.aclose()


async def test_not_ready_if_events_are_no_longer_saved() -> None:
    app = make_test_app()
    async with running(app) as client:
        app.state.event_log._worker.cancel()
        await asyncio.sleep(0)
        assert (await client.get("/ready")).status_code == 503
        assert (await client.get("/health")).status_code == 200


async def test_api_docs_are_not_public() -> None:
    async with running(make_test_app()) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await client.get(path)).status_code == 404


# --- wrong keys ---


async def test_repeated_wrong_keys_are_slowed_and_not_logged(tmp_path) -> None:
    db_path = str(tmp_path / "events.db")
    async with running(make_test_app(make_test_settings(EVENT_DB_PATH=db_path))) as client:
        codes = [(await client.post(CHAT, json=BODY, headers=WRONG)).status_code for _ in range(30)]
        last = await client.post(CHAT, json=BODY, headers=WRONG)
        valid = await client.post(CHAT, json=BODY, headers=AUTH_HEADERS)

    assert codes == [401] * 20 + [429] * 10
    assert int(last.headers["Retry-After"]) >= 1
    # Same address, valid key: must never be locked out by someone else.
    assert valid.status_code == 200
    [saved] = sqlite3.connect(db_path).execute("SELECT count(*) FROM request_events").fetchone()
    assert saved == 21


async def test_wrong_admin_keys_are_slowed_too() -> None:
    app = make_test_app(make_test_settings(ADMIN_API_KEY="test-admin-key-123"))
    async with running(app) as client:
        codes = [
            (await client.get("/dashboard/api/summary", headers=WRONG)).status_code
            for _ in range(21)
        ]
    assert codes[-2:] == [401, 429]


# --- body size ---


async def test_large_bodies_are_refused() -> None:
    app = make_test_app(make_test_settings(MAX_BODY_BYTES=1000))

    async def chunks():
        for _ in range(20):
            yield b"x" * 100

    async with running(app) as client:
        declared = await client.post(CHAT, content=b"x" * 1001, headers=AUTH_HEADERS)
        chunked = await client.post(CHAT, content=chunks(), headers=AUTH_HEADERS)
        normal = await client.post(CHAT, json=BODY, headers=AUTH_HEADERS)
    assert [declared.status_code, chunked.status_code, normal.status_code] == [413, 413, 200]
    assert chunked.json()["error"]["code"] == "request_too_large"


# --- configuration ---


@pytest.mark.parametrize(
    "settings", [{"GATEWAY_API_KEYS": {"replace-me": "my-app"}}, {"ADMIN_API_KEY": "short"}]
)
def test_unsafe_keys_are_refused(settings) -> None:
    with pytest.raises(ValidationError):
        make_test_settings(**settings)


# --- retention ---


async def test_old_data_is_deleted(tmp_path) -> None:
    db_path = str(tmp_path / "events.db")
    log = EventLog(db_path, queue_size=5000, batch_size=5000)
    await log.start()
    for days_ago, count in ((31, 2500), (29, 3)):
        created_at = datetime.fromtimestamp(NOW - days_ago * 86_400, timezone.utc).isoformat()
        for _ in range(count):
            log.record(RequestEvent(created_at=created_at, spans=[Span("rate limit", 0)]))
    await log.close()

    db = sqlite3.connect(db_path)
    old, recent = NOW - 31 * 86_400, NOW - 86_400
    with db:
        db.executemany(
            """INSERT INTO alerts (signal, subject, opened_at, last_abnormal_at, closed_at, peak)
               VALUES (?, '', ?, ?, ?, 1)""",
            [("a", old, old, old), ("b", old, old, None), ("c", recent, recent, recent)],
        )
    delete_old_events(db_path, days=30, now=NOW)

    assert db.execute("SELECT count(*) FROM request_events").fetchone() == (3,)
    assert db.execute("SELECT count(*) FROM request_spans").fetchone() == (3,)
    # An alert that is still open is kept, however old.
    assert db.execute("SELECT signal FROM alerts ORDER BY signal").fetchall() == [("b",), ("c",)]


# --- background tasks ---


async def test_periodic_task_survives_a_failure(caplog) -> None:
    calls = []

    def flaky() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise sqlite3.OperationalError("database is locked")

    task = PeriodicTask("Flaky job", 0.01, flaky)
    task.start()
    await asyncio.sleep(0.2)
    await task.close()
    assert len(calls) > 1
    assert "Flaky job failed" in caplog.text
