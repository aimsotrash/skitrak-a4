"""Record the model's circuit breaker once a second, for the breaker timeline graph.

Reads each worker's GET /metrics and appends one CSV line per worker per sample:

    t_s                  seconds since the sampler started
    worker               worker id
    state                closed / open / half_open
    window_calls         calls in the breaker's rate window (last 10 s)
    window_failure_rate  share of those that failed (the breaker opens at 0.7)
    trips, rejected      breaker counters (opens, calls refused while open)
    llm_ok, llm_failed, llm_timeout, llm_rate_limited, llm_retry, llm_permanent_error
    fallback_answers     answers written without the model
    jobs_completed, jobs_degraded

On exit it also saves every state change the workers reported (with the failure rate behind it)
to <out>.transitions.json, so short half-open phases the 1 s sampling misses are still on record.
Only the standard library is used.

    python3 concierge/scripts/breaker_sampler.py --out breaker_tail.csv
    python3 concierge/scripts/breaker_sampler.py --url http://localhost:8091 --url http://localhost:8092 --out b.csv
"""

import argparse
import csv
import json
import time
import urllib.request

COLUMNS = ["t_s", "worker", "state", "window_calls", "window_failure_rate", "trips", "rejected",
           "llm_ok", "llm_failed", "llm_timeout", "llm_rate_limited", "llm_retry",
           "llm_permanent_error", "fallback_answers", "jobs_completed", "jobs_degraded"]

COUNTERS = {"llm_ok": "llm.ok", "llm_failed": "llm.failed", "llm_timeout": "llm.timeout",
            "llm_rate_limited": "llm.rateLimited", "llm_retry": "llm.retry",
            "llm_permanent_error": "llm.permanentError", "fallback_answers": "agent.fallbackAnswer",
            "jobs_completed": "jobs.completed", "jobs_degraded": "jobs.degraded"}


def build_row(t: float, payload: dict) -> dict:
    """One CSV row from one worker's /metrics response."""
    breaker = payload.get("breakers", {}).get("llm", {})
    counters = payload.get("counters", {})
    row = {
        "t_s": round(t, 1),
        "worker": payload.get("worker", "?"),
        "state": breaker.get("state", "?"),
        "window_calls": breaker.get("windowCalls", 0),
        "window_failure_rate": breaker.get("windowFailureRate", 0.0),
        "trips": breaker.get("trips", 0),
        "rejected": breaker.get("rejected", 0),
    }
    for column, name in COUNTERS.items():
        row[column] = counters.get(name, 0)
    return row


def fetch(url: str, timeout: float) -> dict:
    with urllib.request.urlopen(f"{url}/metrics", timeout=timeout) as response:
        return json.load(response)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", action="append", help="worker metrics base URL (repeatable), default http://localhost:8091")
    parser.add_argument("--out", required=True, help="CSV file to write")
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between samples")
    args = parser.parse_args()
    urls = args.url or ["http://localhost:8091"]

    start = time.time()
    misses = 0
    transitions = {}
    with open(args.out, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        print(f"sampling {', '.join(urls)} every {args.interval:g} s -> {args.out} (Ctrl+C to stop)")
        try:
            while True:
                tick = time.time()
                for url in urls:
                    try:
                        payload = fetch(url, timeout=max(0.5, args.interval * 2))
                    except Exception as e:  # a worker can be busy or restarting; skip it this second
                        misses += 1
                        print(f"  {url}: sample failed ({type(e).__name__})")
                        continue
                    row = build_row(tick - start, payload)
                    writer.writerow(row)
                    for change in payload.get("breakers", {}).get("llm", {}).get("transitions", []):
                        transitions[(row["worker"], change["at"], change["to"])] = {"worker": row["worker"], **change}
                    print(f"{row['t_s']:7.1f}s  {row['worker']}  {row['state']:<9} "
                          f"window {row['window_failure_rate']:.0%} of {row['window_calls']}  "
                          f"trips={row['trips']} fallbacks={row['fallback_answers']}")
                f.flush()  # keep the file complete even if the sampler is killed
                time.sleep(max(0.0, args.interval - (time.time() - tick)))
        except KeyboardInterrupt:
            pass
    with open(f"{args.out}.transitions.json", "w") as f:
        json.dump(sorted(transitions.values(), key=lambda c: c["at"]), f, indent=1)
    print(f"stopped after {time.time() - start:.0f} s ({misses} failed samples). "
          f"Saved {args.out} and {args.out}.transitions.json ({len(transitions)} state changes)")


if __name__ == "__main__":
    main()