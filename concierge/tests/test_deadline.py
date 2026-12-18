"""Bug 1: a call must never run past the deadline it was given, however many attempts it has."""
import asyncio
import time

import pytest

from skitrak_concierge.resilience import CircuitBreaker, TransientError, call_with_retry


async def test_retries_stop_at_the_deadline_instead_of_running_past_it():
    deadline = time.monotonic() + 0.30
    calls = {"n": 0}

    async def slow_model():
        calls["n"] += 1
        await asyncio.sleep(max(0.0, min(1.0, deadline - time.monotonic())))
        raise TransientError("model timed out")

    started = time.monotonic()
    with pytest.raises(TransientError):
        await call_with_retry(slow_model, attempts=3, base_ms=10, deadline=deadline)
    assert time.monotonic() - started < 0.40   # before the fix: ~0.9 s
    assert calls["n"] == 1                     # no time left for a second attempt


async def test_a_retry_after_longer_than_the_time_left_is_not_slept():
    deadline = time.monotonic() + 0.20

    async def rate_limited():
        raise TransientError("429", 429, retry_after_ms=3000)

    started = time.monotonic()
    with pytest.raises(TransientError):
        await call_with_retry(rate_limited, attempts=3, base_ms=10, deadline=deadline)
    assert time.monotonic() - started < 0.25   # gives up now instead of sleeping 3 s


async def test_running_out_of_time_is_not_counted_as_a_breaker_failure():
    breaker = CircuitBreaker("llm", failures=2, open_ms=1000)
    deadline = time.monotonic() + 0.05

    async def fails_once():
        await asyncio.sleep(0.06)
        raise TransientError("model timed out")

    with pytest.raises(TransientError):
        await call_with_retry(fails_once, attempts=3, base_ms=10, breaker=breaker, deadline=deadline)
    assert breaker.failures == 1               # the one real timeout, not the skipped retries
    assert breaker.state == "closed"