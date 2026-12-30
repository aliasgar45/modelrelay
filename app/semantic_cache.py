"""
Semantic cache: reuse an answer when a new question means the same as an old one.

Only the last user message is compared by meaning. Everything else (client,
model, settings, earlier messages) must match exactly, so an answer can never
cross between clients or conversations.

Entries live in this process's memory only: prompts and replies are never
written to disk.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable

import numpy as np

from app.embedder import Embedder

if TYPE_CHECKING:
    import faiss

logger = logging.getLogger(__name__)


NEGATIONS = {"no", "not", "never", "none", "neither", "nor", "without", "cannot"}
# How many close entries to consider before giving up.
CANDIDATES = 5


@dataclass(frozen=True)
class CacheQuery:
    """A cacheable request, ready to look up or store."""

    context: str
    question: str
    vector: np.ndarray


@dataclass(frozen=True)
class CacheHit:
    body: bytes
    similarity: float


@dataclass
class _Entry:
    context: str
    question: str
    body: bytes
    expires_at: float


def split_request(client: str, payload: dict[str, Any]) -> tuple[str, str] | None:
    """
    Split a request into (question, context hash), or None if it isn't cacheable.

    The context covers every other field, including ones we don't recognise, so
    an unfamiliar setting causes a miss rather than a wrong answer.
    """
    if any(payload.get(k) for k in ("tools", "functions")) or payload.get("n") not in (None, 1):
        return None
    messages = payload["messages"]
    if not messages or messages[-1]["role"] != "user":
        return None
    # Non-string content means images or tool calls.
    if any(not isinstance(m.get("content"), str) or m.get("tool_calls") for m in messages):
        return None
    question = messages[-1]["content"].strip()
    if not question:
        return None

    last_without_text = {k: v for k, v in messages[-1].items() if k != "content"}
    rest = {**payload, "messages": [*messages[:-1], last_without_text]}
    context = json.dumps([client, rest], sort_keys=True)
    return question, hashlib.sha256(context.encode()).hexdigest()


def may_share_answer(a: str, b: str) -> bool:
    """
    Reject pairs that embeddings score as near-identical but that differ in ways
    which usually change the answer. Run evals/semantic_cache_eval.py to see why.
    """
    first, second = _words(a), _words(b)
    if first == second:
        return True
    return (
        # Numbers and symbols: "10 USD" / "100 USD", "C++" / "C#"
        _exact_terms(first) == _exact_terms(second)
        # "include" / "not include"
        and _count_negations(first) == _count_negations(second)
        # Same words, new order: "USD to EUR" / "EUR to USD"
        and sorted(first) != sorted(second)
    )


def _words(text: str) -> list[str]:
    words = (w.strip(".,;:?!\"'()") for w in text.lower().replace("\u2019", "'").split())
    return [w for w in words if w]


def _exact_terms(words: list[str]) -> list[str]:
    return [w for w in words if not re.sub("['-]", "", w).isalpha()]


def _count_negations(words: list[str]) -> int:
    return sum(w in NEGATIONS or w.endswith("n't") for w in words)


def is_complete_answer(body: bytes) -> bool:
    """True for one finished text reply. Cut-off or tool replies must not be reused."""
    try:
        [choice] = json.loads(body)["choices"]
        content = choice["message"]["content"]
        return (
            choice["finish_reason"] == "stop"
            and isinstance(content, str)
            and bool(content.strip())
            and not choice["message"].get("tool_calls")
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


class SemanticCache:
    def __init__(
        self,
        embedder: Embedder,
        threshold: float,
        ttl_seconds: float,
        max_entries: int,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        # Not a top-level import: the embedder's child process may re-import this
        # module, and FAISS must never load there (see app/embedder.py).
        import faiss

        self._faiss = faiss
        self._embedder = embedder
        self.threshold = threshold
        self._ttl_seconds = ttl_seconds
        self._max_entries = max_entries
        self._clock = clock
        # One small index per context: a search can only ever see its own
        # client's entries. Ordered from least to most recently used.
        self._indexes: dict[str, faiss.Index] = {}
        self._entries: OrderedDict[int, _Entry] = OrderedDict()
        self._next_id = 0

    def __len__(self) -> int:
        return len(self._entries)

    async def prepare(self, client: str, payload: dict[str, Any]) -> CacheQuery | None:
        """Embed a request's question, or return None if it shouldn't be cached."""
        parts = split_request(client, payload)
        if parts is None:
            return None
        question, context = parts
        try:
            vector = await self._embedder.embed(question)
        except Exception as exc:
            # The cache is an optimisation: if it is slow or broken, just call
            # the provider.
            logger.warning("Embedding failed, skipping cache: %s", type(exc).__name__)
            return None
        if vector is None:
            return None
        return CacheQuery(context, question, np.asarray(vector, dtype=np.float32).reshape(1, -1))

    # lookup and store contain no `await`, so they can't interleave.

    def lookup(self, query: CacheQuery) -> CacheHit | None:
        index = self._indexes.get(query.context)
        if index is None:
            return None
        # Inner product of unit vectors is cosine similarity, best match first.
        similarities, ids = index.search(query.vector, min(CANDIDATES, index.ntotal))
        for similarity, entry_id in zip(similarities[0].tolist(), ids[0].tolist()):
            if similarity < self.threshold:
                return None
            entry = self._entries[entry_id]
            if entry.expires_at <= self._clock():
                self._remove(entry_id)
            elif may_share_answer(query.question, entry.question):
                self._entries.move_to_end(entry_id)
                return CacheHit(entry.body, similarity)
        return None

    def store(self, query: CacheQuery, body: bytes) -> None:
        """Save a provider's response, unless it is cut off or not plain text."""
        if not is_complete_answer(body):
            return
        while len(self._entries) >= self._max_entries:
            self._remove(next(iter(self._entries)))  # least recently used
        index = self._indexes.get(query.context)
        if index is None:
            index = self._faiss.IndexIDMap(
                self._faiss.IndexFlatIP(self._embedder.dimension)
            )
            self._indexes[query.context] = index
        entry_id = self._next_id
        self._next_id += 1
        index.add_with_ids(query.vector, np.array([entry_id], dtype=np.int64))
        self._entries[entry_id] = _Entry(
            query.context, query.question, body, self._clock() + self._ttl_seconds
        )

    def close(self) -> None:
        self._embedder.close()

    def _remove(self, entry_id: int) -> None:
        entry = self._entries.pop(entry_id)
        index = self._indexes[entry.context]
        index.remove_ids(np.array([entry_id], dtype=np.int64))
        if index.ntotal == 0:
            del self._indexes[entry.context]
