"""Condense JMeter runs for the report (the per-request results.jtl files are GBs and not committed):
  python3 summarize.py results/<run> [...]
writes <run>/timeline.csv (10 s buckets: requests/s and GET p50/p99) and one row per run into results/runs.csv:
throughput, GET/POST p50/p95/p99, errors, average CPU of the DB and the servers, DB transactions/s and the stats-cache
hit rate (counters at the end minus at the start of the measured run, both servers). CPU and DB transactions/s are
averaged over the measured window only (after the 30 s ramp-up, until the last request): the monitors run a little
longer, and idle samples would pull the averages down. the window is saved in <run>/window.txt (UTC, as the hosts log)."""
import csv
import datetime
import json
import os
import re
import statistics as st
import sys

FIELDS = ["run", "pool", "cache_ttl_ms", "reads", "rate_cap", "requests", "req_s", "get_p50", "get_p95", "get_p99",
          "post_p50", "post_p95", "post_p99", "errors", "db_cpu", "server_cpu", "db_tps", "cache_hit_pct"]


def pct(v, q):
    return v[min(len(v) - 1, int(q / 100 * len(v)))] if v else 0


def cache_delta(d):
    hits = miss = 0
    for n in (1, 2):
        try:
            a = json.load(open(f"{d}/hosts/metrics-server-{n}.json")).get("statsCache", {})
            b = json.load(open(f"{d}/hosts/metrics0-server-{n}.json")).get("statsCache", {})
        except (OSError, ValueError):
            continue
        hits += a.get("hits", 0) - b.get("hits", 0)
        miss += a.get("misses", 0) - b.get("misses", 0)
    return round(100 * hits / (hits + miss), 1) if hits + miss else ""


def summarize(d):
    get, post, buckets = [], [], {}
    errors = n = 0
    t0 = t1 = None
    with open(f"{d}/results.jtl") as f:
        for r in csv.DictReader(f):
            ts, e = int(r["timeStamp"]), int(r["elapsed"])
            t0 = ts if t0 is None else min(t0, ts)
            t1 = ts if t1 is None else max(t1, ts)
            n += 1
            errors += r["success"] != "true"
            b = buckets.setdefault(ts // 10000, [0, []])
            b[0] += 1
            if r["label"] == "GET stats":
                get.append(e)
                b[1].append(e)
            else:
                post.append(e)
    with open(f"{d}/timeline.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["t_s", "req_s", "get_p50", "get_p99"])
        for k in sorted(buckets):
            c, g = buckets[k][0], sorted(buckets[k][1])
            w.writerow([k * 10 - t0 // 10000 * 10, round(c / 10), pct(g, 50), pct(g, 99)])
    get.sort()
    post.sort()
    utc = lambda ms: datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).strftime("%H:%M:%S")
    lo, hi = utc(t0 + 30000), utc(t1)   # runs never cross midnight UTC
    with open(f"{d}/window.txt", "w") as f:
        f.write(f"{lo} {hi}\n")
    inside = lambda rs: [x for x in rs if lo <= x["time"] <= hi]
    cpu = lambda h: round(st.mean(float(x["cpu_busy_pct"]) for x in inside(csv.DictReader(open(f"{d}/hosts/{h}.csv")))))
    tps = st.mean(float(x["tps"]) for x in inside(csv.DictReader(open(f"{d}/hosts/db_metrics.csv"))) if x["tps"])
    cfg = open(f"{d}/config.txt").read() if os.path.exists(f"{d}/config.txt") else ""
    m = lambda pat, default: (re.search(pat, cfg) or [None, default])[1]
    return {"run": os.path.basename(d), "pool": m(r"pool=(\d+)", 8), "cache_ttl_ms": m(r"ttl=(\d+)", 0),
            "reads": "skew 80/20" if "hotPct=80" in cfg or "skew" in d else "uniform",
            # fixed-* runs: measure.sh caps at 10K/s unless -Jrate=100000000; maxrate-*: that cap failed (timer bug)
            "rate_cap": "none" if "rate=100000000" in cfg or "uncapped" in d else "none (timer bug)" if "maxrate" in d
            else "333/s" if "rate=20000" in cfg else "10K/s" if "fixed" in d else "333/s",
            "requests": n, "req_s": round(n / ((t1 - t0) / 1000)), "get_p50": pct(get, 50), "get_p95": pct(get, 95),
            "get_p99": pct(get, 99), "post_p50": pct(post, 50), "post_p95": pct(post, 95), "post_p99": pct(post, 99),
            "errors": errors, "db_cpu": cpu("db-1"), "server_cpu": round((cpu("server-1") + cpu("server-2")) / 2),
            "db_tps": round(tps), "cache_hit_pct": cache_delta(d)}


if __name__ == "__main__":
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results", "runs.csv")
    old = {r["run"]: r for r in csv.DictReader(open(out))} if os.path.exists(out) else {}
    for d in sys.argv[1:]:
        row = summarize(d.rstrip("/"))
        old[row["run"]] = row
        print(", ".join(f"{k}={row[k]}" for k in FIELDS))
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        w.writeheader()
        w.writerows(old[k] for k in sorted(old))
