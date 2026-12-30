"""
Turns text into vectors, using a model that runs in its own process.

Why a separate process: PyTorch and FAISS each bundle their own OpenMP threading
library, and loading both into one process on macOS can crash it. Isolation also
means a crash in the model costs us the cache, not the gateway, and embedding
work never competes with request handling.

Don't import FAISS here: the child process imports this module.
"""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import threading
from concurrent.futures import BrokenExecutor, ProcessPoolExecutor
from typing import Protocol

import numpy as np

# If embedding is slow or backed up, calling the provider is the better option.
EMBED_TIMEOUT_SECONDS = 1.0


class Embedder(Protocol):
    dimension: int

    async def embed(self, text: str) -> np.ndarray | None:
        """Return a unit-length vector, or None if the text is too long to embed."""

    def close(self) -> None: ...


_model = None  # set only inside the child process


def _exit_with_parent() -> None:
    # If the gateway is force-killed it can't stop us, and the model would stay
    # in memory forever.
    multiprocessing.parent_process().join()
    os._exit(0)


def _load_model(model_name: str) -> None:
    global _model
    # Ctrl+C reaches the child too; let the parent decide when it stops.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    threading.Thread(target=_exit_with_parent, daemon=True).start()
    from sentence_transformers import SentenceTransformer

    _model = SentenceTransformer(model_name, device="cpu")


def _embed(text: str) -> np.ndarray | None:
    # The model silently ignores text past its limit, so two long prompts that
    # differ only at the end would look identical. Refuse them instead. The
    # length check avoids tokenizing huge texts just to reject them.
    limit = _model.max_seq_length
    if len(text) > limit * 20 or len(_model.tokenizer(text)["input_ids"]) > limit:
        return None
    return _model.encode(text, normalize_embeddings=True, show_progress_bar=False)


class ProcessEmbedder:
    def __init__(self, model_name: str) -> None:
        self._model_name = model_name
        self._executor = self._new_executor()
        self.dimension = 0  # known once start() has loaded the model

    def _new_executor(self) -> ProcessPoolExecutor:
        return ProcessPoolExecutor(
            max_workers=1,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_load_model,
            initargs=(self._model_name,),
        )

    async def start(self) -> None:
        """Load the model now, so problems show at startup and requests don't wait."""
        self.dimension = (await self._run("warm up")).shape[0]

    async def embed(self, text: str) -> np.ndarray | None:
        return await asyncio.wait_for(self._run(text), EMBED_TIMEOUT_SECONDS)

    async def _run(self, text: str) -> np.ndarray | None:
        executor = self._executor
        try:
            return await asyncio.get_running_loop().run_in_executor(executor, _embed, text)
        except BrokenExecutor:
            # The child died. Replace it once, even if several requests notice.
            if self._executor is executor:
                self._executor = self._new_executor()
            raise

    def close(self) -> None:
        self._executor.shutdown(wait=True, cancel_futures=True)
