"""Record the concierge queue once a second, for the queue-depth graphs.

Reads GET /concierge/metrics and appends one CSV line per sample:

    t_s        seconds since the sampler started
    depth      jobs waiting in RabbitMQ (concierge.jobs)
    running    jobs a worker is working on right now
    oldest_s   how long the oldest waiting job has been waiting (admission refuses above 15 s)

Only the Python standard library is used, so it runs on any laptop with python3. It needs no AWS
access: point --url at the API (localhost, or the EC2 / load-balancer address) and press Ctrl+C
when the load test is over.

    python3 concierge/scripts/queue_sampler.py --out queue_healthy.csv
    python3 concierge/scripts/queue_sampler.py --url http://<api-host>:8090 --out queue_tail.csv
"""

import argparse
import csv
import json
import time
import urllib.request


def sample(url: str, timeout: float):
    with urllib.request.urlopen(f"{url}/concierge/metrics", timeout=timeout) as response:
        queue = json.load(response).get("queueNow", {})
    return (queue.get("brokerDepth") or 0, queue.get("running") or 0, queue.get("oldestQueuedS") or 0)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--url", default="http://localhost:8090", help="concierge API base URL")
    parser.add_argument("--out", required=True, help="CSV file to write")
    parser.add_argument("--interval", type=float, default=1.0, help="seconds between samples")
    args = parser.parse_args()

    start = time.time()
    misses = 0
    with open(args.out, "w", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["t_s", "depth", "running", "oldest_s"])
        print(f"sampling {args.url}/concierge/metrics every {args.interval:g} s -> {args.out} (Ctrl+C to stop)")
        try:
            while True:
                tick = time.time()
                try:
                    depth, running, oldest = sample(args.url, timeout=max(0.5, args.interval * 2))
                    t = round(tick - start, 1)
                    writer.writerow([t, depth, running, oldest])
                    f.flush()           # keep the file complete even if the sampler is killed
                    print(f"{t:7.1f}s  depth={depth:<5} running={running:<4} oldest={oldest}s")
                except Exception as e:  # the API can be busy or restarting; skip this second
                    misses += 1
                    print(f"  sample failed ({type(e).__name__}); trying again")
                time.sleep(max(0.0, args.interval - (time.time() - tick)))
        except KeyboardInterrupt:
            pass
    print(f"stopped after {time.time() - start:.0f} s ({misses} failed samples). Saved {args.out}")


if __name__ == "__main__":
    main()
