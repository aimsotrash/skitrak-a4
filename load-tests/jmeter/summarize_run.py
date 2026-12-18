"""Reprint a run's summary from the files run-concierge.sh saved, so nothing depends on scrollback.

    python summarize_run.py ../runs/concierge-course-<stamp>/healthy ../runs/concierge-course-<stamp>/tail

For each profile folder: end-to-end latency from results.jtl, job outcomes, every API counter that
changed, the workers' completed/degraded/fallback counts, breaker trips, token cost, and queue depth
(whole run and after the first 30 s, which skips JMeter's ramp-up burst).
"""
import csv
import json
import sys


def pct(values, p):
    return values[min(len(values) - 1, int(round(p / 100 * (len(values) - 1))))] if values else 0


def load(folder, name):
    with open(f"{folder}/{name}.json") as f:
        return json.load(f)


def summarize(folder):
    print(f"\n=== {folder}")
    try:
        print("  " + open(f"{folder}/settings.txt").read().split("\n")[2].strip())   # mockConfig line
    except (OSError, IndexError):
        pass
    rows = list(csv.DictReader(open(f"{folder}/results.jtl")))
    e2e = sorted(int(r["elapsed"]) for r in rows if r["label"] == "concierge end-to-end")
    outcomes = {}
    for r in rows:
        if "outcome" in r["label"].lower():
            outcomes[r["responseCode"]] = outcomes.get(r["responseCode"], 0) + 1
    print(f"  transactions        {len(e2e)}")
    print(f"  end-to-end p50/p95/p99/max  {pct(e2e, 50)} / {pct(e2e, 95)} / {pct(e2e, 99)} / {e2e[-1] if e2e else 0} ms")
    print(f"  job outcomes        {outcomes}")

    api_b, api_a = load(folder, "api-before"), load(folder, "api-after")
    changed = {k: v - api_b["counters"].get(k, 0) for k, v in api_a["counters"].items()
               if v != api_b["counters"].get(k, 0)}
    print(f"  api counters        {changed}")

    wb, wa = load(folder, "workers-before"), load(folder, "workers-after")
    before = {w["worker"]: w for w in wb}

    def delta(name):
        return sum(w["counters"].get(name, 0) - before.get(w["worker"], {}).get("counters", {}).get(name, 0)
                   for w in wa)
    completed, degraded = delta("jobs.completed"), delta("jobs.degraded")
    cost = sum(w["cost"]["totalUsd"] - before.get(w["worker"], {}).get("cost", {}).get("totalUsd", 0.0) for w in wa)
    trips = sum(w["breakers"]["llm"]["trips"] - before.get(w["worker"], {}).get("breakers", {}).get("llm", {}).get("trips", 0)
                for w in wa)
    full = completed - degraded
    print(f"  completed / degraded / full   {completed} / {degraded} / {full}"
          f"  ({100 * full / completed:.1f}% full)" if completed else "  completed 0")
    print(f"  fallback answers    {delta('agent.fallbackAnswer')}   model ok/failed/timeout/429  "
          f"{delta('llm.ok')}/{delta('llm.failed')}/{delta('llm.timeout')}/{delta('llm.rateLimited')}")
    print(f"  breaker trips       {trips}   policy {[w['breakers']['llm'].get('policy') for w in wa]}")
    print(f"  token cost          ${cost:.4f}  (${1000 * cost / completed:.2f} per 1K answers)" if completed else "")

    try:
        q = list(csv.DictReader(open(f"{folder}/queue.csv")))
        depth = [(float(r["t_s"]), float(r["depth"]), float(r["oldest_s"])) for r in q]
        steady = [d for d in depth if d[0] >= 30]
        print(f"  queue depth         peak {max(d[1] for d in depth):.0f} whole run | after 30 s: peak "
              f"{max(d[1] for d in steady):.0f}, mean {sum(d[1] for d in steady) / len(steady):.1f}, "
              f"longest wait {max(d[2] for d in steady):.1f} s")
    except (OSError, ValueError, KeyError):
        print("  queue depth         (no queue.csv)")


for folder in sys.argv[1:]:
    summarize(folder.rstrip("/"))
