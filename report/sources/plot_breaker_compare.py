"""Two breaker timelines side by side, e.g. the original rule against the failure-rate rule under the same
load. Each column: share of failed model attempts in the last 10 s with the breaker's state shaded
(top), and full vs fallback answers per second (bottom). Uses plot_breaker_timeline.py's helpers.

    python3 plot_breaker_compare.py --out images/breaker_old_vs_new.png \
        --left  breaker_tail_old_policy.csv  --left-since 70  --left-until 330 --left-title "original rule" \
        --right breaker_three_profiles.csv   --right-since 376 --right-until 636 --right-title "failure-rate rule"
"""

import argparse

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from plot_breaker_timeline import (STATE_COLOURS, THRESHOLD, counter_rate, load, per_second, shade_states,
                                   smooth)


def crop(series, since, until):
    keep = [i for i, t in enumerate(series["t"]) if since <= t <= until]
    out = {k: [v[i] for i in keep] for k, v in series.items()}
    out["t"] = [t - since for t in out["t"]]
    return out


def column(top, bottom, s, title, threshold):
    shade_states(top, s["t"], s["state"])
    rate = counter_rate(s["t"], s["ok"], s["bad"])
    top.plot(s["t"], [r * 100 for r in rate], color="#1f4e79", lw=1.2)
    if threshold:
        top.axhline(THRESHOLD * 100, color="#d9534f", ls="--", lw=1)
    trips = sum(1 for a, b in zip(s["state"], s["state"][1:]) if b == "open" and a != "open")
    top.set_title(f"{title}: {trips} openings", fontsize=9)
    top.set_ylim(-3, 103)
    full = [j - f for j, f in zip(per_second(s["t"], s["jobs"]), per_second(s["t"], s["fallbacks"]))]
    fallback = per_second(s["t"], s["fallbacks"])
    bottom.stackplot(s["t"], smooth([max(0.0, v) for v in full]), smooth(fallback),
                     colors=["#5b9bd5", "#d9534f"], alpha=0.8)
    bottom.set_xlabel("seconds since the load started")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--out", required=True)
    for side in ("left", "right"):
        p.add_argument(f"--{side}", required=True, help="breaker_sampler.py CSV")
        p.add_argument(f"--{side}-since", type=float, default=0.0)
        p.add_argument(f"--{side}-until", type=float, default=1e9)
        p.add_argument(f"--{side}-title", default=side)
    a = p.parse_args()

    left = crop(load(a.left), a.left_since, a.left_until)
    right = crop(load(a.right), a.right_since, a.right_until)

    fig, axes = plt.subplots(2, 2, figsize=(9, 4.6), sharex="col", sharey="row",
                             gridspec_kw={"height_ratios": [3, 2]})
    column(axes[0][0], axes[1][0], left, a.left_title, threshold=any(c > 0 for c in left["calls"]))
    column(axes[0][1], axes[1][1], right, a.right_title, threshold=any(c > 0 for c in right["calls"]))
    axes[0][0].set_ylabel("failed attempts (%)")
    axes[1][0].set_ylabel("answers / s")

    handles = [plt.Line2D([], [], color="#1f4e79", lw=1.2), plt.Line2D([], [], color="#d9534f", ls="--", lw=1),
               plt.Rectangle((0, 0), 1, 1, color=STATE_COLOURS["open"], alpha=0.25),
               plt.Rectangle((0, 0), 1, 1, color="#5b9bd5", alpha=0.8),
               plt.Rectangle((0, 0), 1, 1, color="#d9534f", alpha=0.8)]
    labels = ["failed model attempts, last 10 s", "70 % threshold (failure-rate rule)", "breaker open",
              "full answers / s", "fallback answers / s"]
    fig.legend(handles, labels, loc="upper center", ncol=5, fontsize=7, frameon=False)
    fig.tight_layout(rect=(0, 0, 1, 0.94))
    fig.savefig(a.out, dpi=200)
    print(f"wrote {a.out}")


if __name__ == "__main__":
    main()
