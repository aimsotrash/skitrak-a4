#!/usr/bin/env python3
"""Drive agent runs against the mock and report what the resilience machinery did.

    python3 concierge/scripts/degrade.py --runs 60 --concurrency 10 --profile healthy
    python3 concierge/scripts/degrade.py --runs 60 --concurrency 10 --profile tail
    python3 concierge/scripts/degrade.py --runs 60 --concurrency 10 --profile ratelimit

This is a *mechanism* check, not the graded load test: it runs the agent in one process with no
queue and no database, so what it measures is the agent's own behaviour - how often the breaker
opened, how often the answer came from the fallback, what the latency percentiles were, and what
it all cost. The graded numbers (queue depth under JMeter load, end-to-end percentiles across the
fleet) come from driving the HTTP API instead.

The profiles are the assignment's degraded settings, pushed to the mock through /admin/config so
no restart is needed between runs.
"""

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skitrak_concierge import config, llm, metrics                      # noqa: E402
from skitrak_concierge.agent.loop import AgentRequest, run              # noqa: E402

PROFILES = {
    "healthy": {"tail_rate": 0.0, "rate_limit_rate": 0.0, "error_rate": 0.0},
    "tail": {"tail_rate": 0.4, "tail_latency_ms": 15000, "rate_limit_rate": 0.0, "error_rate": 0.0},
    "ratelimit": {"rate_limit_rate": 0.3, "tail_rate": 0.0, "error_rate": 0.0},
    "errors": {"error_rate": 0.3, "tail_rate": 0.0, "rate_limit_rate": 0.0},
}

parser = argparse.ArgumentParser()
parser.add_argument("--runs", type=int, default=60)
parser.add_argument("--concurrency", type=int, default=10)
parser.add_argument("--profile", choices=sorted(PROFILES), default="healthy")
parser.add_argument("--resort", type=int, default=3)
parser.add_argument("--out", default=None, help="write the summary as JSON here")
args = parser.parse_args()

QUESTION = "How did I do today, and which lift should I hit next to beat Sam?"


async def main() -> None:
    async with httpx.AsyncClient(base_url=config.LLM_BASE_URL, timeout=5) as admin:
        await admin.post("/admin/config", json=PROFILES[args.profile])
        before = (await admin.get("/metrics")).json()

    semaphore = asyncio.Semaphore(args.concurrency)
    breakers: dict = {}
    latencies: list = []
    degraded = 0
    reasons: dict = {}

    async def one(n: int) -> None:
        nonlocal degraded
        async with semaphore:
            started = time.monotonic()
            result = await run(
                AgentRequest(skier_id=(n % 200) + 1, question=QUESTION, resort_id=args.resort,
                             day_id=1, friend={"skierID": ((n + 7) % 200) + 1, "name": "Sam"}),
                breakers=breakers,
            )
            latencies.append((time.monotonic() - started) * 1000)
            if result.degraded:
                degraded += 1
                key = (result.degraded_reason or "unknown").split(",")[0][:60]
                reasons[key] = reasons.get(key, 0) + 1

    wall = time.monotonic()
    await asyncio.gather(*(one(n) for n in range(args.runs)))
    wall = time.monotonic() - wall

    async with httpx.AsyncClient(base_url=config.LLM_BASE_URL, timeout=5) as admin:
        after = (await admin.get("/metrics")).json()

    latencies.sort()

    def percentile(p: float) -> float:
        return round(latencies[min(len(latencies) - 1, int(len(latencies) * p / 100))], 1)

    summary = {
        "profile": args.profile,
        "knobs": PROFILES[args.profile],
        "runs": args.runs,
        "concurrency": args.concurrency,
        "wallSeconds": round(wall, 1),
        "throughputPerSecond": round(args.runs / wall, 2),
        "latencyMs": {
            "p50": percentile(50), "p95": percentile(95), "p99": percentile(99),
            "mean": round(statistics.fmean(latencies), 1), "max": round(latencies[-1], 1),
        },
        "degradedAnswers": degraded,
        "degradedPct": round(degraded / args.runs * 100, 1),
        "degradedReasons": reasons,
        "llmBreaker": llm.breaker.snapshot(),
        "toolBreakers": {name: breaker.snapshot() for name, breaker in breakers.items()},
        "counters": {k: v for k, v in metrics.counters.snapshot().items()
                     if k.startswith(("llm.", "agent.", "cache."))},
        "mock": {
            "requests": after["requests"] - before["requests"],
            "rateLimited": after["rateLimited"] - before["rateLimited"],
            "errors500": after["errors500"] - before["errors500"],
            "tailLatencyHits": after["tailLatencyHits"] - before["tailLatencyHits"],
        },
        "cost": {
            "usd": round(metrics.cost_usd(), 5),
            "usdPer1kRequests": round(metrics.cost_usd() / args.runs * 1000, 3),
        },
    }
    print(json.dumps(summary, indent=2))
    if args.out:
        Path(args.out).write_text(json.dumps(summary, indent=2) + "\n")
    await llm.close()


asyncio.run(main())
