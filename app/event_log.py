"""
Asynchronous request log and tracing: requests put events in a bounded in-memory queue and
one background worker saves them to SQLite in batches.

Saving is best effort by design. Logging must never slow down or fail a user's
request, so events are dropped (and counted) when the queue is full.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from starlette.datastructures import MutableHeaders

logger = logging.getLogger(__name__)

STARTUP_TIMEOUT_SECONDS = 5.0
SHUTDOWN_TIMEOUT_SECONDS = 5.0

SCHEMA = """
CREATE TABLE IF NOT EXISTS request_events (
    request_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    client TEXT,
    model TEXT,
    provider TEXT,
    status_code INTEGER NOT NULL,
    latency_ms REAL NOT NULL,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    total_tokens INTEGER,
    failed_attempts TEXT NOT NULL,
    cache TEXT
);
CREATE INDEX IF NOT EXISTS idx_request_events_created_at ON request_events (created_at);
CREATE TABLE IF NOT EXISTS request_spans (
    request_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    name TEXT NOT NULL,
    start_ms REAL NOT NULL,
    duration_ms REAL NOT NULL,
    status TEXT NOT NULL,
    detail TEXT,
    PRIMARY KEY (request_id, position)
) WITHOUT ROWID;  -- stores a request's spans together, so reading a trace is quick
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY,
    signal TEXT NOT NULL,
    subject TEXT NOT NULL,  -- client name, or '' when it concerns the whole gateway
    opened_at INTEGER NOT NULL,
    last_abnormal_at INTEGER NOT NULL,
    closed_at INTEGER,
    usual REAL,
    peak REAL NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_one_open_alert
    ON alerts (signal, subject) WHERE closed_at IS NULL;
"""

INSERT = """
INSERT INTO request_events (
    request_id, created_at, client, model, provider, status_code, latency_ms,
    prompt_tokens, completion_tokens, total_tokens, failed_attempts, cache
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

INSERT_SPAN = """
INSERT INTO request_spans (
    request_id, position, name, start_ms, duration_ms, status, detail
) VALUES (?, ?, ?, ?, ?, ?, ?)
"""


@dataclass
class Span:
    """One timed step of a request."""

    name: str
    start_ms: float  # measured from the start of the request
    duration_ms: float = 0.0
    status: str = "ok"  # ok, error or skipped
    detail: str | None = None


@dataclass
class RequestEvent:
    """
    One chat request, filled in as it moves through the gateway.

    Prompts and replies are deliberately not recorded: they may be private.
    """

    request_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    client: str | None = None  # None: rejected before the caller was identified
    model: str | None = None
    provider: str | None = None  # None: no provider answered (includes cache hits)
    status_code: int = 500  # stays 500 if the app crashes before responding
    latency_ms: float = 0.0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    total_tokens: int | None = None
    failed_attempts: list[dict[str, str]] = field(default_factory=list)
    cache: str | None = None  # hit, miss, bypass, or None when the cache is off
    spans: list[Span] = field(default_factory=list)
    discard: bool = False  # True: don't save this event
    started: float = field(default_factory=time.perf_counter)

    def elapsed_ms(self) -> float:
        return round((time.perf_counter() - self.started) * 1000, 2)

    @contextmanager
    def span(self, name: str) -> Iterator[Span]:
        """Time a step: `with event.span("cache") as span: ...`"""
        span = Span(name, start_ms=self.elapsed_ms())
        self.spans.append(span)
        try:
            yield span
        except BaseException:  # includes cancellation
            span.status = "error"
            raise
        finally:
            span.duration_ms = round(self.elapsed_ms() - span.start_ms, 2)

    def skip(self, name: str, reason: str) -> None:
        """Record a step that was deliberately not run."""
        self.spans.append(Span(name, self.elapsed_ms(), status="skipped", detail=reason))

    def set_usage(self, response_body: Any) -> None:
        """Copy token counts from an OpenAI-style response, if it has any."""
        usage = response_body.get("usage") if isinstance(response_body, dict) else None
        if not isinstance(usage, dict):
            return
        for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
            if isinstance(usage.get(name), int):
                setattr(self, name, usage[name])

    def as_row(self) -> tuple:
        return (
            self.request_id,
            self.created_at,
            self.client,
            self.model,
            self.provider,
            self.status_code,
            self.latency_ms,
            self.prompt_tokens,
            self.completion_tokens,
            self.total_tokens,
            json.dumps(self.failed_attempts),
            self.cache,
        )

    def span_rows(self) -> list[tuple]:
        return [
            (self.request_id, i, s.name, s.start_ms, s.duration_ms, s.status, s.detail)
            for i, s in enumerate(self.spans)
        ]


class EventLog:
    def __init__(self, db_path: str, queue_size: int, batch_size: int) -> None:
        self.db_path = db_path
        self.batch_size = batch_size
        self.dropped = 0
        self._queue: asyncio.Queue[RequestEvent] = asyncio.Queue(maxsize=queue_size)
        self._connection: sqlite3.Connection | None = None
        self._worker: asyncio.Task | None = None

    async def start(self) -> None:
        """Open the database and start the worker. A bad path fails at startup."""
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        # Batches run in a thread pool, but only one at a time, so sharing the
        # connection between threads is safe.
        self._connection = sqlite3.connect(self.db_path, check_same_thread=False)
        # WAL lets a dashboard read while the worker writes.
        await self._enable_wal()
        self._connection.execute("PRAGMA synchronous=NORMAL")
        self._connection.executescript(SCHEMA)
        self._add_missing_columns()
        self._worker = asyncio.create_task(self._run())

    def _add_missing_columns(self) -> None:
        # Databases created by older versions have no `cache` column.
        columns = [r[1] for r in self._connection.execute("PRAGMA table_info(request_events)")]
        if "cache" in columns:
            return
        try:
            self._connection.execute("ALTER TABLE request_events ADD COLUMN cache TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc):  # another process added it first
                raise

    async def _enable_wal(self) -> None:
        # When several processes first open a new database together, this switch
        # can fail at once with "database is locked": SQLite's usual busy timeout
        # does not cover it. Once one process succeeds, the rest will too.
        deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
        while True:
            try:
                self._connection.execute("PRAGMA journal_mode=WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or time.monotonic() >= deadline:
                    raise
                await asyncio.sleep(0.05)

    @property
    def is_running(self) -> bool:
        return self._worker is not None and not self._worker.done()

    def record(self, event: RequestEvent) -> None:
        """Queue an event. Never waits: if the queue is full the event is dropped."""
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self._count_dropped(1, "queue is full")

    async def flush(self) -> None:
        """Wait until every queued event has been handled."""
        await self._queue.join()

    async def close(self) -> None:
        """Save what is queued, giving up after a timeout so shutdown can't hang."""
        try:
            await asyncio.wait_for(self.flush(), SHUTDOWN_TIMEOUT_SECONDS)
        except TimeoutError:
            logger.error("Event log did not finish in time; unsaved events are lost.")
            self._worker.cancel()
            return  # a write may still be using the connection
        self._worker.cancel()
        self._connection.close()

    async def _run(self) -> None:
        while True:
            # Wait for one event, then take whatever else is already queued.
            # Batches grow by themselves when traffic outpaces the disk.
            batch = [await self._queue.get()]
            while len(batch) < self.batch_size and not self._queue.empty():
                batch.append(self._queue.get_nowait())
            try:
                # sqlite3 blocks, so run it off the event loop.
                await asyncio.to_thread(self._write, batch)
            except Exception as exc:
                # Catch everything: a dead worker would silently stop all logging.
                self._count_dropped(len(batch), f"write failed: {exc}")
            finally:
                for _ in batch:
                    self._queue.task_done()

    def _write(self, batch: list[RequestEvent]) -> None:
        with self._connection:  # one transaction per batch
            self._connection.executemany(INSERT, [event.as_row() for event in batch])
            self._connection.executemany(
                INSERT_SPAN, [row for event in batch for row in event.span_rows()]
            )

    def _count_dropped(self, count: int, reason: str) -> None:
        before = self.dropped
        self.dropped += count
        # Log the first drop and then once per 1000, not once per event.
        if before == 0 or before // 1000 != self.dropped // 1000:
            logger.warning("Dropped %d log events so far (%s)", self.dropped, reason)


def delete_old_events(db_path: str, days: int, now: float | None = None) -> None:
    """Remove data older than `days`, so the disk can't slowly fill up."""
    cutoff = int(time.time() if now is None else now) - days * 86_400
    cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
    with closing(sqlite3.connect(db_path)) as db:
        while True:
            # Small steps, because SQLite blocks other writers during each one.
            with db:
                old = db.execute(
                    "SELECT request_id FROM request_events WHERE created_at < ? LIMIT 1000",
                    (cutoff_iso,),
                ).fetchall()
                db.executemany("DELETE FROM request_spans WHERE request_id = ?", old)
                db.executemany("DELETE FROM request_events WHERE request_id = ?", old)
            if not old:
                break
        with db:
            db.execute("DELETE FROM alerts WHERE closed_at < ?", (cutoff,))


class EventLogMiddleware:
    """
    Records one event per chat request, including 401s, 422s and 429s that never
    reach the route, and adds X-Request-ID to the response.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if (
            scope["type"] != "http"
            or scope["method"] != "POST"
            or scope["path"] != "/v1/chat/completions"
        ):
            await self.app(scope, receive, send)
            return

        event = RequestEvent()
        # Routes and dependencies reach this as request.state.event.
        scope.setdefault("state", {})["event"] = event

        async def send_with_request_id(message) -> None:
            if message["type"] == "http.response.start":
                event.status_code = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = event.request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            event.latency_ms = event.elapsed_ms()
            if not event.discard:
                scope["app"].state.event_log.record(event)
