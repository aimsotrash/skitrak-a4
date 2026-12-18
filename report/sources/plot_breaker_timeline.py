"""Draw the model circuit breaker's timeline from a breaker_sampler.py CSV.

Top panel: the share of model calls that failed in the breaker's 10 s window, with the 70 % opening
threshold, and the breaker's state as shading (open = red, half-open = amber).
Bottom panel: answers per second, full (model-written) and fallback (written without the model).

    python3 plot_breaker_timeline.py --out images/breaker_outage.png breaker_outage.csv
    python3 plot_breaker_timeline.py --out images/breaker_profiles.png breaker_three_profiles.csv \
        --mark 0=healthy --mark 290=tail --mark 580="rate limited"

--mark adds a labelled vertical line at a time in seconds (repeatable), e.g. where a profile starts.
--since/--until crop the trace to those sampler seconds; the time axis then starts at 0 at --since, and
--mark times are given in the sampler's own seconds (they are shifted the same way).
With several workers in the CSV, the window figures are averaged and the counters summed per second.
"""

import argparse
import csv
from collections import defaultdict

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

THRESHOLD = 0.70
STATE_COLOURS = {"open": "#d9534f", "half_open": "#f0ad4e"}


def load(path):
    """Rows grouped by whole second: mean window rate, worst state, summed counters."""
    by_second = defaultdict(list)
    with open(path, newline="") as f:
        for row in csv.DictReader(f):
            by_second[int(float(row["t_s"]))].append(row)
    seconds = sorted(by_second)
    rank = {"closed": 0, "half_open": 1, "open": 2}
    series = {"t": [], "rate": [], "calls": [], "state": [], "jobs": [], "fallbacks": [], "ok": [], "bad": []}
    for s in seconds:
        rows = by_second[s]
        series["t"].append(s)
        series["rate"].append(sum(float(r["window_failure_rate"]) for r in rows) / len(rows))
        series["calls"].append(sum(int(r["window_calls"]) for r in rows))
        series["state"].append(max((r["state"] for r in rows), key=lambda st: rank.get(st, 0)))
        series["jobs"].append(sum(int(r["jobs_completed"]) for r in rows))
        series["fallbacks"].append(sum(int(r["fallback_answers"]) for r in rows))
        series["ok"].append(sum(int(r["llm_ok"]) for r in rows))
        series["bad"].append(sum(int(r["llm_timeout"]) + int(r["llm_rate_limited"]) for r in rows))
    return series


def counter_rate(t, ok, bad, window=10):
    """Share of failed model attempts over the last `window` seconds, from the cumulative counters.
    Used when the breaker keeps no window of its own (the original consecutive-failure rule)."""
    out = []
    for i in range(len(t)):
        j = i
        while j > 0 and t[i] - t[j - 1] <= window:
            j -= 1
        attempts = (ok[i] - ok[j]) + (bad[i] - bad[j])
        out.append((bad[i] - bad[j]) / attempts if attempts > 0 else 0.0)
    return out


def per_second(t, counter):
    """Turn a cumulative counter into a per-second rate (0 where a worker restarted)."""
    out = [0.0]
    for i in range(1, len(t)):
        dt = max(1, t[i] - t[i - 1])
        out.append(max(0, counter[i] - counter[i - 1]) / dt)
    return out


def smooth(values, width=5):
    """Trailing mean over `width` samples, so per-second answer counts read as a rate."""
    out = []
    for i in range(len(values)):
        window = values[max(0, i - width + 1): i + 1]
        out.append(sum(window) / len(window))
    return out


def shade_states(ax, t, states):
    start = None
    for i, state in enumerate(states + ["closed"]):
        current = states[start] if start is not None else None
        if start is not None and state != current:
            ax.axvspan(t[start], t[min(i, len(t) - 1)], color=STATE_COLOURS[current], alpha=0.25, lw=0)
            start = None
        if start is None and state in STATE_COLOURS and i < len(states):
            start = i


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("csv", help="CSV written by concierge/scripts/breaker_sampler.py")
    parser.add_argument("--out", required=True, help="image file to write (.png or .pdf)")
    parser.add_argument("--mark", action="append", default=[], help="SECONDS=label, a labelled vertical line")
    parser.add_argument("--title", default="", help="optional figure title")
    parser.add_argument("--since", type=float, default=None, help="drop samples before this sampler second")
    parser.add_argument("--until", type=float, default=None, help="drop samples after this sampler second")
    args = parser.parse_args()

    s = load(args.csv)
    start = args.since if args.since is not None else 0.0
    keep = [i for i, t in enumerate(s["t"])
            if (args.since is None or t >= args.since) and (args.until is None or t <= args.until)]
    s = {k: [v[i] for i in keep] for k, v in s.items()}
    s["t"] = [t - start for t in s["t"]]
    if not s["t"]:
        raise SystemExit(f"{args.csv} has no samples")
    # the breaker's own window empties while it is open (no calls go out), so its rate would read 0 %
    # during an outage; the share of failed attempts from the counters shows what the probes are seeing
    has_window = any(c > 0 for c in s["calls"])
    rate = counter_rate(s["t"], s["ok"], s["bad"])
    full = [j - f for j, f in zip(per_second(s["t"], s["jobs"]), per_second(s["t"], s["fallbacks"]))]
    fallback = per_second(s["t"], s["fallbacks"])
    full, fallback = smooth(full), smooth(fallback)

    fig, (top, bottom) = plt.subplots(2, 1, figsize=(8, 4.8), sharex=True,
                                      gridspec_kw={"height_ratios": [3, 2]})
    shade_states(top, s["t"], s["state"])
    top.plot(s["t"], [r * 100 for r in rate], color="#1f4e79", lw=1.4, label="failed model attempts, last 10 s")
    if has_window:   # the failure-rate rule; the original consecutive rule has no threshold to draw
        top.axhline(THRESHOLD * 100, color="#d9534f", ls="--", lw=1, label="opening threshold (70 %)")
    top.set_ylim(-3, 103)
    top.set_ylabel("failed (%)")
    handles, labels = top.get_legend_handles_labels()
    for state, colour in STATE_COLOURS.items():
        if state in s["state"]:
            handles.append(plt.Rectangle((0, 0), 1, 1, color=colour, alpha=0.25))
            labels.append(f"breaker {state.replace('_', '-')}")
    top.legend(handles, labels, loc="lower left", bbox_to_anchor=(0, 1.0), fontsize=7, frameon=False, ncol=4)

    bottom.stackplot(s["t"], [max(0.0, v) for v in full], fallback,
                     colors=["#5b9bd5", "#d9534f"], alpha=0.8, labels=["full answers", "fallback answers"])
    bottom.set_ylabel("answers / s (5 s mean)")
    bottom.set_xlabel("time (s)" if args.since is None else "seconds since the load started")
    bottom.legend(loc="lower left", bbox_to_anchor=(0, 1.0), fontsize=7, frameon=False, ncol=2)

    for mark in args.mark:
        at, _, label = mark.partition("=")
        x = float(at) - start
        for ax in (top, bottom):
            ax.axvline(x, color="grey", lw=0.8, ls=":")
        top.text(x, 50, f" {label} ", fontsize=7, rotation=90, va="center", ha="right", color="dimgrey",
                 bbox={"facecolor": "white", "edgecolor": "none", "alpha": 0.7, "pad": 0.5})

    if args.title:
        fig.suptitle(args.title, fontsize=9)
    fig.tight_layout()
    fig.savefig(args.out, dpi=200)
    print(f"wrote {args.out} ({len(s['t'])} seconds, states seen: {sorted(set(s['state']))})")


if __name__ == "__main__":
    main()
