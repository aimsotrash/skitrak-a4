#!/usr/bin/env bash
#
# Run concierge.jmx against one mock-LLM profile and collect everything the report needs.
#
#   ./run-concierge.sh healthy
#   ./run-concierge.sh tail
#   ./run-concierge.sh ratelimit
#   ./run-concierge.sh all                 # all three, back to back, into one timestamped folder
#
# Which mock:
#
#   ./run-concierge.sh --mock ours   all   # tools/mock-llm (default) - our mock, port 9000
#   ./run-concierge.sh --mock course all   # tools/course-mock-llm   - the course's, port 9001
#
# The two differ in more than the port. Ours takes profile changes at runtime through
# POST /admin/config; the course's reads its knobs once at startup, so a profile change there is a
# container recreate, which is slower. The course's also never returns a tool call, so the stack
# must be running with AGENT_PLANNER=deterministic - that is what course-mock.yml sets, and this
# script refuses to run if it is not in effect, because the numbers would silently be from the
# wrong configuration. tools/course-mock-llm/README.md explains why.
#
# Before a course run, bring the stack up against it:
#   cd deployment/local && docker compose -f docker-compose.yml -f course-mock.yml up -d
#
# Anything after the profile is passed through to JMeter, so the load level is tunable:
#
#   ./run-concierge.sh healthy -Jrate=1200 -Jthreads=96 -Jduration=600
#
# Each run writes into load-tests/runs/concierge-<stamp>/<profile>/:
#
#   settings.txt         what was run, so a number in the report can be traced back to it
#   api-before.json      GET /concierge/metrics  (submit side: submitted, shed, cache hits)
#   api-after.json
#   workers-before.json  GET :8091../metrics     (outcome side: degraded, breaker, token cost)
#   workers-after.json
#   queue.csv            queue depth / running / oldest-waiting, once a second (queue_sampler.py)
#   results.jtl          the raw samples
#   html/index.html      JMeter's own report - the latency-over-time graphs live here
#   jmeter.log
#
# Two processes, two metrics endpoints. The API counts what it admitted or shed; the worker counts
# what the agent actually did, which is where degraded answers, the breaker and the token bill
# live. The summary below reads both, and sums the workers when more than one is running.
#
# The figures for the report then come from:
#   cd report
#   python3 plot_queue_depth.py    --out images/p3a-async/queue_depth.png    "Healthy=<run>/healthy/queue.csv" ...
#   python3 plot_jmeter_latency.py --out images/p3a-async/jmeter_latency.png "Healthy=<run>/healthy/results.jtl" ...

set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../.." && pwd)"
COMPOSE_DIR="$REPO/deployment/local"
SAMPLER="$REPO/concierge/scripts/queue_sampler.py"

API="${API:-http://localhost:8090}"
MOCK_KIND="ours"            # ours | course, set by --mock
# docker compose publishes the workers on 8091-8095, one per scaled replica
WORKER_HOST="${WORKER_HOST:-localhost}"
WORKER_PORTS="${WORKER_PORTS:-8091 8092 8093 8094 8095}"

compose() {
  # remote mode: the stack runs on EC2, so the docker command goes over SSH with the mock's settings
  local envs; envs="$(env | grep '^MOCK_LLM_' | tr '\n' ' ')"
  ssh -i "$SSH_KEY" "$SSH_TARGET" "cd skitrak-a4/deployment/local && $envs docker compose -f docker-compose.yml -f course-mock.yml -f resilience-tuning.yml $*"
}

die() { echo "error: $*" >&2; exit 1; }

mock_url()    { [ "$MOCK_KIND" = course ] && echo "${MOCK:-http://localhost:9001}" \
                                          || echo "${MOCK:-http://localhost:9000}"; }
mock_health() { [ "$MOCK_KIND" = course ] && echo "$(mock_url)/health" \
                                          || echo "$(mock_url)/metrics"; }

# --- our mock: pushed at runtime -------------------------------------------------------------
# the assignment's degraded settings, the same payloads concierge/scripts/degrade.py uses
profile_json() {
  case "$1" in
    healthy)   echo '{"tail_rate": 0.0, "rate_limit_rate": 0.0, "error_rate": 0.0}' ;;
    tail)      echo '{"tail_rate": 0.4, "tail_latency_ms": 15000, "rate_limit_rate": 0.0, "error_rate": 0.0}' ;;
    ratelimit) echo '{"rate_limit_rate": 0.3, "tail_rate": 0.0, "error_rate": 0.0}' ;;
    errors)    echo '{"error_rate": 0.3, "tail_rate": 0.0, "rate_limit_rate": 0.0}' ;;
    *) echo "unknown profile: $1" >&2; return 1 ;;
  esac
}

# --- the course's mock: environment, read once at startup -------------------------------------
# the same three profiles, in the env var names the course file (and the spec) use
profile_env() {
  case "$1" in
    healthy)   echo 'MOCK_LLM_TAIL_RATE=0.0 MOCK_LLM_RATE_LIMIT_RATE=0.0 MOCK_LLM_ERROR_RATE=0.0' ;;
    tail)      echo 'MOCK_LLM_TAIL_RATE=0.4 MOCK_LLM_TAIL_LATENCY_MS=15000 MOCK_LLM_RATE_LIMIT_RATE=0.0 MOCK_LLM_ERROR_RATE=0.0' ;;
    ratelimit) echo 'MOCK_LLM_RATE_LIMIT_RATE=0.3 MOCK_LLM_TAIL_RATE=0.0 MOCK_LLM_ERROR_RATE=0.0' ;;
    errors)    echo 'MOCK_LLM_ERROR_RATE=0.3 MOCK_LLM_TAIL_RATE=0.0 MOCK_LLM_RATE_LIMIT_RATE=0.0' ;;
    outage)    echo 'MOCK_LLM_TAIL_RATE=1.0 MOCK_LLM_TAIL_LATENCY_MS=15000 MOCK_LLM_RATE_LIMIT_RATE=0.0 MOCK_LLM_ERROR_RATE=0.0' ;;
    *) echo "unknown profile: $1" >&2; return 1 ;;
  esac
}

profile_description() {
  [ "$MOCK_KIND" = course ] && profile_env "$1" || profile_json "$1"
}

# which worker ports are actually answering right now
live_workers() {
  local p
  for p in $WORKER_PORTS; do
    if curl -fsS --max-time 2 "http://$WORKER_HOST:$p/metrics" >/dev/null 2>&1; then echo "$p"; fi
  done
}

# collect every live worker's /metrics into one JSON array
snapshot_workers() {
  local out="$1" p first=1
  echo -n '[' > "$out"
  for p in $(live_workers); do
    [ $first -eq 1 ] || echo -n ',' >> "$out"
    curl -fsS "http://$WORKER_HOST:$p/metrics" >> "$out"
    first=0
  done
  echo ']' >> "$out"
}

# the planner the API says it is running, from its own /concierge/metrics
reported_planner() {
  curl -fsS "$API/concierge/metrics" \
    | python3 -I -c 'import json,sys; print(json.load(sys.stdin).get("config",{}).get("planner","?"))'
}

preflight() {
  command -v jmeter  >/dev/null || die "jmeter is not on PATH (brew install jmeter)"
  command -v python3 >/dev/null || die "python3 is not on PATH"
  curl -fsS "$API/healthz" >/dev/null 2>&1 \
    || die "the concierge API is not answering at $API - start it with: cd deployment/local && docker compose up -d"
  curl -fsS "$(mock_health)" >/dev/null 2>&1 \
    || die "the $MOCK_KIND mock is not answering at $(mock_url)$([ "$MOCK_KIND" = course ] && echo "
  start it with: cd deployment/local && docker compose -f docker-compose.yml -f course-mock.yml up -d")"

  local workers; workers="$(live_workers | tr '\n' ' ')"
  [ -n "$workers" ] \
    || die "no concierge worker is answering on $WORKER_HOST:{$(echo "$WORKER_PORTS" | tr ' ' ',')}"

  # The course mock never returns a tool call, so a stack still running AGENT_PLANNER=llm would
  # call no tools and retrieve nothing - and would produce a complete-looking set of numbers from
  # a configuration nobody intended. Refuse rather than measure that.
  local planner; planner="$(reported_planner)"
  if [ "$MOCK_KIND" = course ] && [ "$planner" != "deterministic" ]; then
    die "the API reports AGENT_PLANNER=$planner, but a course-mock run needs 'deterministic'.
  The stack is probably still on the base compose file. Bring it up with:
    cd deployment/local && docker compose -f docker-compose.yml -f course-mock.yml up -d
  See tools/course-mock-llm/README.md for why."
  fi

  echo "mock $MOCK_KIND at $(mock_url) | api $API (planner $planner) | workers on $workers"
}

# put the mock into a profile, by whichever means that mock supports
apply_profile() {
  local profile="$1"
  if [ "$MOCK_KIND" = course ]; then
    # no runtime config: set the environment and recreate the container
    local env_pairs; env_pairs="$(profile_env "$profile")"
    echo "recreating course-mock-llm with: $env_pairs"
    # shellcheck disable=SC2086
    (export $env_pairs; compose up -d --force-recreate course-mock-llm >/dev/null)
    local waited=0
    until curl -fsS --max-time 2 "$(mock_health)" >/dev/null 2>&1; do
      sleep 1; waited=$((waited + 1))
      [ "$waited" -lt 30 ] || die "course-mock-llm did not come back within 30 s"
    done
    echo "course mock back after ${waited}s"
  else
    local cfg; cfg="$(profile_json "$profile")"
    curl -fsS -X POST "$(mock_url)/admin/config" -H 'Content-Type: application/json' -d "$cfg" >/dev/null
    echo "mock LLM set to: $cfg"
  fi
}

run_one() {
  local profile="$1"; shift
  local outdir="$1"; shift
  mkdir -p "$outdir"

  echo
  echo "=== $profile ($MOCK_KIND mock) ==============================="

  apply_profile "$profile"

  # let the queue drain and the breaker close before measuring, so the previous profile's
  # backlog is never charged to this one
  echo "settling for 20 s ..."
  sleep 20

  {
    echo "profile     $profile"
    echo "mock        $MOCK_KIND  $(mock_url)"
    echo "mockConfig  $(profile_description "$profile")"
    echo "planner     $(reported_planner)"
    echo "api         $API"
    echo "workers     $(live_workers | tr '\n' ' ')"
    echo "started     $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "jmeterArgs  $*"
    echo "commit      $(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo unknown)"
  } > "$outdir/settings.txt"

  curl -fsS "$API/concierge/metrics" > "$outdir/api-before.json"
  snapshot_workers "$outdir/workers-before.json"

  # queue_sampler.py arrives with the async branch; until that is merged this runs without it.
  # Backgrounded, a missing file would fail silently and leave no queue.csv at all, so say so.
  local sampler=""
  if [ -f "$SAMPLER" ]; then
    python3 "$SAMPLER" --url "$API" --out "$outdir/queue.csv" &
    sampler=$!
    trap 'kill '"$sampler"' 2>/dev/null || true' RETURN
  else
    echo "WARNING: $SAMPLER is missing, so no queue.csv and no queue-depth figure for this run."
    echo "         It comes with the async branch; merge that first if you need the figure."
  fi

  local host port
  host="$(echo "$API" | sed -E 's#https?://##; s#[:/].*##')"
  port="$(echo "$API" | sed -E 's#.*:([0-9]+).*#\1#')"
  jmeter -n -t "$HERE/concierge.jmx" \
    -Jhost="$host" -Jport="$port" \
    -l "$outdir/results.jtl" \
    -e -o "$outdir/html" \
    -j "$outdir/jmeter.log" \
    "$@"

  if [ -n "$sampler" ]; then
    kill "$sampler" 2>/dev/null || true
    wait "$sampler" 2>/dev/null || true
  fi

  curl -fsS "$API/concierge/metrics" > "$outdir/api-after.json"
  snapshot_workers "$outdir/workers-after.json"

  python3 -I - "$outdir" <<'PY'
import collections, csv, json, sys

out = sys.argv[1]
load = lambda n: json.load(open(f"{out}/{n}.json"))
api_b, api_a = load("api-before"), load("api-after")
wrk_b, wrk_a = load("workers-before"), load("workers-after")

def api_delta(name):
    return api_a["counters"].get(name, 0) - api_b["counters"].get(name, 0)

def worker_delta(name):
    """Summed across every worker. Workers are matched by id, so a worker that restarted
    mid-run (its counters back at zero) is counted from zero rather than going negative."""
    before = {w["worker"]: w["counters"].get(name, 0) for w in wrk_b}
    return sum(w["counters"].get(name, 0) - before.get(w["worker"], 0) for w in wrk_a)

def cost_delta():
    before = {w["worker"]: w["cost"]["totalUsd"] for w in wrk_b}
    return sum(w["cost"]["totalUsd"] - before.get(w["worker"], 0.0) for w in wrk_a)

rows = list(csv.DictReader(open(f"{out}/results.jtl")))
e2e = sorted(int(r["elapsed"]) for r in rows if r["label"] == "concierge end-to-end")
outcome = collections.Counter(r["responseCode"] for r in rows if r["label"] == "job outcome")

def pct(p):
    return e2e[min(len(e2e) - 1, int(len(e2e) * p / 100))] if e2e else 0

completed = worker_delta("jobs.completed")
cost = cost_delta()

print()
print(f"  transactions         {len(e2e)}")
print(f"  end-to-end  p50      {pct(50)} ms")
print(f"              p95      {pct(95)} ms")
print(f"              p99      {pct(99)} ms")
print(f"              max      {e2e[-1] if e2e else 0} ms")
print(f"  job outcomes         {dict(outcome)}")
print()
print(f"  submitted (api)      {api_delta('jobs.submitted')}")
print(f"  shed at admission    {api_delta('jobs.shedAtAdmission')}")
print(f"  rejected queue full  {api_delta('jobs.rejectedQueueFull')}")
print(f"  served from cache    {api_delta('jobs.servedFromCache')}")
print()
print(f"  completed (workers)  {completed}")
print(f"  degraded answers     {worker_delta('jobs.degraded')}")
print(f"  failed / gave up     {worker_delta('jobs.failed')} / {worker_delta('jobs.gaveUp')}")
print(f"  model skipped stale  {worker_delta('jobs.staleSkippedModel')}")
print(f"  breaker now          " + ", ".join(
    f"{w['worker']}:{w['breakers']['llm']['state']}" for w in wrk_a))
print(f"  token cost           ${cost:.4f}"
      + (f"  (${cost / completed * 1000:.2f} per 1K answers)" if completed else ""))
PY
}

main() {
  while [ $# -gt 0 ]; do
    case "$1" in
      --mock) MOCK_KIND="${2:-}"; shift 2
              [ "$MOCK_KIND" = ours ] || [ "$MOCK_KIND" = course ] \
                || die "--mock takes 'ours' or 'course'" ;;
      -*|"")  break ;;
      *)      break ;;
    esac
  done

  local profile="${1:-}"
  [ -n "$profile" ] \
    || die "usage: $0 [--mock ours|course] <healthy|tail|ratelimit|errors|all> [-Jname=value ...]"
  shift

  preflight

  local stamp; stamp="$(date +%Y%m%d-%H%M%S)"
  local base="$REPO/load-tests/runs/concierge-$MOCK_KIND-$stamp"

  if [ "$profile" = "all" ]; then
    local p
    for p in healthy tail ratelimit; do
      run_one "$p" "$base/$p" "$@"
    done
  else
    run_one "$profile" "$base/$profile" "$@"
  fi

  # leave the mock healthy, so the next person's manual poking behaves
  apply_profile healthy >/dev/null 2>&1 || true

  echo
  echo "results in $base"
}

main "$@"
