"""What a tool is, and the one place a tool call is actually made.

A tool is a function the agent can call, with a JSON-schema description the model gets in the
`tools` array of a chat-completions request, and a `run` that does the work. Everything that makes
a tool call survivable - the timeout, the retry with backoff, the breaker, the idempotency key and
the per-run memo - lives in `invoke` rather than in each tool, so no tool can forget any of it.

On idempotency (assignment requirement 2): the two SkiTrak tools are HTTP GETs, so repeating one
cannot double-write. That is necessary but not sufficient, because the thing that would actually go
wrong here is double-*counting*: an agent loop that calls get_skier_stats twice in one run, or a job
redelivered by RabbitMQ after a worker died mid-run, would otherwise pay for the call twice and -
worse - could compose an answer from two different reads of a pipeline that is still being written
to, and report a vertical total that never existed at any instant. So every call is memoised per
run on (tool, canonical arguments): the second call inside a run returns the first call's bytes, and
the result carries fromCache so the report can show how often that happens. The key is also sent as
an Idempotency-Key header, which the read endpoints ignore today and a write tool would honour.
"""

import hashlib
import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional

from .. import config, metrics
from ..resilience import BreakerOpen, CircuitBreaker, PermanentError, TransientError, call_with_retry


@dataclass
class ToolResult:
    tool: str
    ok: bool
    arguments: Dict[str, Any]
    data: Dict[str, Any] = field(default_factory=dict)
    summary: Dict[str, Any] = field(default_factory=dict)   # the compact form that may enter the prompt
    latency_ms: float = 0.0
    attempts: int = 0
    from_cache: bool = False
    error: Optional[str] = None

    def trace(self) -> Dict[str, Any]:
        """What the job's trace records about this call. Deliberately small: it is stored with every
        job row and read back by the report, not by the model."""
        return {
            "tool": self.tool,
            "arguments": self.arguments,
            "ok": self.ok,
            "latencyMs": round(self.latency_ms, 1),
            "attempts": self.attempts,
            "fromCache": self.from_cache,
            "error": self.error,
        }


class Tool:
    name: str = ""
    description: str = ""
    parameters: Dict[str, Any] = {}

    async def call(self, arguments: Dict[str, Any], key: str) -> ToolResult:
        raise NotImplementedError

    def schema(self) -> Dict[str, Any]:
        """The OpenAI function-tool description sent to the model."""
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


def idempotency_key(run_id: str, tool: str, arguments: Dict[str, Any]) -> str:
    """Stable across retries and redeliveries of the same run, different for a different question.

    sort_keys so {"skierID": 1, "dayID": 2} and {"dayID": 2, "skierID": 1} are the same call - the
    model emits argument objects in whatever order it likes, and two orderings of the same call must
    not count as two calls.
    """
    canonical = json.dumps(arguments, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(f"{run_id}|{tool}|{canonical}".encode()).hexdigest()
    return digest[:32]


class ToolRunner:
    """Runs tools for one agent run: holds the memo, the breakers and the trace."""

    def __init__(self, run_id: str, breakers: Dict[str, CircuitBreaker]):
        self.run_id = run_id
        self.breakers = breakers
        self._memo: Dict[str, ToolResult] = {}
        self.trace: list = []

    async def invoke(self, tool: Tool, arguments: Dict[str, Any]) -> ToolResult:
        key = idempotency_key(self.run_id, tool.name, arguments)
        memoised = self._memo.get(key)
        if memoised is not None:
            repeat = ToolResult(**{**memoised.__dict__, "from_cache": True, "latency_ms": 0.0})
            self.trace.append(repeat.trace())
            metrics.counters.add(f"tool.{tool.name}.memoHit")
            return repeat

        breaker = self.breakers.setdefault(
            tool.name,
            CircuitBreaker(tool.name, config.BREAKER_FAILURES, config.BREAKER_OPEN_MS,
                           config.BREAKER_HALF_OPEN_PROBES),
        )
        attempts = {"n": 0}

        async def attempt() -> ToolResult:
            attempts["n"] += 1
            return await tool.call(arguments, key)

        started = time.monotonic()
        try:
            result = await call_with_retry(
                attempt,
                attempts=config.TOOL_RETRY_ATTEMPTS,
                base_ms=config.TOOL_RETRY_BASE_MS,
                breaker=breaker,
                on_retry=lambda n, e, delay: metrics.counters.add(f"tool.{tool.name}.retry"),
            )
        except BreakerOpen as e:
            # the service is down, not this call. no retry: answer from whatever else we have
            metrics.counters.add(f"tool.{tool.name}.breakerOpen")
            result = ToolResult(tool.name, False, arguments, error=str(e), attempts=attempts["n"])
        except (TransientError, PermanentError) as e:
            metrics.counters.add(f"tool.{tool.name}.failed")
            result = ToolResult(tool.name, False, arguments, error=str(e), attempts=attempts["n"])

        result.latency_ms = (time.monotonic() - started) * 1000
        result.attempts = attempts["n"]
        metrics.tool_histogram(tool.name).record(result.latency_ms)
        metrics.counters.add(f"tool.{tool.name}.{'ok' if result.ok else 'error'}")
        if result.ok:
            self._memo[key] = result
        self.trace.append(result.trace())
        return result

    def breaker_states(self) -> Dict[str, str]:
        return {name: breaker.state for name, breaker in self.breakers.items()}
