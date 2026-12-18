#!/usr/bin/env python3
"""Find the arrival rate at which the concierge queue stops draining.

    python3 concierge/scripts/saturation.py
    python3 concierge/scripts/saturation.py --rates 1,2,3,4,6 --phase 40

Open loop on purpose. Requests go out on a fixed schedule whether or not earlier ones have
finished, because that is the only way a queue can be made to run away: a closed-loop test - N
virtual users each waiting for its reply before sending the next - throttles itself at exactly the
service rate and would report rising latency while the queue looked healthy.

Each phase submits at a fixed rate for `--phase` seconds, samples the broker's queue depth every
second, then waits for a full drain before the next phase so no backlog carries over. Per-phase
latency percentiles are read back out of concierge_jobs for the phase's submission window.

The number to read off the output is the rate at which mean depth stops returning to zero. Below
it the queue is a buffer; above it the queue is a growing debt, and the latency a skier sees grows
with it for as long as the overload lasts.
"""

import argparse
import asyncio
import json
import statistics
import time
from decimal import Decimal

import httpx
import psycopg


def _plain(value):
    """Postgres percentiles come back as Decimal, which json cannot serialise."""
    return float(value) if isinstance(value, Decimal) else value


async def sample_depth(client, stop, out):
    while not stop.is_set():
        try:
            now = (await client.get("/concierge/metrics")).json()["queueNow"]
            out.append((time.time(), now.get("brokerDepth") or 0, now.get("running") or 0))
        except Exception:
            pass
        await asyncio.sleep(1.0)


async def fire(client, skier, outcomes):
    """Record the status code: a 503 is a result, not an error.

    Admission control turns overload into refusals rather than long waits, so the shed count is
    half the story of what happened at a given rate - the job table only knows about the requests
    that were accepted."""
    try:
        response = await client.post("/concierge/ask", json={
            "skierID": skier,
            "question": "How did I do today, and which lift should I hit next?"})
        outcomes[response.status_code] = outcomes.get(response.status_code, 0) + 1
    except Exception:
        outcomes["error"] = outcomes.get("error", 0) + 1


async def submit_at(client, rate, duration, counter, skiers, outcomes):
    """Submit on a fixed schedule, catching up against the clock rather than sleeping a fixed
    interval - otherwise the time each request takes to send would silently lower the real rate."""
    interval = 1.0 / rate
    sent = 0
    start = time.monotonic()
    while time.monotonic() - start < duration:
        target = start + sent * interval
        delay = target - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        # a different skier every time: the answer cache would otherwise serve repeats for free
        # and the test would measure the cache rather than the workers
        counter["total"] += 1
        asyncio.create_task(fire(client, (counter["total"] % skiers) + 1, outcomes))
        sent += 1
    return sent


async def drain(client, limit=240):
    start = time.monotonic()
    while time.monotonic() - start < limit:
        now = (await client.get("/concierge/metrics")).json()["queueNow"]
        if (now.get("brokerDepth") or 0) == 0 and (now.get("running") or 0) == 0:
            return time.monotonic() - start
        await asyncio.sleep(1.0)
    return None


def phase_stats(dsn, start, end):
    with psycopg.connect(dsn) as connection, connection.cursor() as cursor:
        cursor.execute("""
            SELECT count(*), count(*) FILTER (WHERE status = 'done'),
                   count(*) FILTER (WHERE status = 'failed'),
                   count(*) FILTER (WHERE degraded),
                   percentile_disc(0.5)  WITHIN GROUP (ORDER BY elapsed),
                   percentile_disc(0.95) WITHIN GROUP (ORDER BY elapsed),
                   max(elapsed)
              FROM (SELECT status, degraded,
                           extract(epoch FROM coalesce(finished_at, now()) - submitted_at) * 1000
                               AS elapsed
                      FROM concierge_jobs
                     WHERE submitted_at >= to_timestamp(%s)
                       AND submitted_at <  to_timestamp(%s)) phase
        """, (start, end))
        return [_plain(value) for value in cursor.fetchone()]


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://localhost:8090")
    parser.add_argument("--dsn", default="host=localhost port=55432 dbname=skitrak "
                                         "user=skitrak password=skitrak")
    parser.add_argument("--rates", default="1,2,3,4,6")
    parser.add_argument("--phase", type=int, default=40, help="seconds of submission per rate")
    parser.add_argument("--skiers", type=int, default=2000)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    results = []
    async with httpx.AsyncClient(base_url=args.api, timeout=30) as client:
        await drain(client)
        counter = {"total": 0}
        for rate in [int(r) for r in args.rates.split(",")]:
            depths, stop = [], asyncio.Event()
            sampler = asyncio.create_task(sample_depth(client, stop, depths))
            outcomes: dict = {}
            started = time.time()
            sent = await submit_at(client, rate, args.phase, counter, args.skiers, outcomes)
            ended = time.time()
            await asyncio.sleep(2)
            stop.set()
            await sampler
            drained = await drain(client)
            jobs, done, failed, degraded, p50, p95, worst = phase_stats(args.dsn, started, ended + 1)

            series = [depth for _, depth, _ in depths]
            half = len(series) // 2
            first = statistics.fmean(series[:half]) if half else 0.0
            second = statistics.fmean(series[half:]) if half else 0.0
            peak = max(series) if series else 0
            results.append({
                "rate": rate, "sent": sent, "accepted": outcomes.get(202, 0) + outcomes.get(200, 0),
                "shed503": outcomes.get(503, 0), "outcomes": {str(k): v for k, v in outcomes.items()},
                "jobs": jobs, "done": done, "failed": failed,
                "degraded": degraded, "p50Ms": p50, "p95Ms": p95, "maxMs": worst,
                "depthMean": round(statistics.fmean(series), 1) if series else 0.0,
                "depthPeak": peak, "depthFirstHalf": round(first, 1),
                "depthSecondHalf": round(second, 1),
                "growing": second > first + 1,
                "drainSeconds": round(drained, 1) if drained is not None else None,
                # backlog divided by the time taken to clear it: the service rate, measured rather
                # than derived from prefetch and a guess at job duration
                "drainRatePerSecond": round(peak / drained, 2) if drained else None,
                "series": series,
            })
            row = results[-1]
            print(f"  rate {rate}/s: sent {sent:3d} accepted {row['accepted']:3d} "
                  f"shed {row['shed503']:3d}  depth mean {row['depthMean']:5.1f} "
                  f"peak {row['depthPeak']:3d} ({row['depthFirstHalf']}->{row['depthSecondHalf']})  "
                  f"p50 {p50:.0f}ms p95 {p95:.0f}ms  drain {row['drainSeconds']}s  "
                  f"failed {failed}  {'GROWING' if row['growing'] else 'stable'}", flush=True)

    rates = [row["drainRatePerSecond"] for row in results if row["drainRatePerSecond"]]
    if rates:
        print(f"\n  measured service rate (backlog / drain time): "
              f"{min(rates):.2f}-{max(rates):.2f} jobs/s")
    stable = [row["rate"] for row in results if not row["growing"]]
    if stable:
        print(f"  highest rate that did not grow the queue: {max(stable)}/s")
    if args.out:
        with open(args.out, "w") as handle:
            json.dump(results, handle, indent=2)
        print(f"  wrote {args.out}")


if __name__ == "__main__":
    asyncio.run(main())
