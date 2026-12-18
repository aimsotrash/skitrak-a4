"""Figures for the Part A reports, from load-tests/jmeter/results (runs.csv, each run's timeline.csv and hosts/).
stdlib + matplotlib:  uv run --with matplotlib python3 plots.py"""
import csv
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

HERE = os.path.dirname(os.path.abspath(__file__))
RES = os.path.join(HERE, "..", "..", "load-tests", "jmeter", "results")
OUT = os.path.join(HERE, "images")
os.makedirs(OUT, exist_ok=True)
plt.rcParams.update({"font.size": 7, "axes.titlesize": 7.5, "axes.labelsize": 7, "legend.fontsize": 6,
                     "axes.spines.top": False, "axes.spines.right": False, "lines.linewidth": 1})
BEFORE, AFTER, GREY = "#8a8f98", "#1f6fb2", "#c9ccd1"
RUNS = {r["run"]: r for r in csv.DictReader(open(f"{RES}/runs.csv"))}
SERVER = {r["run"]: r for r in csv.DictReader(open(f"{RES}/alb_server_side.csv"))}


def rows(path):
    with open(path) as f:
        return list(csv.DictReader(f))


def save(fig, name):
    fig.tight_layout(pad=0.4)
    fig.savefig(os.path.join(OUT, name), dpi=220)
    plt.close(fig)


def bars(ax, labels, values, colors, fmt="{:,.0f}"):
    b = ax.bar(labels, values, color=colors, width=0.65)
    for rect, v in zip(b, values):
        ax.text(rect.get_x() + rect.get_width() / 2, rect.get_height(), fmt.format(v), ha="center", va="bottom", fontsize=6)
    ax.tick_params(axis="x", labelsize=6)


def max_rate():
    # throughput with no rate cap: pool sizes, then the cache (all on the same fleet, same session)
    runs = [("pool 8", "fixed-max-p8"), ("pool 32", "fixed-max-p32"), ("pool 8\n(again, end)", "fixed-max-p8-again"),
            ("pool 32\nskewed", "fixed-max-p32-skew"), ("pool 32 skewed\n+ cache 10 s", "fixed-max-p32-cache10s-skew")]
    fig, (a, b) = plt.subplots(1, 2, figsize=(6.6, 2.0))
    colors = [BEFORE, BEFORE, GREY, BEFORE, AFTER]
    bars(a, [l for l, _ in runs], [int(RUNS[r]["req_s"]) / 1000 for _, r in runs], colors, "{:.1f}K")
    a.set(ylabel="requests/s (thousands)", title="Max throughput (1,000 users, no rate cap)")
    bars(b, [l for l, _ in runs], [int(RUNS[r]["db_cpu"]) for _, r in runs], colors, "{:.0f}%")
    b.set(ylabel="DB CPU (avg %)", title="Database CPU in the same runs", ylim=(0, 100))
    save(fig, "max_rate.png")


def fixed_rate():
    # same load (10K req/s) for every config: what each change costs the database
    runs = [("pool 8", "fixed-p8"), ("16", "fixed-p16"), ("32", "fixed-p32"), ("64", "fixed-p64"),
            ("32\nskewed", "fixed-p32-skew"), ("skewed\n+cache 2 s", "fixed-p32-cache-skew"), ("skewed\n+cache 10 s", "fixed-p32-cache10s-skew")]
    colors = [BEFORE] * 5 + [AFTER] * 2
    fig, (a, b) = plt.subplots(1, 2, figsize=(6.6, 1.9))
    bars(a, [l for l, _ in runs], [int(RUNS[r]["db_tps"]) / 1000 for _, r in runs], colors, "{:.1f}K")
    a.set(ylabel="DB transactions/s (thousands)", title="DB work at a fixed 10K req/s")
    bars(b, [l for l, _ in runs], [int(RUNS[r]["db_cpu"]) for _, r in runs], colors, "{:.0f}%")
    b.set(ylabel="DB CPU (avg %)", title="DB CPU at a fixed 10K req/s", ylim=(0, 60))
    save(fig, "fixed_rate.png")


def timeline():
    # throughput and DB CPU over time, max rate, skewed reads: without vs with the 10 s cache
    fig, (a, b) = plt.subplots(1, 2, figsize=(6.6, 1.9))
    for run, label, color in (("fixed-max-p32-skew", "no cache", BEFORE), ("fixed-max-p32-cache10s-skew", "cache 10 s", AFTER)):
        t = [r for r in rows(f"{RES}/{run}/timeline.csv") if int(r["t_s"]) >= 0]
        a.plot([int(r["t_s"]) / 60 for r in t], [int(r["req_s"]) / 1000 for r in t], color=color, label=label)
        cpu = rows(f"{RES}/{run}/hosts/db-1.csv")
        b.plot([i * 5 / 60 for i in range(len(cpu))], [float(r["cpu_busy_pct"]) for r in cpu], color=color, label=label)
    a.set(xlabel="minutes", ylabel="requests/s (thousands)", title="Throughput over the run (max rate, skewed)")
    b.set(xlabel="minutes", ylabel="DB CPU %", title="DB CPU over the run", ylim=(0, 100))
    a.legend(frameon=False)
    save(fig, "timeline.png")


def latency_split():
    # p99 seen by JMeter on the laptop vs p99 inside the servers (ALB TargetResponseTime), fixed 10K req/s
    runs = [("pool 8", "fixed-p8"), ("32", "fixed-p32"), ("64", "fixed-p64"), ("32\nskewed", "fixed-p32-skew"),
            ("skewed\n+cache 2 s", "fixed-p32-cache-skew"), ("skewed\n+cache 10 s", "fixed-p32-cache10s-skew")]
    x = range(len(runs))
    fig, ax = plt.subplots(figsize=(3.3, 1.9))
    ax.bar([i - 0.2 for i in x], [int(RUNS[r]["get_p99"]) for _, r in runs], 0.4, color=GREY, label="client (laptop) GET p99")
    ax.bar([i + 0.2 for i in x], [float(SERVER[r]["server_p99_ms"]) for _, r in runs], 0.4, color=AFTER,
           label="inside the servers p99 (ALB)")
    ax.set_xticks(list(x), [l for l, _ in runs], fontsize=6)
    ax.set(ylabel="ms", title="p99 at 10K req/s: client vs server side")
    ax.legend(frameon=False)
    save(fig, "latency_split.png")


def secs(hms):
    h, m, s = map(int, hms.split(":"))
    return h * 3600 + m * 60 + s


def resources():
    # CPU of every host over the measured window, max rate, uniform reads: no cache vs 10 s cache
    hosts = [("server-1", AFTER), ("server-2", "#6aa6d8"), ("db-1", "#c0392b"), ("consumer-1", "#7d5ba6"), ("broker-1", BEFORE)]
    fig, axes = plt.subplots(1, 2, figsize=(6.6, 1.9), sharey=True)
    for ax, (run, title) in zip(axes, (("fixed-max-p32-uni", "No cache (pool 32)"), ("fixed-max-p32-cache10s-uni", "Cache 10 s (pool 32)"))):
        t0, t1 = map(secs, open(f"{RES}/{run}/window.txt").read().split())
        for h, color in hosts:
            pts = [(secs(r["time"]) - t0, float(r["cpu_busy_pct"])) for r in rows(f"{RES}/{run}/hosts/{h}.csv")
                   if t0 <= secs(r["time"]) <= t1]
            ax.plot([p[0] / 60 for p in pts], [p[1] for p in pts], color=color, label=h if h.startswith("server") else h[:-2])
        ax.set(xlabel="minutes", title=f"{title}: CPU per host, max rate, uniform", ylim=(0, 100))
    axes[0].set_ylabel("CPU busy %")
    axes[1].legend(frameon=False, ncol=2)
    save(fig, "resources.png")


def max_uniform():
    # uniform reads, no rate cap, second fleet: no cache / cache 10 s / no cache again (brackets the drift)
    runs = [("no cache", "fixed-max-p32-uni"), ("cache 10 s", "fixed-max-p32-cache10s-uni"), ("no cache\n(again)", "fixed-max-p32-uni-again")]
    colors = [BEFORE, AFTER, BEFORE]
    fig, (a, b) = plt.subplots(1, 2, figsize=(6.6, 1.8))
    bars(a, [l for l, _ in runs], [int(RUNS[r]["req_s"]) / 1000 for _, r in runs], colors, "{:.1f}K")
    a.set(ylabel="requests/s (thousands)", title="Max throughput, uniform reads (pool 32)")
    bars(b, [l for l, _ in runs], [int(RUNS[r]["db_cpu"]) for _, r in runs], colors, "{:.0f}%")
    b.set(ylabel="DB CPU (avg %)", title="Database CPU in the same runs", ylim=(0, 100))
    save(fig, "max_uniform.png")


def combined():
    # @83: swipes at 10K/s with and without the concierge running on a degraded (40% @ 15 s) course mock
    base, both = (list(csv.DictReader(open(f"{RES}/{r}/timeline.csv"))) for r in ("fixed-final-swipes-only-2", "fixed-final-swipes-with-concierge"))
    q = list(csv.DictReader(open(f"{RES}/../../runs/concierge-course-20261217-225850/tail/queue.csv")))
    off = 77  # concierge started 77 s after the swipe run (06:59:30 vs 06:58:13 UTC)
    fig, (a, b, c) = plt.subplots(1, 3, figsize=(9.6, 2.1))
    for rows, col, lab in ((base, BEFORE, "swipes only"), (both, AFTER, "swipes + concierge")):
        t = [int(r["t_s"]) / 60 for r in rows]
        a.plot(t, [int(r["req_s"]) / 1000 for r in rows], color=col, label=lab)
        b.plot(t, [int(r["get_p99"]) for r in rows], color=col, label=lab)
    for ax in (a, b): ax.axvspan(off / 60, (off + 270) / 60, color=GREY, alpha=0.35, lw=0)
    a.set(xlabel="minutes", ylabel="requests/s (thousands)", title="Swipe API throughput", ylim=(0, 12)); a.legend(frameon=False, fontsize=7)
    b.set(xlabel="minutes", ylabel="GET p99 (ms)", title="Swipe API p99 (shaded: concierge on)", ylim=(0, 120))
    c.plot([float(r["t_s"]) / 60 for r in q], [int(r["depth"]) for r in q], color=AFTER)
    c.set(xlabel="minutes since concierge start", ylabel="jobs waiting", title="Concierge queue (40% of LLM calls 15 s)")
    save(fig, "combined_run.png")


if __name__ == "__main__":
    combined()
    max_uniform()
    resources()
    max_rate()
    fixed_rate()
    timeline()
    latency_split()

