"""the numbers the resilience evidence is built from."""
import asyncio
import importlib.util
import pathlib
import time

import httpx
import pytest

from skitrak_concierge import llm, metrics
from skitrak_concierge.resilience import (CircuitBreaker, PermanentError, TransientError,
                                          call_with_retry)


async def test_each_state_change_is_recorded_with_the_numbers_behind_it():
    seen = []
    breaker = CircuitBreaker("llm", failures=5, open_ms=20, policy="rate",
                             failure_rate=0.7, min_calls=3, window_ms=10000)
    breaker.on_transition = lambda name, change: seen.append(change)
    for _ in range(3):
        await breaker.record_failure(await breaker.allow())
    await asyncio.sleep(0.03)
    await breaker.record_success(await breaker.allow())   # probe succeeds

    steps = [(c["from"], c["to"]) for c in breaker.snapshot()["transitions"]]
    assert steps == [("closed", "open"), ("open", "half_open"), ("half_open", "closed")]
    opened = breaker.transitions[0]
    assert opened["windowCalls"] == 3 and opened["windowFailureRate"] == 1.0
    assert seen == list(breaker.transitions)


async def test_retries_skipped_for_lack_of_time_are_reported():
    reasons = []

    async def rate_limited():
        raise TransientError("429", 429, retry_after_ms=3000)

    with pytest.raises(TransientError):
        await call_with_retry(rate_limited, attempts=3, base_ms=10,
                              deadline=time.monotonic() + 0.2, on_give_up=reasons.append)

    deadline = time.monotonic() + 0.1

    async def slow():
        await asyncio.sleep(max(0.0, deadline - time.monotonic()))
        raise TransientError("timed out")

    with pytest.raises(TransientError):
        await call_with_retry(slow, attempts=3, base_ms=10, deadline=deadline,
                              on_give_up=reasons.append)
    assert reasons == ["retryAfterTooLong", "noTimeForRetry"]


def _client(status, body):
    def handler(request):
        return httpx.Response(status, json=body)
    return httpx.AsyncClient(transport=httpx.MockTransport(handler), base_url="https://api.example.com")


async def test_a_rejected_request_is_counted_as_a_permanent_error(monkeypatch):
    monkeypatch.setattr(llm, "_client", _client(401, {"error": {"message": "bad key"}}))
    llm.breaker._state, llm.breaker._consecutive_failures = "closed", 0
    before = metrics.counters.get("llm.permanentError")
    with pytest.raises(PermanentError):
        await llm.chat(messages=[{"role": "user", "content": "hi"}])
    assert metrics.counters.get("llm.permanentError") == before + 1


async def test_attempts_per_call_are_counted(monkeypatch):
    ok = {"choices": [{"message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    monkeypatch.setattr(llm, "_client", _client(200, ok))
    llm.breaker._state, llm.breaker._consecutive_failures = "closed", 0
    before = metrics.counters.get("llm.attempts.1")
    await llm.chat(messages=[{"role": "user", "content": "hi"}])
    assert metrics.counters.get("llm.attempts.1") == before + 1


def test_the_breaker_sampler_turns_worker_metrics_into_a_row():
    path = pathlib.Path(__file__).parent.parent / "scripts" / "breaker_sampler.py"
    spec = importlib.util.spec_from_file_location("breaker_sampler", path)
    sampler = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sampler)
    payload = {"worker": "w1",
               "breakers": {"llm": {"state": "open", "windowCalls": 12, "windowFailureRate": 0.75,
                                    "trips": 2, "rejected": 40}},
               "counters": {"llm.ok": 100, "llm.timeout": 30, "agent.fallbackAnswer": 7}}
    row = sampler.build_row(12.34, payload)
    assert row["t_s"] == 12.3 and row["worker"] == "w1" and row["state"] == "open"
    assert row["window_failure_rate"] == 0.75 and row["trips"] == 2
    assert row["llm_ok"] == 100 and row["llm_timeout"] == 30 and row["fallback_answers"] == 7
    assert row["llm_rate_limited"] == 0          # missing counters read as zero
    assert list(row) == sampler.COLUMNS