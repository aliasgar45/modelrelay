"""Unit tests for the CircuitBreaker state machine using a fake clock."""

from __future__ import annotations

from app.circuit_breaker import BreakerState, CircuitBreaker
from tests.conftest import FakeClock


def test_starts_closed(fake_clock: FakeClock) -> None:
    cb = CircuitBreaker(failure_threshold=3, cooldown_seconds=30.0, clock=fake_clock)
    assert cb.state == BreakerState.CLOSED
    assert cb.failure_count == 0
    assert cb.allow_request() is True


def test_opens_after_threshold_failures(fake_clock: FakeClock) -> None:
    cb = CircuitBreaker(failure_threshold=3, cooldown_seconds=30.0, clock=fake_clock)

    cb.record_failure()
    assert cb.state == BreakerState.CLOSED
    assert cb.allow_request() is True

    cb.record_failure()
    assert cb.state == BreakerState.CLOSED
    assert cb.allow_request() is True

    cb.record_failure()
    assert cb.state == BreakerState.OPEN
    assert cb.allow_request() is False


def test_success_resets_failure_count(fake_clock: FakeClock) -> None:
    cb = CircuitBreaker(failure_threshold=3, cooldown_seconds=30.0, clock=fake_clock)

    cb.record_failure()
    cb.record_failure()
    assert cb.failure_count == 2

    cb.record_success()
    assert cb.state == BreakerState.CLOSED
    assert cb.failure_count == 0

    # Needs a full 3 more failures to trip.
    cb.record_failure()
    cb.record_failure()
    assert cb.state == BreakerState.CLOSED


def test_open_to_half_open_after_cooldown(fake_clock: FakeClock) -> None:
    cb = CircuitBreaker(failure_threshold=2, cooldown_seconds=10.0, clock=fake_clock)

    cb.record_failure()
    cb.record_failure()
    assert cb.state == BreakerState.OPEN
    assert cb.allow_request() is False

    fake_clock.advance(9.9)
    assert cb.state == BreakerState.OPEN
    assert cb.allow_request() is False

    fake_clock.advance(0.1)
    assert cb.allow_request() is True
    assert cb.state == BreakerState.HALF_OPEN


def test_half_open_allows_only_one_trial_at_a_time(fake_clock: FakeClock) -> None:
    cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=10.0, clock=fake_clock)
    cb.record_failure()
    assert cb.state == BreakerState.OPEN

    fake_clock.advance(10.0)
    # First caller gets the single trial slot.
    assert cb.allow_request() is True
    assert cb.state == BreakerState.HALF_OPEN

    # Concurrent second caller must be rejected while trial is in flight.
    assert cb.allow_request() is False
    assert cb.allow_request() is False


def test_half_open_success_closes_circuit(fake_clock: FakeClock) -> None:
    cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=10.0, clock=fake_clock)
    cb.record_failure()

    fake_clock.advance(10.0)
    assert cb.allow_request() is True
    assert cb.state == BreakerState.HALF_OPEN

    cb.record_success()
    assert cb.state == BreakerState.CLOSED
    assert cb.failure_count == 0
    assert cb.allow_request() is True
    assert cb.allow_request() is True


def test_half_open_failure_reopens_and_restarts_cooldown(fake_clock: FakeClock) -> None:
    cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=10.0, clock=fake_clock)
    cb.record_failure()

    fake_clock.advance(10.0)
    assert cb.allow_request() is True
    assert cb.state == BreakerState.HALF_OPEN

    fake_clock.advance(2.0)
    cb.record_failure()
    assert cb.state == BreakerState.OPEN
    assert cb.allow_request() is False

    # Must wait a full 10s from the failed trial before another trial is permitted.
    fake_clock.advance(9.5)
    assert cb.allow_request() is False

    fake_clock.advance(0.5)
    assert cb.allow_request() is True
    assert cb.state == BreakerState.HALF_OPEN


def test_release_trial_frees_slot_if_aborted(fake_clock: FakeClock) -> None:
    cb = CircuitBreaker(failure_threshold=1, cooldown_seconds=10.0, clock=fake_clock)
    cb.record_failure()

    fake_clock.advance(10.0)
    assert cb.allow_request() is True
    assert cb.allow_request() is False

    cb.release_trial()
    assert cb.state == BreakerState.HALF_OPEN
    assert cb.allow_request() is True
    assert cb.allow_request() is False
