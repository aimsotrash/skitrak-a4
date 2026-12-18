"""Bugs 2 and 3: the breaker must never jam, and old results must not change its state."""
import asyncio

import pytest

from skitrak_concierge.resilience import (BreakerOpen, CircuitBreaker, PermanentError,
                                          TransientError, call_with_retry)


async def _open(breaker):
    async def down():
        raise TransientError("model timed out")
    for _ in range(breaker.failures_to_open):
        with pytest.raises(TransientError):
            await call_with_retry(down, attempts=1, base_ms=1, breaker=breaker)
    assert breaker.state == "open"


async def _healthy():
    return "ok"


async def test_a_probe_that_gets_a_permanent_error_does_not_jam_the_breaker():
    # bug 2: the half-open probe got a 400, its slot was never released, and every later call
    # was refused until the process restarted
    breaker = CircuitBreaker("llm", failures=1, open_ms=20)
    await _open(breaker)
    await asyncio.sleep(0.03)

    async def bad_request():
        raise PermanentError("400 bad request", 400)

    with pytest.raises(PermanentError):
        await call_with_retry(bad_request, attempts=1, base_ms=1, breaker=breaker)   # the probe
    assert await call_with_retry(_healthy, attempts=1, base_ms=1, breaker=breaker) == "ok"
    assert breaker.state == "closed"


async def test_a_cancelled_probe_does_not_jam_the_breaker():
    breaker = CircuitBreaker("llm", failures=1, open_ms=20)
    await _open(breaker)
    await asyncio.sleep(0.03)

    async def hangs():
        await asyncio.sleep(10)

    probe = asyncio.create_task(call_with_retry(hangs, attempts=1, base_ms=1, breaker=breaker))
    await asyncio.sleep(0.01)                      # the probe is now in flight
    probe.cancel()
    with pytest.raises(asyncio.CancelledError):
        await probe
    assert await call_with_retry(_healthy, attempts=1, base_ms=1, breaker=breaker) == "ok"


async def test_a_success_from_before_the_breaker_opened_does_not_close_it():
    # bug 3: a healthy call that started before the trip came back and closed the breaker at once
    breaker = CircuitBreaker("llm", failures=2, open_ms=5000)
    old = await breaker.allow()                    # starts while the breaker is closed
    for _ in range(2):
        token = await breaker.allow()
        await breaker.record_failure(token)
    assert breaker.state == "open"

    await breaker.record_success(old)              # the straggler returns fine
    assert breaker.state == "open"                 # the 5 s window is not cut short
    assert breaker.snapshot()["staleResults"] == 1
    with pytest.raises(BreakerOpen):
        await breaker.allow()


async def test_a_failure_from_before_the_probe_does_not_reopen_the_breaker():
    breaker = CircuitBreaker("llm", failures=1, open_ms=20)
    old = await breaker.allow()
    await breaker.record_failure(await breaker.allow())
    assert breaker.state == "open"
    await asyncio.sleep(0.03)
    probe = await breaker.allow()                  # window over: half-open, probe admitted
    assert breaker.state == "half_open"

    await breaker.record_failure(old)              # a straggler from before the trip
    assert breaker.state == "half_open"            # only the probe's own result decides
    await breaker.record_success(probe)
    assert breaker.state == "closed"