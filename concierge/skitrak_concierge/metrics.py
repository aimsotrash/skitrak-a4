"""What the concierge counts about itself.

The report needs p50/p95/p99 for the end-to-end request, queue depth over time, the breaker state,
and a token bill - so all of it is kept here and served as one JSON document from
GET /concierge/metrics. The latency histogram is the same shape as the one in assignment 3
(consumer-v3 Histogram.java): fixed 1 ms buckets rather than kept samples, so a 30-minute run costs
a constant amount of memory and the percentiles do not depend on a reservoir's luck.
"""

import threading
import time
from collections import deque
from typing import Dict, List, Optional

from . import config


class Histogram:
    """Latencies in 1 ms buckets. Anything over MAX_MS lands in the last bucket and is also kept as
    the true maximum, so a 15 s tail is visible even though the buckets stop before it."""

    MAX_MS = 30000

    def __init__(self) -> None:
        self._buckets = [0] * (self.MAX_MS + 1)
        self._count = 0
        self._total = 0.0
        self._max = 0.0
        self._lock = threading.Lock()

    def record(self, ms: float) -> None:
        bucket = int(ms)
        if bucket < 0:
            bucket = 0
        elif bucket > self.MAX_MS:
            bucket = self.MAX_MS
        with self._lock:
            self._buckets[bucket] += 1
            self._count += 1
            self._total += ms
            if ms > self._max:
                self._max = ms

    def percentile(self, p: float) -> float:
        with self._lock:
            if self._count == 0:
                return 0.0
            target = p / 100.0 * self._count
            seen = 0
            for bucket, n in enumerate(self._buckets):
                seen += n
                if seen >= target:
                    return float(bucket)
            return float(self._max)

    def snapshot(self) -> Dict[str, float]:
        with self._lock:
            count, total, maximum = self._count, self._total, self._max
        if count == 0:
            return {"count": 0, "meanMs": 0.0, "p50Ms": 0.0, "p95Ms": 0.0, "p99Ms": 0.0, "maxMs": 0.0}
        return {
            "count": count,
            "meanMs": round(total / count, 1),
            "p50Ms": self.percentile(50),
            "p95Ms": self.percentile(95),
            "p99Ms": self.percentile(99),
            "maxMs": round(maximum, 1),
        }


class Counters:
    def __init__(self) -> None:
        self._values: Dict[str, int] = {}
        self._lock = threading.Lock()

    def add(self, name: str, n: int = 1) -> None:
        with self._lock:
            self._values[name] = self._values.get(name, 0) + n

    def get(self, name: str) -> int:
        with self._lock:
            return self._values.get(name, 0)

    def snapshot(self) -> Dict[str, int]:
        with self._lock:
            return dict(sorted(self._values.items()))


class QueueDepthSeries:
    """Queue depth sampled over time.

    The queue is the whole point of the async boundary, so its depth is the health signal that says
    whether the workers are keeping up. Under the degraded model it is the first thing to move:
    jobs keep arriving at the same rate while each one takes the model's tail latency to finish.
    The series is capped so a long run cannot grow it without bound.
    """

    def __init__(self, capacity: int = 3600) -> None:
        self._samples: deque = deque(maxlen=capacity)
        self._lock = threading.Lock()
        self.peak = 0

    def record(self, depth: int, in_flight: int = 0) -> None:
        with self._lock:
            self._samples.append({"t": round(time.time(), 1), "depth": depth, "inFlight": in_flight})
            self.peak = max(self.peak, depth)

    def snapshot(self, last: int = 120) -> List[dict]:
        with self._lock:
            samples = list(self._samples)
        return samples[-last:]

    def latest(self) -> Optional[dict]:
        with self._lock:
            return self._samples[-1] if self._samples else None


counters = Counters()
end_to_end = Histogram()        # submit -> result available, what a caller actually waits for
agent_run = Histogram()         # the agent loop alone, inside a worker
llm_call = Histogram()          # one model call, including its retries
queue_wait = Histogram()        # enqueue -> a worker picks it up
tool_calls: Dict[str, Histogram] = {}
queue_depth = QueueDepthSeries()

_tokens = {"prompt": 0, "completion": 0}
_tokens_lock = threading.Lock()


def tool_histogram(name: str) -> Histogram:
    histogram = tool_calls.get(name)
    if histogram is None:
        histogram = tool_calls.setdefault(name, Histogram())
    return histogram


def record_tokens(prompt: int, completion: int) -> None:
    with _tokens_lock:
        _tokens["prompt"] += prompt
        _tokens["completion"] += completion


def cost_usd() -> float:
    with _tokens_lock:
        prompt, completion = _tokens["prompt"], _tokens["completion"]
    return (prompt / 1000.0 * config.PRICE_PROMPT_PER_1K
            + completion / 1000.0 * config.PRICE_COMPLETION_PER_1K)


def snapshot(breakers: Dict[str, dict], extra: Optional[dict] = None) -> dict:
    with _tokens_lock:
        prompt, completion = _tokens["prompt"], _tokens["completion"]
    completed = counters.get("jobs.completed")
    cost = cost_usd()
    out = {
        "counters": counters.snapshot(),
        "latency": {
            "endToEnd": end_to_end.snapshot(),
            "queueWait": queue_wait.snapshot(),
            "agentRun": agent_run.snapshot(),
            "llmCall": llm_call.snapshot(),
            "tools": {name: histogram.snapshot() for name, histogram in sorted(tool_calls.items())},
        },
        "queue": {
            "latest": queue_depth.latest(),
            "peakDepth": queue_depth.peak,
            "series": queue_depth.snapshot(),
        },
        "breakers": breakers,
        "cost": {
            "promptTokens": prompt,
            "completionTokens": completion,
            "totalUsd": round(cost, 6),
            # Per 1000 COMPLETED JOBS, which is what this process can count. A fallback answer is
            # a completed job and costs nothing in the numerator, so the saving from degrading
            # does show up here. A cache hit does NOT: it is served synchronously by the API and
            # never becomes a job, so it is absent from both sides of this ratio and caching
            # cannot move it however well the cache performs.
            # For cost per answered REQUEST, which is the number that shows what the cache is
            # worth, divide by this plus the API's jobs.servedFromCache - that is what
            # concierge/scripts/cost_model.py does, reading both endpoints.
            "usdPer1kRequests": round(cost / completed * 1000, 4) if completed else 0.0,
            "priceModel": {
                "promptPer1k": config.PRICE_PROMPT_PER_1K,
                "completionPer1k": config.PRICE_COMPLETION_PER_1K,
            },
        },
    }
    if extra:
        out.update(extra)
    return out
