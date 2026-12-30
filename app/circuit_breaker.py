"""
In-memory per-provider circuit breaker with closed, open, and half-open states.

In HALF_OPEN, only one trial request is permitted in flight at a time so
concurrent callers cannot stampede a recovering upstream provider.
"""

from __future__ import annotations

import threading
import time
from enum import Enum
from typing import Callable


class BreakerState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreaker:
    """Three-state circuit breaker with an injectable clock for deterministic tests."""

    def __init__(
        self,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if cooldown_seconds <= 0:
            raise ValueError("cooldown_seconds must be > 0")

        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock

        self._lock = threading.Lock()
        self.state = BreakerState.CLOSED
        self.failure_count = 0
        self.last_failure_time: float | None = None
        # Ensures only a single trial request enters HALF_OPEN at once.
        self._half_open_in_flight = False

    def allow_request(self) -> bool:
        """Return True if a request should attempt this provider right now."""
        with self._lock:
            if self.state == BreakerState.CLOSED:
                return True

            if self.state == BreakerState.OPEN:
                if (
                    self.last_failure_time is not None
                    and (self._clock() - self.last_failure_time) >= self.cooldown_seconds
                ):
                    self.state = BreakerState.HALF_OPEN
                    self._half_open_in_flight = True
                    return True
                return False

            # HALF_OPEN: allow exactly one trial request at a time.
            if not self._half_open_in_flight:
                self._half_open_in_flight = True
                return True
            return False

    def record_success(self) -> None:
        """Reset failure tracking and close the circuit."""
        with self._lock:
            self.state = BreakerState.CLOSED
            self.failure_count = 0
            self.last_failure_time = None
            self._half_open_in_flight = False

    def record_failure(self) -> None:
        """Record an upstream failure and open the circuit if threshold is reached."""
        with self._lock:
            self.last_failure_time = self._clock()
            if self.state == BreakerState.HALF_OPEN:
                self.state = BreakerState.OPEN
                self._half_open_in_flight = False
                return

            self.failure_count += 1
            if self.failure_count >= self.failure_threshold:
                self.state = BreakerState.OPEN
                self._half_open_in_flight = False

    def release_trial(self) -> None:
        """Release the half-open trial slot if a trial request aborted unexpectedly."""
        with self._lock:
            if self.state == BreakerState.HALF_OPEN:
                self._half_open_in_flight = False
