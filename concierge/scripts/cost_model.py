#!/usr/bin/env python3
"""The cost model: what an answer costs, and what the cache and the fallback take off it.

    python3 concierge/scripts/cost_model.py load-tests/runs/concierge-ours-*/
    python3 concierge/scripts/cost_model.py --project <run>/healthy
    python3 concierge/scripts/cost_model.py --csv costs.csv <run>/healthy <run>/tail

Every number the agent is billed for passes through one place --- the `usage` block the model
returns --- so the whole model rests on one identity, which this script checks rather than assumes:

    cost = promptTokens/1000 * PRICE_PROMPT_PER_1K + completionTokens/1000 * PRICE_COMPLETION_PER_1K

What makes it a *model* rather than a total is the decomposition. Tokens are not the lever we
control; the number of model calls is. So the cost of answering one skier factors as

    cost per answer  =  billable model calls per answer  x  cost per call

and the two mechanisms that make answers cheaper each move the first factor, not the second:

  the cache     a hit answers from a stored answer and makes zero model calls, so a hit rate h
                scales the whole bill by (1 - h). This is the only lever that removes the cost
                entirely rather than reducing it.

  the fallback  a degraded answer is composed from the tool results by template instead of by the
                model. It does not reach zero calls, because the planner may already have spent
                one before the breaker opened, so it is measured, not assumed.

Both are measured here from the run's own counters rather than reasoned about. `--project` then
runs the model forward over hit rates the measured runs do not cover, which is the part that
answers "what would this cost in production, where traffic is skewed and the cache actually hits".

Reads only the files a run already writes (workers-after.json, api-after.json), so it needs no
running stack and the numbers can be regenerated from the repository long after the run.
"""

import argparse
import csv
import glob
import json
import os
import sys

# the prices the workers were running with are recorded in each run, so a price change does not
# silently rewrite history; these are only the fallback for a run predating that field
DEFAULT_PROMPT_PER_1K = 0.003
DEFAULT_COMPLETION_PER_1K = 0.015


def _sum_counters(blobs):
    out = {}
    for blob in blobs:
        for k, v in blob.get("counters", {}).items():
            out[k] = out.get(k, 0) + v
    return out


def _sum_cost(blobs):
    total = {"promptTokens": 0, "completionTokens": 0, "totalUsd": 0.0}
    prices = None
    for blob in blobs:
        cost = blob.get("cost") or {}
        for k in ("promptTokens", "completionTokens", "totalUsd"):
            total[k] += cost.get(k, 0) or 0
        prices = cost.get("priceModel") or prices
    return total, prices or {"promptPer1k": DEFAULT_PROMPT_PER_1K,
                             "completionPer1k": DEFAULT_COMPLETION_PER_1K}


def _delta(before_path, after_path):
    """Counters and cost accrued during the run, not since the worker started."""
    def load(p):
        with open(p) as fh:
            blob = json.load(fh)
        return blob if isinstance(blob, list) else [blob]

    after_c, before_c = _sum_counters(load(after_path)), _sum_counters(load(before_path))
    after_t, prices = _sum_cost(load(after_path))
    before_t, _ = _sum_cost(load(before_path))
    counters = {k: after_c.get(k, 0) - before_c.get(k, 0)
                for k in set(after_c) | set(before_c)}
    tokens = {k: after_t[k] - before_t[k] for k in after_t}
    return counters, tokens, prices


def read_run(profile_dir):
    """-> one row of the model, measured. None if the directory is not a finished profile."""
    need = ("workers-before.json", "workers-after.json", "api-before.json", "api-after.json")
    if not all(os.path.exists(os.path.join(profile_dir, f)) for f in need):
        return None

    wc, tokens, prices = _delta(os.path.join(profile_dir, "workers-before.json"),
                                os.path.join(profile_dir, "workers-after.json"))
    ac, _, _ = _delta(os.path.join(profile_dir, "api-before.json"),
                      os.path.join(profile_dir, "api-after.json"))

    completed = wc.get("jobs.completed", 0)
    calls = wc.get("llm.ok", 0)
    degraded = wc.get("jobs.degraded", 0)
    hits = ac.get("cache.hit", 0) + wc.get("cache.hit", 0)
    misses = ac.get("cache.miss", 0) + wc.get("cache.miss", 0)
    looked_up = hits + misses

    # A cache hit is answered synchronously by the API and never becomes a worker job, so it is
    # NOT in jobs.completed. Dividing the bill by completed jobs alone therefore measures the cost
    # of the answers that did the work and would show no saving from caching at all, however well
    # the cache performed. The denominator that answers "what does serving a skier cost" is every
    # request that got an answer, cached or not.
    served_from_cache = ac.get("jobs.servedFromCache", 0)
    answered = completed + served_from_cache

    # the identity the whole model rests on. A mismatch means the worker's price model and the
    # recorded token counts disagree, and every projection below would inherit the error.
    recomputed = (tokens["promptTokens"] / 1000.0 * prices["promptPer1k"]
                  + tokens["completionTokens"] / 1000.0 * prices["completionPer1k"])
    drift = abs(recomputed - tokens["totalUsd"])

    return {
        "profile": os.path.basename(os.path.normpath(profile_dir)),
        "run": os.path.basename(os.path.dirname(os.path.normpath(profile_dir))),
        "completed": completed,
        "servedFromCache": served_from_cache,
        "answered": answered,
        "calls": calls,
        "degraded": degraded,
        "cacheHits": hits,
        "cacheLookups": looked_up,
        "promptTokens": tokens["promptTokens"],
        "completionTokens": tokens["completionTokens"],
        "usd": tokens["totalUsd"],
        "recomputedUsd": recomputed,
        "drift": drift,
        "prices": prices,
        # the three factors of the model. callsPerAnswer and usdPer1k are per ANSWERED REQUEST,
        # so a cache hit is one answer that made no call - which is how the cache shows up at all.
        "callsPerAnswer": calls / answered if answered else 0.0,
        "usdPerCall": tokens["totalUsd"] / calls if calls else 0.0,
        "usdPer1k": tokens["totalUsd"] / answered * 1000 if answered else 0.0,
        # what the worker's own /metrics reports, which divides by completed jobs only. Identical
        # while nothing is cached, and the gap between the two IS the cache's contribution.
        "usdPer1kWorkerSide": tokens["totalUsd"] / completed * 1000 if completed else 0.0,
        "degradedShare": degraded / completed if completed else 0.0,
        "hitRate": served_from_cache / answered if answered else 0.0,
    }


def print_measured(rows):
    print("\nMeasured, per profile  (an answer is a served request: a worker job or a cache hit)")
    print(f"  {'profile':<22}{'answers':>9}{'cached':>8}{'calls':>7}{'calls/ans':>11}"
          f"{'$/call':>10}{'$/1K':>8}{'degraded':>10}{'hit rate':>10}")
    for r in rows:
        print(f"  {r['profile']:<22}{r['answered']:>9,}{r['servedFromCache']:>8,}{r['calls']:>7,}"
              f"{r['callsPerAnswer']:>11.2f}{r['usdPerCall']:>10.6f}{r['usdPer1k']:>8.2f}"
              f"{r['degradedShare']:>9.0%}{r['hitRate']:>10.0%}")
    if any(r["servedFromCache"] for r in rows):
        print("\n  worker-side $/1K, which divides by completed jobs and so cannot see the cache:")
        for r in rows:
            if r["servedFromCache"]:
                print(f"    {r['profile']:<20} ${r['usdPer1kWorkerSide']:.2f} reported "
                      f"vs ${r['usdPer1k']:.2f} actually paid per answer")

    worst = max(rows, key=lambda r: r["drift"])
    print(f"\n  price identity: worst drift ${worst['drift']:.6f} "
          f"({worst['run']}/{worst['profile']}) -- "
          + ("consistent" if worst["drift"] < 0.01 else "INCONSISTENT, do not trust the projections"))


def print_levers(rows):
    """What each mechanism actually took off the bill, measured against the healthy baseline."""
    base = next((r for r in rows if r["profile"] == "healthy"), None)
    if base is None:
        return
    print(f"\nWhat the two levers are worth, against {base['run']}/healthy "
          f"(${base['usdPer1k']:.2f} per 1K, {base['callsPerAnswer']:.2f} calls/answer)")
    for r in rows:
        if r is base or not r["completed"]:
            continue
        saved = 1 - (r["usdPer1k"] / base["usdPer1k"]) if base["usdPer1k"] else 0
        print(f"  {r['profile']:<22} ${r['usdPer1k']:>6.2f} per 1K   {saved:>5.0%} cheaper   "
              f"{r['callsPerAnswer']:.2f} calls/answer   "
              f"({r['degradedShare']:.0%} degraded, {r['hitRate']:.0%} cache hits)")

    print("\n  Both levers act on calls per answer, not on the price of a call:")
    print(f"    cost per 1K answers  =  1000 x calls/answer x ${base['usdPerCall']:.6f}")
    print(f"    a cache hit rate h scales that by (1 - h), because a hit makes no call at all")


def project(base, hit_rates, degraded_shares):
    """Run the model forward: cost per 1K at hit rates and fallback shares not measured.

    A cached answer makes no model call. A degraded answer makes however many the measured
    degraded profile made, which is not zero - the planner may already have spent one.
    """
    print(f"\nProjected cost per 1K answers, from {base['run']}/{base['profile']} "
          f"(${base['usdPerCall']:.6f} per call, {base['callsPerAnswer']:.2f} calls/answer)")
    header = "  hit rate " + "".join(f"{d:>12.0%}" for d in degraded_shares)
    print(f"  {'':<10}{'fallback share of the answers that do reach the agent':^48}")
    print(header)
    for h in hit_rates:
        cells = []
        for d in degraded_shares:
            # of 1000 requests: h*1000 are served from cache at no cost; of the rest, a share d
            # are degraded and cost DEGRADED_CALLS each, the others cost the full path
            full = base["callsPerAnswer"]
            calls = (1 - h) * ((1 - d) * full + d * base["degradedCallsPerAnswer"])
            cells.append(f"{1000 * calls * base['usdPerCall']:>12.2f}")
        print(f"  {h:>9.0%}" + "".join(cells))


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dirs", nargs="+", help="run directories, or profile directories inside them")
    ap.add_argument("--project", action="store_true",
                    help="also project cost over cache hit rates the runs do not cover")
    ap.add_argument("--csv", help="write the measured rows here")
    args = ap.parse_args()

    # accept a run directory, a profile directory, or a glob of either
    candidates = []
    for d in args.dirs:
        for path in sorted(glob.glob(d)) or [d]:
            if read_run(path):
                candidates.append(path)
            else:
                candidates.extend(sorted(p for p in glob.glob(os.path.join(path, "*"))
                                         if read_run(p)))
    rows = [read_run(p) for p in candidates]
    rows = [r for r in rows if r]
    if not rows:
        sys.exit("no finished profile directories found in: " + " ".join(args.dirs))

    print_measured(rows)
    print_levers(rows)

    if args.project:
        base = next((r for r in rows if r["profile"] == "healthy"), rows[0])
        degraded_run = next((r for r in rows if r["degradedShare"] > 0.5), None)
        if degraded_run is None:
            print("\n  (no profile degraded more than half its answers, so the fallback's "
                  "calls/answer is not measured here and the projection is skipped)")
        else:
            base = dict(base, degradedCallsPerAnswer=degraded_run["callsPerAnswer"])
            print(f"\n  fallback calls/answer taken from {degraded_run['profile']}: "
                  f"{degraded_run['callsPerAnswer']:.2f}")
            project(base, [0.0, 0.1, 0.25, 0.5, 0.75, 0.9], [0.0, 0.25, 0.5, 1.0])

    if args.csv:
        with open(args.csv, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=[k for k in rows[0] if k != "prices"])
            w.writeheader()
            for r in rows:
                w.writerow({k: v for k, v in r.items() if k != "prices"})
        print(f"\nwrote {args.csv}")


if __name__ == "__main__":
    main()
