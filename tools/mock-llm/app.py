"""Mock LLM: an OpenAI-shaped inference endpoint with the failure modes of a real one.

Why this exists: assignment 4 treats the model as one more downstream dependency, so what the
concierge needs from it is not good prose but *realistic behaviour under load* - multi-second
generation, tail latency, 500s, 429s with Retry-After, and a token bill. All of that is driven by
environment variables so a load run can be repeated against a healthy and then a degraded model
without touching the concierge.

    POST /v1/chat/completions   OpenAI chat completions, including tool calling
    GET  /healthz               liveness
    GET  /metrics               what this process has served (requests, failures, tokens, cost)
    GET  /admin/config          the knobs, as they are right now
    POST /admin/config          change a knob at runtime (so a degradation run needs no restart)

Knobs (environment variable -> /admin/config field):

    MOCK_LLM_BASE_LATENCY_MS      800     generation time before jitter
    MOCK_LLM_LATENCY_JITTER_MS    400     uniform +/- jitter on the base latency
    MOCK_LLM_TAIL_RATE            0.0     fraction of requests that get the tail latency instead
    MOCK_LLM_TAIL_LATENCY_MS      15000   that tail
    MOCK_LLM_ERROR_RATE           0.0     fraction answered 500 (transient, retryable)
    MOCK_LLM_RATE_LIMIT_RATE      0.0     fraction answered 429 with Retry-After
    MOCK_LLM_RETRY_AFTER_S        2       the Retry-After this sends
    MOCK_LLM_MAX_CONCURRENCY      0       0 = unlimited; above it, requests are shed as 429
    MOCK_LLM_PRICE_PROMPT_PER_1K      0.003   USD, for the cost model in the report
    MOCK_LLM_PRICE_COMPLETION_PER_1K  0.015   USD
    MOCK_LLM_SEED                 (unset) fix the RNG to make a run reproducible

The assignment's two degraded settings are therefore:

    MOCK_LLM_TAIL_RATE=0.4 MOCK_LLM_TAIL_LATENCY_MS=15000
    MOCK_LLM_RATE_LIMIT_RATE=0.3
"""

import asyncio
import json
import os
import random
import re
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

import tokens

MODEL_NAME = os.getenv("MOCK_LLM_MODEL", "mock-skitrak-1")


def _env_float(name: str, default: float) -> float:
    return float(os.getenv(name, default))


def _env_int(name: str, default: int) -> int:
    return int(os.getenv(name, default))


class Knobs:
    """The injection settings. Mutable so /admin/config can change them mid-run."""

    FIELDS = (
        "base_latency_ms", "latency_jitter_ms", "tail_rate", "tail_latency_ms",
        "error_rate", "rate_limit_rate", "retry_after_s", "max_concurrency",
        "price_prompt_per_1k", "price_completion_per_1k",
    )

    def __init__(self) -> None:
        self.base_latency_ms = _env_int("MOCK_LLM_BASE_LATENCY_MS", 800)
        self.latency_jitter_ms = _env_int("MOCK_LLM_LATENCY_JITTER_MS", 400)
        self.tail_rate = _env_float("MOCK_LLM_TAIL_RATE", 0.0)
        self.tail_latency_ms = _env_int("MOCK_LLM_TAIL_LATENCY_MS", 15000)
        self.error_rate = _env_float("MOCK_LLM_ERROR_RATE", 0.0)
        self.rate_limit_rate = _env_float("MOCK_LLM_RATE_LIMIT_RATE", 0.0)
        self.retry_after_s = _env_int("MOCK_LLM_RETRY_AFTER_S", 2)
        self.max_concurrency = _env_int("MOCK_LLM_MAX_CONCURRENCY", 0)
        self.price_prompt_per_1k = _env_float("MOCK_LLM_PRICE_PROMPT_PER_1K", 0.003)
        self.price_completion_per_1k = _env_float("MOCK_LLM_PRICE_COMPLETION_PER_1K", 0.015)

    def as_dict(self) -> Dict[str, Any]:
        return {f: getattr(self, f) for f in self.FIELDS}

    def update(self, patch: Dict[str, Any]) -> List[str]:
        changed = []
        for key, value in patch.items():
            if key in self.FIELDS:
                setattr(self, key, type(getattr(self, key))(value))
                changed.append(key)
        return changed


class Counters:
    def __init__(self) -> None:
        self.requests = 0
        self.completed = 0
        self.errors_500 = 0
        self.rate_limited = 0
        self.shed = 0              # 429s from the concurrency limit, not the injected rate
        self.tail_hits = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.in_flight = 0
        self.max_in_flight = 0

    def cost(self, knobs: Knobs) -> float:
        return (self.prompt_tokens / 1000.0 * knobs.price_prompt_per_1k
                + self.completion_tokens / 1000.0 * knobs.price_completion_per_1k)


knobs = Knobs()
counters = Counters()
rng = random.Random(_env_int("MOCK_LLM_SEED", 0) or None)
app = FastAPI(title="SkiTrak mock LLM")


# ---------------------------------------------------------------- generation

# the concierge sends its evidence as "- key: value" lines under a FACTS heading (see
# agent/prompts.py). the mock reads those back out rather than inventing numbers, so the answer a
# screenshot shows is actually the answer the tools returned.
FACT_LINE = re.compile(r"^\s*-\s*([A-Za-z][A-Za-z0-9_ ]*)\s*:\s*(.+?)\s*$", re.MULTILINE)


def _facts(messages: List[Dict[str, Any]]) -> Dict[str, str]:
    facts: Dict[str, str] = {}
    for message in messages:
        for key, value in FACT_LINE.findall(message.get("content") or ""):
            facts[key.strip()] = value.strip()
    return facts


def _called_tools(messages: List[Dict[str, Any]]) -> set:
    names = set()
    for message in messages:
        if message.get("role") == "tool" and message.get("name"):
            names.add(message["name"])
        for call in message.get("tool_calls") or []:
            names.add(call.get("function", {}).get("name"))
    return {n for n in names if n}


def _next_tool_call(body: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The mock's planning policy: call each offered tool once, then answer.

    Deliberately simple and deterministic. The point of the planner step in this assignment is the
    *wire protocol* and what happens when the planner is slow or down, not the cleverness of the
    choice - and the concierge's deterministic fallback planner follows the same policy, so a
    tripped breaker costs the narrative and not the evidence.
    """
    tools = body.get("tools") or []
    if not tools or body.get("tool_choice") == "none":
        return None
    already = _called_tools(body.get("messages") or [])
    for tool in tools:
        function = tool.get("function", {})
        name = function.get("name")
        if name and name not in already:
            return {
                "id": "call_" + uuid.uuid4().hex[:16],
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(_arguments_for(name, body))},
            }
    return None


# the arguments the planner would have had to work out. it gets them from the request context the
# concierge puts in the system message ("CONTEXT skierID=... resortID=... dayID=...") because the
# mock cannot reason; the concierge validates them before it runs a tool either way.
CONTEXT_FIELD = re.compile(r"\b(skierID|resortID|dayID|friendSkierID|query)=([^\s,]+)")


def _request_context(body: Dict[str, Any]) -> Dict[str, str]:
    context: Dict[str, str] = {}
    for message in body.get("messages") or []:
        for key, value in CONTEXT_FIELD.findall(message.get("content") or ""):
            context[key] = value
    return context


def _arguments_for(name: str, body: Dict[str, Any]) -> Dict[str, Any]:
    context = _request_context(body)
    arguments: Dict[str, Any] = {}
    if "skierID" in context:
        arguments["skierID"] = int(context["skierID"])
    if name == "get_resort_leaderboard":
        arguments = {
            "resortID": int(context.get("resortID", 1)),
            "dayID": int(context.get("dayID", 1)),
            "limit": 10,
        }
    elif name == "search_resort_info":
        # the skier's own words, not a CONTEXT field: a question has spaces in it and the CONTEXT
        # parser stops at the first one
        arguments = {"query": _last_user_message(body.get("messages") or []) or "lifts trails hours", "k": 4}
    return arguments


LIFT = re.compile(r"(?:lift\s*)?(\d+)")


def _narrative(facts: Dict[str, str], question: str) -> str:
    """Compose the answer from the facts the concierge supplied.

    Templated, not generated: a mock that invented numbers would make every screenshot in the
    report a lie, and the resilience story is about latency and failures, not about fluency.
    """
    sentences: List[str] = []
    # what is missing is said first and is never dropped. an answer that quietly leaves out "the
    # stats service could not be reached" reads like a complete answer about a quiet day, which is
    # the one failure mode here that would actively mislead a skier
    for key in ("note", "leaderboardNote"):
        missing = facts.get(key)
        if missing:
            sentences.append(missing[:1].upper() + missing[1:] + ".")
    runs, vertical = facts.get("totalRuns"), facts.get("totalVertical")
    if runs and vertical:
        sentences.append(f"You skied {vertical} vertical feet across {runs} runs today.")
    elif runs:
        sentences.append(f"You put in {runs} runs today.")
    favorite = facts.get("favoriteLift")
    if favorite:
        sentences.append(f"Your favourite lift was {favorite}.")
    rank = facts.get("rank")
    if rank:
        sentences.append(f"That puts you at {rank} on the resort leaderboard.")
    gap = facts.get("gapToNext")
    if gap:
        sentences.append(f"The skier one place above you is {gap} vertical feet ahead.")
    suggestion = facts.get("suggestedLift")
    if suggestion:
        sentences.append(f"Head for {suggestion}.")
    friend = facts.get("friend")
    if friend:
        sentences.append(f"Your friend {friend}.")
    note = facts.get("resortNote")
    if note:
        sentences.append(note if note.endswith(".") else note + ".")
    hours = facts.get("hours")
    if hours:
        sentences.append(f"Lifts run {hours}.".replace("..", "."))
    if not sentences:
        sentences.append("I could not find any runs for you today - swipe at a lift and check back.")
    if question:
        sentences.append("Ski safe out there.")
    return " ".join(sentences)


def _last_user_message(messages: List[Dict[str, Any]]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            return message.get("content") or ""
    return ""


# ---------------------------------------------------------------- the endpoint

@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    counters.requests += 1

    # capacity first: a real endpoint sheds load before it spends any time on the request
    if knobs.max_concurrency and counters.in_flight >= knobs.max_concurrency:
        counters.shed += 1
        counters.rate_limited += 1
        return _429("server is at capacity")

    if rng.random() < knobs.rate_limit_rate:
        counters.rate_limited += 1
        return _429("rate limit exceeded")

    counters.in_flight += 1
    counters.max_in_flight = max(counters.max_in_flight, counters.in_flight)
    try:
        if rng.random() < knobs.tail_rate:
            counters.tail_hits += 1
            delay_ms = knobs.tail_latency_ms
        else:
            jitter = knobs.latency_jitter_ms
            delay_ms = knobs.base_latency_ms + (rng.uniform(-jitter, jitter) if jitter else 0)
        await asyncio.sleep(max(0.0, delay_ms) / 1000.0)

        # the 500 is injected *after* the latency: a model that fails fast is easy to survive, one
        # that fails slowly is what actually eats a worker's time budget
        if rng.random() < knobs.error_rate:
            counters.errors_500 += 1
            return JSONResponse(
                status_code=500,
                content={"error": {"message": "upstream model error", "type": "server_error"}},
            )

        messages = body.get("messages") or []
        prompt_tokens = tokens.count_messages(messages)
        tool_call = _next_tool_call(body)
        if tool_call:
            message = {"role": "assistant", "content": None, "tool_calls": [tool_call]}
            completion_text = tool_call["function"]["name"] + tool_call["function"]["arguments"]
            finish_reason = "tool_calls"
        else:
            text = _narrative(_facts(messages), _last_user_message(messages))
            max_tokens = body.get("max_tokens")
            if max_tokens and tokens.count(text) > max_tokens:
                text = text[: max_tokens * 4].rstrip() + "..."
            message = {"role": "assistant", "content": text}
            completion_text = text
            finish_reason = "stop"

        completion_tokens = tokens.count(completion_text)
        counters.prompt_tokens += prompt_tokens
        counters.completion_tokens += completion_tokens
        counters.completed += 1
        return {
            "id": "chatcmpl-" + uuid.uuid4().hex[:24],
            "object": "chat.completion",
            "created": int(time.time()),
            "model": body.get("model") or MODEL_NAME,
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
    finally:
        counters.in_flight -= 1


def _429(message: str) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"error": {"message": message, "type": "rate_limit_error"}},
        headers={"Retry-After": str(knobs.retry_after_s)},
    )


@app.get("/healthz")
async def healthz():
    return {"ok": True, "model": MODEL_NAME}


@app.get("/metrics")
async def metrics():
    served = counters.completed or 1
    return {
        "requests": counters.requests,
        "completed": counters.completed,
        "errors500": counters.errors_500,
        "rateLimited": counters.rate_limited,
        "shedAtCapacity": counters.shed,
        "tailLatencyHits": counters.tail_hits,
        "inFlight": counters.in_flight,
        "maxInFlight": counters.max_in_flight,
        "promptTokens": counters.prompt_tokens,
        "completionTokens": counters.completion_tokens,
        "costUsd": round(counters.cost(knobs), 6),
        "costUsdPer1kCompletions": round(counters.cost(knobs) / served * 1000, 4),
        "knobs": knobs.as_dict(),
    }


@app.get("/admin/config")
async def get_config():
    return knobs.as_dict()


@app.post("/admin/config")
async def set_config(request: Request):
    patch = await request.json()
    changed = knobs.update(patch)
    return {"changed": changed, "config": knobs.as_dict()}
