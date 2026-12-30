"""Semantic cache tests. A fake embedder gives chosen vectors, so no model is needed."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures.process import BrokenProcessPool
from contextlib import asynccontextmanager

import httpx
import numpy as np
import pytest
import respx

from app.event_log import EventLog, RequestEvent
from app.semantic_cache import SemanticCache, may_share_answer, split_request
from tests.conftest import AUTH_HEADERS, FakeClock, make_test_app, make_test_settings
from tests.fake_model import FakeProcessEmbedder

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
CHAT = "/v1/chat/completions"
OTHER_CLIENT = {"Authorization": "Bearer other-key"}


class FakeEmbedder:
    """Every text gets the same vector unless listed, so the default is a match."""

    dimension = 2

    def __init__(self, vectors=None) -> None:
        self.vectors = vectors or {}
        self.error: Exception | None = None

    async def embed(self, text):
        if self.error:
            raise self.error
        vector = self.vectors.get(text, [1.0, 0.0])
        return None if vector is None else np.array(vector, dtype=np.float32)

    def close(self) -> None:
        pass


def ask(text="What is DNS?", **extra) -> dict:
    return {"model": "fast", "messages": [{"role": "user", "content": text}], **extra}


def answer(content="An answer", finish_reason="stop", **message) -> dict:
    return {
        "choices": [
            {
                "message": {"role": "assistant", "content": content, **message},
                "finish_reason": finish_reason,
            }
        ],
        "usage": {"prompt_tokens": 7, "completion_tokens": 5, "total_tokens": 12},
    }


def make_cache(clock=None, embedder=None, **overrides) -> SemanticCache:
    options = {"threshold": 0.9, "ttl_seconds": 60, "max_entries": 10, **overrides}
    return SemanticCache(embedder or FakeEmbedder(), clock=clock or FakeClock(), **options)


@asynccontextmanager
async def running(embedder=None, reply=None, **settings):
    """Yield (client, groq_route, app) with the cache enabled."""
    app = make_test_app(
        make_test_settings(SEMANTIC_CACHE_ENABLED=True, **settings),
        embedder=embedder or FakeEmbedder(),
    )
    with respx.mock(assert_all_called=False) as mock:
        groq = mock.post(GROQ_URL).mock(
            return_value=reply or httpx.Response(200, json=answer())
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers=AUTH_HEADERS,
            ) as client:
                yield client, groq, app


# --- through the HTTP endpoint ---


async def test_similar_question_is_answered_without_a_provider_call(tmp_path) -> None:
    db_path = str(tmp_path / "events.db")
    async with running(EVENT_DB_PATH=db_path) as (client, groq, _):
        first = await client.post(CHAT, json=ask("What is DNS?"))
        second = await client.post(CHAT, json=ask("Explain DNS"))

    assert groq.call_count == 1
    assert first.headers["X-ModelRelay-Cache"] == "miss"
    assert second.headers["X-ModelRelay-Cache"] == "hit"
    assert second.headers["X-ModelRelay-Cache-Similarity"] == "1.000"
    assert "X-ModelRelay-Provider" not in second.headers
    assert second.headers["X-RateLimit-Remaining"] == "8"  # hits still count
    assert second.content == first.content

    rows = sqlite3.connect(db_path).execute(
        "SELECT cache, provider, total_tokens FROM request_events ORDER BY rowid"
    ).fetchall()
    assert rows == [("miss", "groq", 12), ("hit", None, None)]


async def test_answers_never_cross_between_clients() -> None:
    async with running() as (client, groq, _):
        await client.post(CHAT, json=ask())
        other = await client.post(CHAT, json=ask(), headers=OTHER_CLIENT)
    assert other.headers["X-ModelRelay-Cache"] == "miss"
    assert groq.call_count == 2


@pytest.mark.parametrize(
    "changed",
    [
        ask(model="smart"),
        ask(temperature=0.2),
        ask(some_future_setting=True),
        {"model": "fast", "messages": [{"role": "system", "content": "Be rude"}, *ask()["messages"]]},
    ],
)
async def test_any_other_difference_in_the_request_is_a_miss(changed) -> None:
    async with running() as (client, groq, _):
        await client.post(CHAT, json=ask())
        resp = await client.post(CHAT, json=changed)
    assert resp.headers["X-ModelRelay-Cache"] == "miss"
    assert groq.call_count == 2


@pytest.mark.parametrize("directive", ["no-cache", "no-store", "max-age=0, No-Cache"])
async def test_caller_can_skip_the_cache(directive) -> None:
    async with running() as (client, groq, app):
        for _ in range(2):
            resp = await client.post(CHAT, json=ask(), headers={"Cache-Control": directive})
        assert len(app.state.semantic_cache) == 0
    assert resp.headers["X-ModelRelay-Cache"] == "bypass"
    assert groq.call_count == 2


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(200, json=answer(finish_reason="length")),
        httpx.Response(200, json=answer(content=None, tool_calls=[{"id": "1"}])),
        httpx.Response(200, json=answer(content="  ")),
        httpx.Response(200, json={"choices": []}),
        httpx.Response(200, json=["unexpected"]),
        httpx.Response(200, content=b"not json"),
        httpx.Response(400, json={"error": {"message": "bad"}}),
    ],
)
async def test_incomplete_or_failed_replies_are_not_saved(reply) -> None:
    async with running(reply=reply) as (client, _, app):
        resp = await client.post(CHAT, json=ask())
        assert len(app.state.semantic_cache) == 0
    assert resp.status_code == reply.status_code
    assert resp.content == reply.content


async def test_broken_embedder_falls_back_to_the_provider() -> None:
    embedder = FakeEmbedder()
    embedder.error = TimeoutError()
    async with running(embedder) as (client, groq, _):
        resp = await client.post(CHAT, json=ask())
    assert resp.status_code == 200
    assert resp.headers["X-ModelRelay-Cache"] == "bypass"
    assert groq.call_count == 1


async def test_cache_still_answers_when_every_provider_is_down() -> None:
    async with running(GEMINI_API_KEY="") as (client, groq, _):
        await client.post(CHAT, json=ask())
        groq.mock(return_value=httpx.Response(500))
        assert (await client.post(CHAT, json=ask())).status_code == 200


# --- lookup and storage ---

BODY = json.dumps(answer()).encode()


async def test_threshold_separates_hits_from_misses() -> None:
    embedder = FakeEmbedder({"close": [0.95, 0.3122], "far": [0.8, 0.6]})
    cache = make_cache(embedder=embedder)
    cache.store(await cache.prepare("a", ask("base")), BODY)
    assert cache.lookup(await cache.prepare("a", ask("close"))).similarity == pytest.approx(0.95)
    assert cache.lookup(await cache.prepare("a", ask("far"))) is None


async def test_a_rejected_closest_entry_does_not_hide_a_good_one() -> None:
    embedder = FakeEmbedder({"what is 7 times 8": [0.99, 0.1411]})
    cache = make_cache(embedder=embedder)
    cache.store(await cache.prepare("a", ask("what is 7 times 9")), BODY)
    good = json.dumps(answer("56")).encode()
    cache.store(await cache.prepare("a", ask("what is 7 times 8")), good)
    assert cache.lookup(await cache.prepare("a", ask("tell me 7 times 8"))).body == good


async def test_entries_expire(fake_clock) -> None:
    cache = make_cache(fake_clock)
    query = await cache.prepare("a", ask())
    cache.store(query, BODY)
    fake_clock.advance(59)
    assert cache.lookup(query) is not None
    fake_clock.advance(1)  # being used must not extend an entry's life
    assert cache.lookup(query) is None
    assert len(cache) == 0


async def test_least_recently_used_entry_is_evicted() -> None:
    cache = make_cache(max_entries=2)
    a, b, c = [await cache.prepare(name, ask()) for name in "abc"]
    cache.store(a, BODY)
    cache.store(b, BODY)
    cache.lookup(a)
    cache.store(c, BODY)
    assert [cache.lookup(q) is not None for q in (a, b, c)] == [True, False, True]


# --- rules ---


@pytest.mark.parametrize(
    ("a", "b", "expected"),
    [
        ("What is DNS?", "what is dns", True),
        ("What is DNS?", "Explain DNS", True),
        ("What does HTTP 429 mean?", "Meaning of HTTP 429?", True),
        ("Convert 10 USD to EUR", "Convert 100 USD to EUR", False),
        ("Convert 10 USD to EUR", "Convert 10 EUR to USD", False),
        ("Is Python faster than Java?", "Is Java faster than Python?", False),
        ("Does it include cover?", "Does it not include cover?", False),
        ("Why does it work?", "Why doesn\u2019t it work?", False),
        ("Write a loop in C++", "Write a loop in C#", False),
        ("Is -5 valid?", "Is 5 valid?", False),
    ],
)
def test_rules_for_sharing_an_answer(a, b, expected) -> None:
    assert may_share_answer(a, b) is expected
    assert may_share_answer(b, a) is expected


@pytest.mark.parametrize(
    "payload",
    [
        ask(tools=[{"type": "function"}]),
        ask(n=2),
        ask("   "),
        {"model": "fast", "messages": []},
        {"model": "fast", "messages": [{"role": "assistant", "content": "hi"}]},
        {"model": "fast", "messages": [{"role": "user", "content": [{"type": "image_url"}]}]},
        {
            "model": "fast",
            "messages": [
                {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
                {"role": "user", "content": "thanks"},
            ],
        },
    ],
)
def test_requests_that_are_not_cacheable(payload) -> None:
    assert split_request("a", payload) is None


# --- embedding process ---


async def test_embedding_process_recovers_from_a_crash_and_refuses_long_text() -> None:
    embedder = FakeProcessEmbedder("fake")
    try:
        await embedder.start()
        assert embedder.dimension == 2
        assert await embedder.embed("too many words " * 5) is None
        with pytest.raises(BrokenProcessPool):
            await embedder._run("crash")
        assert (await embedder._run("hello")).tolist() == [1.0, 0.0]
    finally:
        embedder.close()


# --- event log upgrade ---


async def test_stage_4_database_gets_the_new_column(tmp_path) -> None:
    path = str(tmp_path / "old.db")
    old = sqlite3.connect(path)
    old.execute(
        """CREATE TABLE request_events (
            request_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, client TEXT, model TEXT,
            provider TEXT, status_code INTEGER NOT NULL, latency_ms REAL NOT NULL,
            prompt_tokens INTEGER, completion_tokens INTEGER, total_tokens INTEGER,
            failed_attempts TEXT NOT NULL)"""
    )
    old.execute("INSERT INTO request_events VALUES ('old','t','c','m','p',200,1,1,1,2,'[]')")
    old.commit()
    old.close()

    log = EventLog(path, queue_size=10, batch_size=10)
    await log.start()
    log.record(RequestEvent(cache="hit"))
    await log.close()
    rows = sqlite3.connect(path).execute("SELECT cache FROM request_events ORDER BY rowid")
    assert rows.fetchall() == [(None,), ("hit",)]
