#!/usr/bin/env bash
# run one JMeter scenario against the ALB and keep its results:
#   bash run.sh <baseline|stress|smoke> <host> <label> [extra -J options...]
#   e.g. bash run.sh baseline skitrak-alb-123.us-west-2.elb.amazonaws.com before
#   skewed reads (80% of reads on the 20% most active skiers): add -JhotPct=80 -JhotSkiers=20000
# writes results/<scenario>-<label>/ : results.jtl (every request), report/ (HTML dashboard: p50/p95/p99,
# throughput over time, errors) and summary.txt. runs from the laptop: keep the same network for before and after,
# and allow its public IP on port 80 in the ALB security group
# resource graphs: start monitoring/host_stats.sh and db_monitor.py on the hosts for the same window
set -euo pipefail
cd "$(dirname "$0")"
scenario=${1:?scenario: baseline, stress or smoke}; host=${2:?host}; label=${3:?label, e.g. before or after}
shift 3

case $scenario in
  # the spec's baseline: 1000 users, 5 min, ~100K calls (20,000/min), 70% reads
  baseline) props=(-Jthreads=1000 -Jrampup=30 -Jduration=300 -Jrate=20000) ;;
  # the spec's stress: 500 users, 30 min, 200K-500K calls (500K = ~16,700/min), mixed
  stress)   props=(-Jthreads=500 -Jrampup=60 -Jduration=1800 -Jrate=16700) ;;
  # a quick check that the plan and the target work: 20 users, 30 s
  smoke)    props=(-Jthreads=20 -Jrampup=5 -Jduration=30 -Jrate=1200) ;;
  *) echo "unknown scenario $scenario" >&2; exit 1 ;;
esac

out=results/$scenario-$label
[ -e "$out" ] && { echo "$out exists, pick another label" >&2; exit 1; }
mkdir -p "$out"
# 1000 threads need more than the default 1 GB heap
JVM_ARGS="${JVM_ARGS:--Xms1g -Xmx2g}" jmeter -n -t skitrak.jmx -Jhost="$host" "${props[@]}" "$@" \
  -l "$out/results.jtl" -j "$out/jmeter.log" -e -o "$out/report" | tee "$out/summary.txt"
