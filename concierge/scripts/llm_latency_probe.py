"""Measure the model's own latency, straight against the mock, to choose LLM_TIMEOUT_MS from data.

Sends --calls chat-completion requests, --concurrency at a time, directly to the mock (no queue,
no worker, no retries), and prints the latency percentiles of the calls that succeeded, the share
of 429s / 500s / errors, and a histogram. The timeout rule it informs: a little above the slowest
*normal* answer, because a slow answer from this mock is random per request, so giving up early and
retrying beats waiting it out.

    python3 concierge/scripts/llm_latency_probe.py --url http://localhost:9001 --out probe_healthy.csv
    python3 concierge/scripts/llm_latency_probe.py --url http://localhost:9001 --calls 400 --concurrency 16

Only the standard library is used.
"""

import argparse
import csv
import json
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

BODY = json.dumps({"model": "mock", "max_tokens": 300,
                   "messages": [{"role": "user", "content": "How did I do today?"}]}).encode()
BUCKETS_MS = [500, 1000, 1500, 2000, 3000, 5000, 7000, 10000, 20000]


def one_call(url: str, timeout_s: float) -> tuple:
    request = urllib.request.Request(f"{url}/v1/chat/completions", data=BODY,
                                     headers={"Content-Type": "application/json"})
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            response.read()
            status = response.status
    except urllib.error.HTTPError as e:
        status = e.code
    except Exception as e:  # timeout or connection problem
        status = type(e).__name__
    return status, (time.perf_counter() - started) * 1000.0


def percentile(sorted_ms: list, p: float) -> float:
    if not sorted_ms:
        return 0.0
    return sorted_ms[min(len(sorted_ms) - 1, int(len(sorted_ms) * p / 100))]


def summarize(results: list) -> dict:
    ok = sorted(ms for status, ms in results if status == 200)
    counts = {}
    for status, _ in results:
        counts[str(status)] = counts.get(str(status), 0) + 1
    histogram = {}
    for ms in ok:
        bucket = next((f"<{b} ms" for b in BUCKETS_MS if ms < b), f">={BUCKETS_MS[-1]} ms")
        histogram[bucket] = histogram.get(bucket, 0) + 1
    return {"calls": len(results), "status": counts,
            "ok_ms": {p: round(percentile(ok, p)) for p in (50, 90, 95, 99)},
            "ok_max_ms": round(ok[-1]) if ok else 0, "histogram": histogram}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://localhost:9001", help="mock base URL (course mock: 9001)")
    parser.add_argument("--calls", type=int, default=200)
    parser.add_argument("--concurrency", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=30.0, help="client timeout per call, seconds")
    parser.add_argument("--out", help="optional CSV of every call: status, latency_ms")
    args = parser.parse_args()

    results, lock = [], threading.Lock()

    def run(_):
        result = one_call(args.url, args.timeout)
        with lock:
            results.append(result)
            if len(results) % 25 == 0:
                print(f"  {len(results)}/{args.calls} calls done")

    print(f"probing {args.url}: {args.calls} calls, {args.concurrency} at a time")
    started = time.time()
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        list(pool.map(run, range(args.calls)))
    summary = summarize(results)
    print(f"\nfinished in {time.time() - started:.0f} s")
    print(f"status counts : {summary['status']}")
    print(f"successful calls, latency: p50 {summary['ok_ms'][50]} ms | p90 {summary['ok_ms'][90]} ms | "
          f"p95 {summary['ok_ms'][95]} ms | p99 {summary['ok_ms'][99]} ms | max {summary['ok_max_ms']} ms")
    print("histogram     : " + ", ".join(f"{k}: {v}" for k, v in summary["histogram"].items()))
    if args.out:
        with open(args.out, "w", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["status", "latency_ms"])
            writer.writerows((s, round(ms, 1)) for s, ms in results)
        print(f"saved every call to {args.out}")


if __name__ == "__main__":
    main()
