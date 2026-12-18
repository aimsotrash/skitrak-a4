"""Draw the end-to-end latency graphs from concierge.jmx result files (.jtl).

One column per run (for example healthy, slow tail, rate limited), two rows:

    top     end-to-end response time per answered job, with bucketed p50 and p95 over the top.
            Jobs that were shed or lost are drawn as red crosses at the top of the axis - they
            happened, but they are not latencies and are kept out of the percentiles.
    bottom  jobs finishing per second, split into answered / shed (503) / lost

Every column shares the same y-axis scale, so the runs can be compared at a glance - which is
the whole point of a before/after pair, and the thing a screenshot of JMeter's own HTML report
cannot promise.

"End-to-end" here is the `concierge end-to-end` transaction: submit, then poll until the job
settles. The submit on its own returns 202 in ~50 ms and says nothing about the agent.

Two decisions worth knowing, because they change the numbers:

  A refused request is not a fast request. A 503 shed at admission comes back in ~45 ms, so
  counting it as a latency sample drags p50 down and makes an overloaded system look quick.
  Shed and timed-out transactions are therefore excluded from p50/p95/p99 and shown separately.

  The axis is scaled to the answered jobs (p99 x 1.5 by default), not to the worst sample.
  A single 60 s timeout would otherwise flatten every real measurement into the bottom tenth of
  the plot. Anything above the cap is drawn at the cap and counted in the panel title.

    python3 report/sources/plot_jmeter_latency.py --out report/sources/images/p3a-async/jmeter_latency.png \\
        "Healthy=runs/healthy/results.jtl" \\
        "Slow tail (40% at 15 s)=runs/tail/results.jtl" \\
        "Rate limited (30% 429)=runs/ratelimit/results.jtl"

It also prints the p50/p95/p99 and the outcome counts for each run, which are the numbers the
report's results table is made of, so they are read off the same samples the graph is drawn from.
"""

import argparse
import collections
import csv
import os

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D

E2E_LABEL = "concierge end-to-end"
OUTCOME_LABEL = "job outcome"

# how each job outcome is counted in the bottom panel. Anything unrecognised counts as lost, so a
# new failure mode shows up in the graph rather than silently vanishing from it.
ANSWERED = {"200", "CACHED"}
SHED = {"503"}

OK_COLOUR, P95_COLOUR, SHED_COLOUR, LOST_COLOUR = "#1f4e79", "#c55a11", "#c0392b", "#7b1fa2"


def load(path):
    """-> (answered, unanswered, outcomes), each a list of (seconds since start, ...).

    A transaction is "answered" when JMeter marked it successful, which it does only when every
    child passed - the submit, every poll, and the synthetic `job outcome` sample that fails when
    the job never reached 'done'. That is a more reliable split than the parent's response code,
    which JMeter aggregates from its children.
    """
    answered, unanswered, outcomes = [], [], []
    with open(path) as f:
        for row in csv.DictReader(f):
            try:
                stamp = int(row["timeStamp"])
            except (KeyError, ValueError):
                continue
            label = row.get("label")
            if label == E2E_LABEL:
                sample = (stamp, int(row["elapsed"]))
                (answered if row.get("success", "").lower() == "true" else unanswered).append(sample)
            elif label == OUTCOME_LABEL:
                code = row.get("responseCode", "")
                kind = "answered" if code in ANSWERED else "shed" if code in SHED else "lost"
                outcomes.append((stamp, kind, code))

    everything = answered + unanswered + [(s, k) for s, k, _ in outcomes]
    if not everything:
        raise SystemExit(f"{path}: no '{E2E_LABEL}' or '{OUTCOME_LABEL}' samples - "
                         f"is this a concierge.jmx result file?")
    start = min(s for s, *_ in everything)
    rebase = lambda rows: [((r[0] - start) / 1000.0, *r[1:]) for r in rows]
    return rebase(answered), rebase(unanswered), rebase(outcomes)


def percentile(values, p):
    if not values:
        return 0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * p / 100))]


def buckets(points, width, value_of):
    """Group (t, ...) points into fixed-width time buckets -> {bucket_mid: [values]}."""
    out = collections.defaultdict(list)
    for point in points:
        out[(int(point[0] // width) * width) + width / 2].append(value_of(point))
    return dict(sorted(out.items()))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", help='one or more "Label=results.jtl"')
    parser.add_argument("--out", required=True, help="PNG file to write")
    parser.add_argument("--title", default="Concierge end-to-end latency under load")
    parser.add_argument("--bucket", type=float, default=5.0,
                        help="seconds per bucket for the p50/p95 lines and the rate (default 5)")
    parser.add_argument("--ymax", type=float, default=None,
                        help="cap the latency axis in ms. The default is the p99 of answered jobs "
                             "x 1.5, so one timeout cannot flatten the plot")
    args = parser.parse_args()

    runs = []
    for item in args.runs:
        label, _, path = item.partition("=")
        runs.append((label, *load(path)))

    # shared scales, so the columns can honestly be compared
    answered_all = [ms for _, answered, _, _ in runs for _, ms in answered]
    ytop = args.ymax or max(percentile(answered_all, 99) * 1.5, 1.0)
    rate_top = 1.0
    for _, _, _, outcomes in runs:
        per_bucket = buckets(outcomes, args.bucket, lambda p: p[1])
        if per_bucket:
            rate_top = max(rate_top, max(len(v) for v in per_bucket.values()) / args.bucket)

    fig, axes = plt.subplots(2, len(runs), figsize=(5.5 * len(runs), 6.5),
                             squeeze=False, sharex="col")

    print()
    for col, (label, answered, unanswered, outcomes) in enumerate(runs):
        values = [ms for _, ms in answered]
        counts = collections.Counter(code for _, _, code in outcomes)
        p50, p95, p99 = (percentile(values, p) for p in (50, 95, 99))
        clipped = sum(1 for v in values if v > ytop)

        # ---- top: answered jobs, their bucketed p50 / p95, and the ones that never answered ----
        ax = axes[0][col]
        ax.scatter([t for t, _ in answered], [min(v, ytop) for v in values],
                   s=4, alpha=0.15, color=OK_COLOUR, linewidths=0)
        grouped = buckets(answered, args.bucket, lambda p: p[1])
        if grouped:
            mids = list(grouped)
            ax.plot(mids, [percentile(grouped[m], 50) for m in mids],
                    color=OK_COLOUR, linewidth=2)
            ax.plot(mids, [percentile(grouped[m], 95) for m in mids],
                    color=P95_COLOUR, linewidth=1.6, linestyle="--")
        if unanswered:
            # at the top of the axis: these are refusals and non-answers, not slow answers
            ax.scatter([t for t, _ in unanswered], [ytop * 0.97] * len(unanswered),
                       s=22, marker="x", color=SHED_COLOUR, linewidths=1.0)
        ax.set_ylim(0, ytop)
        # three short lines rather than one long one: at 5.5in per column a single-line title
        # runs into the neighbouring panel
        third = f", {len(unanswered)} not answered" if unanswered else ""
        if clipped:
            third += f", {clipped} above the axis"
        ax.set_title(f"{label}\np50 {p50:,} · p95 {p95:,} · p99 {p99:,} ms\n"
                     f"{len(values)} answered{third}", fontsize=10)
        ax.grid(alpha=0.3)
        if col == 0:
            ax.set_ylabel("end-to-end, ms (answered jobs)")
            ax.legend(handles=[
                Line2D([], [], marker="o", linestyle="", color=OK_COLOUR, alpha=0.4,
                       markersize=4, label="one answered job"),
                Line2D([], [], color=OK_COLOUR, linewidth=2, label=f"p50 per {args.bucket:g}s"),
                Line2D([], [], color=P95_COLOUR, linewidth=1.6, linestyle="--",
                       label=f"p95 per {args.bucket:g}s"),
                Line2D([], [], marker="x", linestyle="", color=SHED_COLOUR,
                       label="shed or lost"),
            ], loc="upper right", fontsize=8)

        # ---- bottom: outcomes per second -------------------------------------------------
        ax = axes[1][col]
        style = {"answered": (OK_COLOUR, "-", 2.0), "shed": (SHED_COLOUR, "--", 1.6),
                 "lost": (LOST_COLOUR, ":", 1.8)}
        for kind, (colour, dash, width) in style.items():
            grouped = buckets([o for o in outcomes if o[1] == kind], args.bucket, lambda p: 1)
            if not grouped:
                continue
            mids = list(grouped)
            ax.plot(mids, [len(grouped[m]) / args.bucket for m in mids],
                    color=colour, linestyle=dash, linewidth=width, label=kind)
        ax.set_ylim(0, rate_top * 1.45)   # headroom so the legend clears the lines
        ax.set_xlabel("seconds since start")
        ax.set_title(" · ".join(f"{c} {n}" for c, n in sorted(counts.items())) or "no outcomes",
                     fontsize=9)
        ax.grid(alpha=0.3)
        if col == 0:
            ax.set_ylabel("jobs/s")
        # every column gets its own legend here: which kinds appear differs between profiles,
        # and an unlabelled red line in the degraded column is the one a reader most needs named
        if ax.get_legend_handles_labels()[0]:
            ax.legend(loc="upper right", fontsize=8)

        # ---- the row of the report's table, straight from these samples -------------------
        print(f"  {label}")
        print(f"    answered {len(values)}  p50 {p50} ms  p95 {p95} ms  p99 {p99} ms  "
              f"max {max(values) if values else 0} ms")
        print(f"    not answered {len(unanswered)}  outcomes {dict(sorted(counts.items()))}")

    fig.suptitle(args.title, fontsize=14)
    fig.tight_layout()
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    fig.savefig(args.out, dpi=150, facecolor="white")
    print(f"\nsaved {args.out}")


if __name__ == "__main__":
    main()
