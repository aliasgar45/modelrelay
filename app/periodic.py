"""Runs a blocking function in the background at a fixed interval."""

from __future__ import annotations

import asyncio
import logging
from typing import Callable

logger = logging.getLogger(__name__)


class PeriodicTask:
    def __init__(self, name: str, every_seconds: float, function: Callable[[], None]) -> None:
        self._name = name
        self._every_seconds = every_seconds
        self._function = function
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self._function)
            except Exception:
                # Keep going: a task that dies quietly is worse than a noisy one.
                logger.exception("%s failed", self._name)
            await asyncio.sleep(self._every_seconds)
