"""Draw the queue-depth graphs from queue_sampler.py CSV files.

One column per run (for example healthy, slow tail, rate limited), two rows:

    top     jobs waiting in RabbitMQ and jobs running, over time
    bottom  age of the oldest waiting job, with the 15 s admission limit as a dashed line

Every column uses the same y-axis scale, so the runs can be compared at a glance.

    python3 report/sources/plot_queue_depth.py --out report/sources/images/p3a-async/queue_depth.png \\
        "Healthy=queue_healthy.csv" "Slow tail (40% at 15 s)=queue_tail.csv" "Rate limited (30% 429)=queue_429.csv"
"""

import argparse
import csv

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

ADMISSION_LIMIT_S = 15


def load(path):
    t, depth, running, oldest = [], [], [], []
    with open(path) as f:
        for row in csv.DictReader(f):
            t.append(float(row["t_s"]))
            depth.append(float(row["depth"]))
            running.append(float(row["running"]))
            oldest.append(float(row["oldest_s"]))
    return t, depth, running, oldest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", help='one or more "Label=file.csv"')
    parser.add_argument("--out", required=True, help="PNG file to write")
    parser.add_argument("--title", default="Concierge queue under load")
    args = parser.parse_args()

    runs = []
    for item in args.runs:
        label, _, path = item.partition("=")
        runs.append((label, load(path)))

    top = max(max(max(d), max(r)) for _, (_, d, r, _) in runs) or 1
    age_top = max(max(max(o) for _, (_, _, _, o) in runs), ADMISSION_LIMIT_S) * 1.15

    fig, axes = plt.subplots(2, len(runs), figsize=(5.5 * len(runs), 6.5), squeeze=False, sharex="col")
    for col, (label, (t, depth, running, oldest)) in enumerate(runs):
        ax = axes[0][col]
        ax.plot(t, depth, color="#1f4e79", linewidth=2, label="waiting in RabbitMQ")
        ax.plot(t, running, color="#c55a11", linewidth=1.6, linestyle="--", label="running")
        ax.set_ylim(0, top * 1.15)
        ax.set_title(f"{label}\npeak waiting {max(depth):.0f}, peak running {max(running):.0f}", fontsize=11)
        ax.grid(alpha=0.3)
        if col == 0:
            ax.set_ylabel("jobs")
            ax.legend(loc="upper right", fontsize=9)

        ax = axes[1][col]
        ax.plot(t, oldest, color="#2e7d32", linewidth=2, label="oldest waiting job")
        ax.axhline(ADMISSION_LIMIT_S, color="#c0392b", linestyle="--", linewidth=1.5,
                   label=f"admission limit ({ADMISSION_LIMIT_S} s)")
        ax.set_ylim(0, age_top)
        ax.set_xlabel("seconds since start")
        ax.set_title(f"oldest wait peak {max(oldest):.1f} s", fontsize=10)
        ax.grid(alpha=0.3)
        if col == 0:
            ax.set_ylabel("seconds")
            ax.legend(loc="upper right", fontsize=9)

    fig.suptitle(args.title, fontsize=14)
    fig.tight_layout()
    fig.savefig(args.out, dpi=150, facecolor="white")
    print("saved", args.out)


if __name__ == "__main__":
    main()
