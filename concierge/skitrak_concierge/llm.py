"""The model, as a downstream dependency.

One class, one method. Everything interesting is in how it fails:

    timeout         LLM_TIMEOUT_MS (2.5 s by default) bounds how long one call may hold a worker.
                    It is set below the mock's degraded tail (15 s) on purpose: under
                    MOCK_LLM_TAIL_RATE=0.4 a tail request is abandoned at 6 s instead of occupying
                    a worker for fifteen, which is the difference between a queue that drains and
                    one that grows without bound. The cost of that choice is that those requests
                    produce nothing at all - we pay the 6 s and get no answer - which is precisely
                    why the breaker has to exist as well.
    retry           LLM_RETRY_ATTEMPTS tries with full-jitter exponential backoff on 5xx, timeouts
                    and connection errors. A 429 carries Retry-After and that interval is honoured
                    instead of the backoff, clamped at LLM_MAX_RETRY_AFTER_MS.
    deadline        with timeout_ms, every attempt and wait has to fit in the time the job has
                    left, so a call never runs past the job's deadline.
    breaker         one per process, shared by every call. It opens when at least 70% of the calls
                    in the last 10 s failed (once there are 10 of them) and stays open for 5 s;
                    while it is open calls are refused immediately and the caller falls back. It
                    bounds the aggregate damage a degraded model can do, which per-request timeouts
                    and retries can't.

Nothing in this module falls back by itself. It raises, and agent/loop.py decides what the
degraded answer should be, because what to do without a model depends on what the agent was
trying to say.
"""

import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import httpx

from . import config, metrics
from .resilience import BreakerOpen, CircuitBreaker, PermanentError, TransientError, call_with_retry


@dataclass
class Completion:
    content: Optional[str]
    tool_calls: List[Dict[str, Any]] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    attempts: int = 1
    finish_reason: str = "stop"

    @property
    def cost_usd(self) -> float:
        return (self.prompt_tokens / 1000.0 * config.PRICE_PROMPT_PER_1K
                + self.completion_tokens / 1000.0 * config.PRICE_COMPLETION_PER_1K)


# one breaker for the whole process. deliberately not per-worker-task: the point is that when the
# model is unwell, *every* job learns that from the first few that found out, instead of each one
# discovering it again at the cost of its own timeout
breaker = CircuitBreaker("llm", config.BREAKER_FAILURES, config.BREAKER_OPEN_MS,
                         config.BREAKER_HALF_OPEN_PROBES,
                         policy=config.LLM_BREAKER_POLICY,
                         failure_rate=config.LLM_BREAKER_FAILURE_RATE,
                         min_calls=config.LLM_BREAKER_MIN_CALLS,
                         window_ms=config.LLM_BREAKER_WINDOW_MS)


def _log_transition(name: str, change: dict) -> None:
    detail = ""
    if change["to"] == "open" and change["windowCalls"]:
        detail = f" ({change['windowFailureRate']:.0%} of {change['windowCalls']} calls failed)"
    elif change["to"] == "open":
        detail = f" ({change['consecutiveFailures']} failures in a row)"
    print(f"[breaker {name}] {change['from']} -> {change['to']}{detail}", flush=True)


breaker.on_transition = _log_transition
_logged_statuses = set()  # print each permanent-error status once, the counter has the rest

_client: Optional[httpx.AsyncClient] = None


def _http() -> httpx.AsyncClient:
    global _client
    if _client is None:
        headers = {"Content-Type": "application/json"}
        if config.LLM_API_KEY:
            headers["Authorization"] = f"Bearer {config.LLM_API_KEY}"
        _client = httpx.AsyncClient(
            base_url=config.LLM_BASE_URL,
            timeout=httpx.Timeout(config.LLM_TIMEOUT_MS / 1000.0,
                                  connect=config.LLM_CONNECT_TIMEOUT_MS / 1000.0),
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
            headers=headers,
        )
    return _client


async def close() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def chat(
    messages: List[Dict[str, Any]],
    tools: Optional[List[Dict[str, Any]]] = None,
    max_tokens: Optional[int] = None,
    tool_choice: Optional[str] = None,
    timeout_ms: Optional[float] = None,
) -> Completion:
    """One chat-completions call, with retry and the breaker in front of it.

    `timeout_ms` is the time this whole call may take - every attempt, backoff and Retry-After wait
    included - normally what the job has left. Each attempt gets min(LLM_TIMEOUT_MS, time left), so
    the call cannot run past the job's deadline; without `timeout_ms`, each attempt gets
    LLM_TIMEOUT_MS, as before. Raises BreakerOpen when the model is known to be down, TransientError
    when it has failed every attempt (or there is too little time to try), PermanentError when the
    request itself is wrong. The caller falls back on all three.
    """
    started = time.monotonic()
    # timeout_ms is the time this WHOLE call may take, retries and waits included. each attempt
    # gets min(LLM_TIMEOUT_MS, time left), so the call can never run past the job's deadline
    deadline = None if timeout_ms is None else started + timeout_ms / 1000.0
    if timeout_ms is not None and timeout_ms < config.LLM_MIN_ATTEMPT_MS:
        metrics.counters.add("llm.skippedNoTime")
        raise TransientError(f"only {timeout_ms:.0f} ms left in the job, too little for a model call")
    payload: Dict[str, Any] = {
        "model": config.LLM_MODEL,
        "messages": messages,
        "max_tokens": max_tokens or config.COMPLETION_TOKEN_RESERVE,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"

    attempts = {"n": 0}

    async def attempt() -> Completion:
        attempts["n"] += 1
        attempt_ms = config.LLM_TIMEOUT_MS
        if deadline is not None:
            attempt_ms = min(attempt_ms, (deadline - time.monotonic()) * 1000.0)
        try:
            response = await _http().post("/v1/chat/completions", json=payload,
                                          timeout=httpx.Timeout(attempt_ms / 1000.0,
                                                                connect=min(config.LLM_CONNECT_TIMEOUT_MS,
                                                                            attempt_ms) / 1000.0))
        except httpx.TimeoutException as e:
            metrics.counters.add("llm.timeout")
            raise TransientError("model timed out") from e
        except httpx.HTTPError as e:
            metrics.counters.add("llm.transportError")
            raise TransientError(f"model transport error: {e}") from e

        if response.status_code == 429:
            metrics.counters.add("llm.rateLimited")
            retry_after = response.headers.get("Retry-After")
            raise TransientError("model rate limited", 429,
                                 int(float(retry_after) * 1000) if retry_after else None)
        if response.status_code >= 500:
            metrics.counters.add("llm.serverError")
            raise TransientError(f"model returned {response.status_code}", response.status_code)
        if response.status_code >= 400:
            metrics.counters.add("llm.permanentError")
            if response.status_code not in _logged_statuses:
                _logged_statuses.add(response.status_code)
                print(f"[llm] model rejected the request with {response.status_code}: "
                      f"{response.text[:200]}", flush=True)
            raise PermanentError(f"model rejected the request: {response.text[:200]}",
                                 response.status_code)

        body = response.json()
        choice = (body.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        usage = body.get("usage") or {}
        return Completion(
            content=message.get("content"),
            tool_calls=message.get("tool_calls") or [],
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            finish_reason=choice.get("finish_reason") or "stop",
        )

    try:
        completion = await call_with_retry(
            attempt,
            attempts=config.LLM_RETRY_ATTEMPTS,
            base_ms=config.LLM_RETRY_BASE_MS,
            breaker=breaker,
            max_retry_after_ms=config.LLM_MAX_RETRY_AFTER_MS,
            on_retry=lambda n, e, delay: metrics.counters.add("llm.retry"),
            deadline=deadline,
            min_attempt_ms=config.LLM_MIN_ATTEMPT_MS,
            on_give_up=lambda reason: metrics.counters.add(f"llm.retrySkipped.{reason}"),
        )
    except BreakerOpen:
        metrics.counters.add("llm.breakerOpen")
        raise
    except (TransientError, PermanentError):
        metrics.counters.add("llm.failed")
        if attempts["n"]:
            metrics.counters.add(f"llm.attempts.{attempts['n']}")
        # the time spent failing still counts: it is what the queue had to absorb
        metrics.llm_call.record((time.monotonic() - started) * 1000)
        raise

    completion.latency_ms = (time.monotonic() - started) * 1000
    completion.attempts = attempts["n"]
    metrics.counters.add(f"llm.attempts.{attempts['n']}")
    metrics.llm_call.record(completion.latency_ms)
    metrics.counters.add("llm.ok")
    metrics.record_tokens(completion.prompt_tokens, completion.completion_tokens)
    return completion