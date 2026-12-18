"""Timeouts, retry with exponential backoff, and a circuit breaker.

One copy, used by both kinds of downstream call the concierge makes - the SkiTrak tools and the
model - with different settings, because they fail differently. A tool call is milliseconds against
a service with its own bulkhead; a model call is seconds and the thing most likely to go wrong is
that it takes far too long rather than that it errors. The breaker is what separates "this request
failed" from "this dependency is down": the first is worth a retry, the second means every retry is
just more load on something that is already hurting, and the right move is to stop asking and fall
back.

Modelled on consumer-v3/src/main/java/CircuitBreaker.java (assignment 3), with the half-open probe
made explicit: after BREAKER_OPEN_MS one call is let through, and only its result decides whether
the breaker closes again or stays open for another window.
"""

import asyncio
import random
import time
from collections import deque
from typing import Awaitable, Callable, Optional, TypeVar

T = TypeVar("T")


class TransientError(Exception):
    """Worth trying again: a timeout, a connection error, a 5xx, or a 429.

    retry_after_ms is set when the response told us how long to wait (a 429's Retry-After). The
    assignment asks for that header to be respected, and it matters: backing off for the interval
    the server asked for is the difference between a rate limiter that recovers and one that is
    held open by the retries themselves.
    """

    def __init__(self, message: str, status: Optional[int] = None, retry_after_ms: Optional[int] = None):
        super().__init__(message)
        self.status = status
        self.retry_after_ms = retry_after_ms


class PermanentError(Exception):
    """Not worth trying again: a 4xx that is not 429, or a response we cannot parse."""

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        self.status = status


class BreakerOpen(Exception):
    """The breaker refused the call. The caller falls back; it does not retry."""

    def __init__(self, name: str, reopens_in_ms: int):
        super().__init__(f"circuit breaker '{name}' is open, retry in {reopens_in_ms} ms")
        self.name = name
        self.reopens_in_ms = reopens_in_ms


CLOSED, OPEN, HALF_OPEN = "closed", "open", "half_open"


class CircuitBreaker:
    """Circuit breaker: closed -> open -> half-open after open_ms -> closed or open again.

    Two policies decide when a closed breaker opens:
      consecutive  N failures in a row (the original behaviour, still the constructor default)
      rate         at least failure_rate of the calls in the last window_ms failed, once there
                   are min_calls of them. Under concurrency this is far less noisy than counting
                   failures in a row, where any success from another call resets the count.

    allow() returns the breaker's generation (bumped on every state change). Results reported
    with an old generation are counted as stale and don't change the state. Calls that end
    without a verdict (4xx, cancelled) must call release() so a half-open probe slot is freed.
    """

    def __init__(self, name: str, failures: int, open_ms: int, half_open_probes: int = 1,
                 policy: str = "consecutive", failure_rate: float = 0.7, min_calls: int = 10,
                 window_ms: int = 10000):
        if policy not in ("consecutive", "rate"):
            raise ValueError(f"unknown breaker policy: {policy}")
        self.name = name
        self.policy = policy
        self.failure_rate = failure_rate
        self.min_calls = min_calls
        self.window_ms = window_ms
        self._window: deque = deque()  # (time, failed) for the rate policy, closed state only
        self.failures_to_open = failures
        self.open_ms = open_ms
        self.half_open_probes = half_open_probes
        self._state = CLOSED
        self._consecutive_failures = 0
        self._opened_at = 0.0
        self._probes_in_flight = 0
        self._generation = 0
        self._lock = asyncio.Lock()
        # metrics
        self.trips = 0
        self.rejected = 0
        self.successes = 0
        self.failures = 0
        self.stale_results = 0
        self.adopted = 0  # opened because another process reported the dependency down
        # callback(name, open_ms) when this breaker opens, used to notify other processes
        self.on_open: Optional[Callable[[str, int], None]] = None
        # last state changes, with the numbers behind each one (for logs and the timeline graph)
        self.transitions: deque = deque(maxlen=20)
        self.on_transition: Optional[Callable[[str, dict], None]] = None

    @property
    def state(self) -> str:
        return self._state

    def _set_state(self, state: str) -> None:
        calls = len(self._window)
        failed_calls = sum(1 for _, f in self._window if f)
        change = {
            "at": round(time.time(), 3),
            "from": self._state,
            "to": state,
            "windowCalls": calls,
            "windowFailureRate": round(failed_calls / calls, 3) if calls else 0.0,
            "consecutiveFailures": self._consecutive_failures,
        }
        self._state = state
        self._generation += 1
        self._window.clear()  # every state starts with a fresh window
        self.transitions.append(change)
        if self.on_transition is not None:
            try:
                self.on_transition(self.name, change)
            except Exception:
                pass

    def _window_says_open(self, failed: bool) -> bool:
        """Add one outcome to the rate window and check the threshold."""
        now = time.monotonic()
        self._window.append((now, failed))
        cutoff = now - self.window_ms / 1000.0
        while self._window and self._window[0][0] < cutoff:
            self._window.popleft()
        calls = len(self._window)
        failed_calls = sum(1 for _, f in self._window if f)
        return calls >= self.min_calls and failed_calls / calls >= self.failure_rate

    def _is_stale(self, generation: Optional[int]) -> bool:
        return generation is not None and generation != self._generation

    async def allow(self) -> int:
        """Raise BreakerOpen if the call isn't allowed, otherwise return the current generation."""
        async with self._lock:
            now = time.monotonic()
            if self._state == OPEN:
                elapsed_ms = (now - self._opened_at) * 1000
                if elapsed_ms < self.open_ms:
                    self.rejected += 1
                    raise BreakerOpen(self.name, int(self.open_ms - elapsed_ms))
                self._set_state(HALF_OPEN)
                self._probes_in_flight = 0
            if self._state == HALF_OPEN:
                if self._probes_in_flight >= self.half_open_probes:
                    self.rejected += 1
                    raise BreakerOpen(self.name, self.open_ms)
                self._probes_in_flight += 1
            return self._generation

    async def record_success(self, generation: Optional[int] = None) -> None:
        async with self._lock:
            self.successes += 1
            if self._is_stale(generation):
                self.stale_results += 1
                return
            self._consecutive_failures = 0
            if self._state == CLOSED and self.policy == "rate":
                self._window_says_open(False)
            if self._state == HALF_OPEN:
                self._probes_in_flight = max(0, self._probes_in_flight - 1)
            # only bump the generation on a real change, otherwise in-flight calls go stale
            if self._state != CLOSED:
                self._set_state(CLOSED)

    async def record_failure(self, generation: Optional[int] = None) -> None:
        async with self._lock:
            self.failures += 1
            if self._is_stale(generation):
                self.stale_results += 1
                return
            self._consecutive_failures += 1
            opened_now = False
            if self._state == HALF_OPEN:
                self._probes_in_flight = max(0, self._probes_in_flight - 1)
                self._set_state(OPEN)
                self._opened_at = time.monotonic()
                self.trips += 1
                opened_now = True
            elif self._state == CLOSED and (
                    self._window_says_open(True) if self.policy == "rate"
                    else self._consecutive_failures >= self.failures_to_open):
                self._set_state(OPEN)
                self._opened_at = time.monotonic()
                self.trips += 1
                opened_now = True
        if opened_now and self.on_open is not None:
            try:
                self.on_open(self.name, self.open_ms)
            except Exception:
                pass

    def release(self, generation: Optional[int] = None) -> None:
        """Free a half-open probe slot after a call with no verdict (4xx or cancelled).

        Not async because it's called from the CancelledError handler.
        """
        if self._state == HALF_OPEN and not self._is_stale(generation):
            self._probes_in_flight = max(0, self._probes_in_flight - 1)

    async def adopt_open(self, remaining_ms: int) -> None:
        """Open because another process already found the dependency down.

        Uses the remaining window instead of a fresh one, so all processes reopen at the same time.
        """
        if remaining_ms <= 0:
            return
        async with self._lock:
            if self._state == OPEN:
                return
            self._set_state(OPEN)
            self._opened_at = time.monotonic() - max(0.0, (self.open_ms - remaining_ms) / 1000.0)
            self._probes_in_flight = 0
            self.trips += 1
            self.adopted += 1

    def snapshot(self) -> dict:
        reopens_in_ms = 0
        if self._state == OPEN:
            reopens_in_ms = max(0, int(self.open_ms - (time.monotonic() - self._opened_at) * 1000))
        cutoff = time.monotonic() - self.window_ms / 1000.0
        recent = [f for t, f in self._window if t >= cutoff]
        return {
            "state": self._state,
            "policy": self.policy,
            "windowCalls": len(recent),
            "windowFailureRate": round(sum(recent) / len(recent), 3) if recent else 0.0,
            "consecutiveFailures": self._consecutive_failures,
            "trips": self.trips,
            "rejected": self.rejected,
            "successes": self.successes,
            "failures": self.failures,
            "staleResults": self.stale_results,
            "adopted": self.adopted,
            "reopensInMs": reopens_in_ms,
            "transitions": list(self.transitions),
        }

def backoff_ms(attempt: int, base_ms: int, cap_ms: int = 10000) -> float:
    """Exponential with full jitter: random in [0, base * 2^attempt].

    Full jitter rather than a fixed doubling because every worker that was talking to the model when
    it started failing would otherwise retry at the same instants and arrive as a convoy - the
    retry storm that turns a blip into an outage.
    """
    ceiling = min(cap_ms, base_ms * (2 ** attempt))
    return random.uniform(0, ceiling)


def _ms_left(deadline: float) -> float:
    """Milliseconds until `deadline`, a time.monotonic() timestamp."""
    return (deadline - time.monotonic()) * 1000.0


async def call_with_retry(
    operation: Callable[[], Awaitable[T]],
    *,
    attempts: int,
    base_ms: int,
    breaker: Optional[CircuitBreaker] = None,
    max_retry_after_ms: int = 5000,
    on_retry: Optional[Callable[[int, Exception, float], None]] = None,
    deadline: Optional[float] = None,
    min_attempt_ms: float = 50.0,
    on_give_up: Optional[Callable[[str], None]] = None,
) -> T:
    """Run operation with retries on TransientError, checking the breaker before each attempt.

    attempts is the total number of tries. If deadline (time.monotonic()) is given, no retry or
    wait is started that can't finish before it. PermanentError and BreakerOpen are not retried.
    """
    last: Exception
    for attempt in range(attempts):
        # out of time: stop without touching the breaker (a skipped retry isn't a failure)
        if attempt > 0 and deadline is not None and _ms_left(deadline) < min_attempt_ms:
            if on_give_up is not None:
                on_give_up("noTimeForRetry")
            break
        generation = None
        if breaker is not None:
            generation = await breaker.allow()  # raises BreakerOpen
        try:
            result = await operation()
        except TransientError as e:
            if breaker is not None:
                await breaker.record_failure(generation)
            last = e
            if attempt == attempts - 1:
                break
            if e.retry_after_ms is not None:
                delay = min(e.retry_after_ms, max_retry_after_ms)
            else:
                delay = backoff_ms(attempt, base_ms)
            if deadline is not None and delay > _ms_left(deadline) - min_attempt_ms:
                if on_give_up is not None:
                    on_give_up("retryAfterTooLong" if e.retry_after_ms is not None else "noTimeForRetry")
                break
            if on_retry is not None:
                on_retry(attempt, e, delay)
            await asyncio.sleep(delay / 1000.0)
        except PermanentError:
            # our fault, not the dependency's: don't count it, but free the probe slot
            if breaker is not None:
                breaker.release(generation)
            raise
        except asyncio.CancelledError:
            if breaker is not None:
                breaker.release(generation)
            raise
        except Exception as e:
            if breaker is not None:
                await breaker.record_failure(generation)
            raise TransientError(f"unexpected error: {e}") from e
        else:
            if breaker is not None:
                await breaker.record_success(generation)
            return result
    raise last