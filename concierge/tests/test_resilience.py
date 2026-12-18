"""Timeouts, backoff, Retry-After and the circuit breaker."""

import asyncio

import pytest

from skitrak_concierge import config
from skitrak_concierge.resilience import (BreakerOpen, CircuitBreaker, PermanentError,
                                          TransientError, backoff_ms, call_with_retry)


@pytest.mark.asyncio
async def test_breaker_opens_after_consecutive_failures_and_then_refuses():
    breaker = CircuitBreaker("test", failures=3, open_ms=50)
    for _ in range(3):
        await breaker.allow()
        await breaker.record_failure()
    assert breaker.state == "open"
    with pytest.raises(BreakerOpen):
        await breaker.allow()
    assert breaker.rejected == 1
    assert breaker.trips == 1


@pytest.mark.asyncio
async def test_a_success_resets_the_failure_run():
    # consecutive, not cumulative: an endpoint that fails one call in four is not down
    breaker = CircuitBreaker("test", failures=3, open_ms=50)
    for _ in range(2):
        await breaker.allow()
        await breaker.record_failure()
    await breaker.allow()
    await breaker.record_success()
    await breaker.allow()
    await breaker.record_failure()
    assert breaker.state == "closed"


@pytest.mark.asyncio
async def test_half_open_lets_one_probe_through_and_a_failed_probe_reopens_it():
    breaker = CircuitBreaker("test", failures=1, open_ms=20, half_open_probes=1)
    await breaker.allow()
    await breaker.record_failure()
    await asyncio.sleep(0.03)
    await breaker.allow()                      # the probe
    assert breaker.state == "half_open"
    with pytest.raises(BreakerOpen):           # nothing else gets through while it is in flight
        await breaker.allow()
    await breaker.record_failure()
    assert breaker.state == "open"
    assert breaker.trips == 2


@pytest.mark.asyncio
async def test_half_open_probe_that_succeeds_closes_the_breaker():
    breaker = CircuitBreaker("test", failures=1, open_ms=20)
    await breaker.allow()
    await breaker.record_failure()
    await asyncio.sleep(0.03)
    await breaker.allow()
    await breaker.record_success()
    assert breaker.state == "closed"


@pytest.mark.asyncio
async def test_permanent_errors_are_not_retried_and_do_not_open_the_breaker():
    # a 400 is our bug. retrying it wastes a worker's time and counting it as a dependency failure
    # would trip the breaker on a dependency that is perfectly healthy
    breaker = CircuitBreaker("test", failures=2, open_ms=50)
    calls = {"n": 0}

    async def operation():
        calls["n"] += 1
        raise PermanentError("bad request", 400)

    for _ in range(3):
        with pytest.raises(PermanentError):
            await call_with_retry(operation, attempts=3, base_ms=1, breaker=breaker)
    assert calls["n"] == 3                     # one per call, never retried
    assert breaker.state == "closed"


@pytest.mark.asyncio
async def test_transient_errors_are_retried_up_to_the_attempt_limit():
    calls = {"n": 0}

    async def operation():
        calls["n"] += 1
        if calls["n"] < 3:
            raise TransientError("503")
        return "ok"

    assert await call_with_retry(operation, attempts=3, base_ms=1) == "ok"
    assert calls["n"] == 3


@pytest.mark.asyncio
async def test_retry_after_is_honoured_instead_of_the_backoff_and_is_clamped():
    """A 429 says how long to wait. Waiting less hammers a rate limiter that is already saying no;
    waiting the full hour some services ask for would hold a worker hostage, hence the clamp."""
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    calls = {"n": 0}

    async def operation():
        calls["n"] += 1
        if calls["n"] == 1:
            raise TransientError("429", 429, retry_after_ms=60000)
        return "ok"

    import skitrak_concierge.resilience as resilience
    original = resilience.asyncio.sleep
    resilience.asyncio.sleep = fake_sleep
    try:
        assert await call_with_retry(operation, attempts=2, base_ms=1, max_retry_after_ms=3000) == "ok"
    finally:
        resilience.asyncio.sleep = original
    assert slept == [3.0]                      # the 60 s the server asked for, clamped to 3 s


def test_backoff_is_exponential_with_full_jitter():
    # full jitter, so workers that all failed at the same instant do not all retry at the same
    # instant and arrive as a convoy
    for attempt in range(4):
        samples = [backoff_ms(attempt, base_ms=100) for _ in range(200)]
        assert all(0 <= s <= 100 * 2 ** attempt for s in samples)
        assert len(set(round(s) for s in samples)) > 1
    assert backoff_ms(20, base_ms=100, cap_ms=5000) <= 5000


@pytest.mark.asyncio
async def test_a_breaker_adopts_a_peers_open_without_paying_its_own_failures():
    """The fix for a per-process breaker.

    Two workers, one sick dependency. Worker A discovers it the expensive way - five consecutive
    timeouts. Worker B must not have to repeat that: with N workers a per-process breaker costs the
    fleet N x failures_to_open full timeouts to learn one fact, which is fine at one worker and
    wrong at twenty.
    """
    published = []
    worker_a = CircuitBreaker("llm", failures=3, open_ms=200)
    worker_a.on_open = lambda name, open_ms: published.append((name, open_ms))
    worker_b = CircuitBreaker("llm", failures=3, open_ms=200)

    for _ in range(3):
        await worker_a.allow()
        await worker_a.record_failure()

    assert worker_a.state == "open"
    assert published == [("llm", 200)], "opening locally has to tell the peers"

    # B has not failed even once
    assert worker_b.failures == 0
    await worker_b.adopt_open(remaining_ms=200)

    assert worker_b.state == "open"
    assert worker_b.adopted == 1
    assert worker_b.failures == 0, "adopting must not fabricate failures it never saw"
    with pytest.raises(BreakerOpen):
        await worker_b.allow()


@pytest.mark.asyncio
async def test_adopting_does_not_extend_the_outage_past_the_discoverers_window():
    """Carrying the remaining window over, rather than restarting it.

    If each adopter restarted the full open window, a breaker would stay open for open_ms *after
    the last worker heard about it* instead of after it was opened - and with workers syncing on a
    timer that ratchets the outage longer every sync. The adopter must reopen at the same instant
    the discoverer would have.
    """
    late = CircuitBreaker("llm", failures=3, open_ms=200)
    await late.adopt_open(remaining_ms=40)         # discovered 160 ms ago elsewhere

    assert late.state == "open"
    assert late.snapshot()["reopensInMs"] <= 40

    await asyncio.sleep(0.06)
    await late.allow()                              # window is over: the probe goes through
    assert late.state == "half_open"


@pytest.mark.asyncio
async def test_an_expired_peer_window_is_not_adopted_at_all():
    breaker = CircuitBreaker("llm", failures=3, open_ms=200)
    await breaker.adopt_open(remaining_ms=0)
    assert breaker.state == "closed"
    assert breaker.adopted == 0
