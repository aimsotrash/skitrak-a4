"""D4: the model's breaker opens on a failure rate over a time window, not on N failures in a row."""
import asyncio

import pytest

from skitrak_concierge import config, llm
from skitrak_concierge.resilience import CircuitBreaker


def _rate_breaker(**kw):
    options = dict(policy="rate", failure_rate=0.7, min_calls=10, window_ms=10000)
    options.update(kw)
    return CircuitBreaker("llm", failures=5, open_ms=1000, **options)


async def _call(breaker, failed):
    token = await breaker.allow()
    if failed:
        await breaker.record_failure(token)
    else:
        await breaker.record_success(token)


async def test_does_not_open_before_min_calls():
    breaker = _rate_breaker()
    for _ in range(9):
        await _call(breaker, failed=True)
    assert breaker.state == "closed"        # 5-in-a-row would already be open
    await _call(breaker, failed=True)
    assert breaker.state == "open"


async def test_opens_at_seventy_percent():
    breaker = _rate_breaker()
    for failed in [1, 1, 0, 1, 1, 0, 1, 1, 0, 1]:   # 7 of 10 failed
        await _call(breaker, bool(failed))
    assert breaker.state == "open"


async def test_stays_closed_at_forty_percent():
    # the slow-tail profile: 4 in 10 attempts time out
    breaker = _rate_breaker()
    for i in range(200):
        await _call(breaker, failed=(i % 5 < 2))
    assert breaker.state == "closed"
    assert breaker.trips == 0


async def test_a_success_does_not_reset_the_count():
    # never 5 failures in a row, but 8 of 10 failed: the old policy would stay closed
    breaker = _rate_breaker()
    for failed in [1, 1, 1, 0, 1, 1, 1, 0, 1, 1]:
        await _call(breaker, bool(failed))
    assert breaker.state == "open"


async def test_old_outcomes_drop_out_of_the_window():
    breaker = _rate_breaker(min_calls=3, window_ms=50)
    for _ in range(2):
        await _call(breaker, failed=True)
    await asyncio.sleep(0.06)               # those two are now older than the window
    await _call(breaker, failed=True)
    assert breaker.state == "closed"
    for _ in range(2):
        await _call(breaker, failed=True)
    assert breaker.state == "open"


async def test_the_window_starts_fresh_after_recovering():
    breaker = CircuitBreaker("llm", failures=5, open_ms=20, policy="rate",
                             failure_rate=0.7, min_calls=3, window_ms=10000)
    for _ in range(3):
        await _call(breaker, failed=True)
    assert breaker.state == "open"
    await asyncio.sleep(0.03)
    await _call(breaker, failed=False)      # the probe succeeds
    assert breaker.state == "closed"
    assert breaker.snapshot()["windowCalls"] == 0
    for _ in range(2):                      # below min_calls again
        await _call(breaker, failed=True)
    assert breaker.state == "closed"


async def test_snapshot_reports_the_window():
    breaker = _rate_breaker()
    for failed in [1, 0, 0, 0]:
        await _call(breaker, bool(failed))
    snap = breaker.snapshot()
    assert snap["policy"] == "rate"
    assert snap["windowCalls"] == 4
    assert snap["windowFailureRate"] == 0.25


def test_the_model_breaker_uses_the_configured_policy():
    assert llm.breaker.policy == config.LLM_BREAKER_POLICY
    assert llm.breaker.failure_rate == config.LLM_BREAKER_FAILURE_RATE


def test_an_unknown_policy_is_rejected():
    with pytest.raises(ValueError):
        CircuitBreaker("llm", failures=5, open_ms=1000, policy="sometimes")