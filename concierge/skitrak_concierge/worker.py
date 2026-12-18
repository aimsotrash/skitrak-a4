"""The agent worker: takes jobs off RabbitMQ, runs the agent, writes the answer back.

    python3 -m skitrak_concierge.worker

One process runs WORKER_PREFETCH jobs concurrently as asyncio tasks. They are concurrent rather
than parallel on purpose - almost all of a job's wall time is spent waiting on the model and on the
tool calls, so a single event loop keeps several jobs in flight at a few percent of a core, and
scaling out means more worker processes rather than threads.

The breakers are module-level, shared by every job this process runs. That is the point of them:
the fifth consecutive failure against a sick model should stop the sixth job paying its own timeout
to find out the same thing. Per-job breakers would be no breaker at all.

They are also shared *between* processes, through concierge_breaker_state. Module-level breakers
alone are per-process, so a fleet of N workers pays N x BREAKER_FAILURES full timeouts to learn one
fact - fine at one worker, wrong at twenty. Here the first process to open a breaker publishes that,
and the others adopt it on their next sync without paying their own failures. Only transitions are
written and the sync is on a timer, so an individual call still consults local memory: this makes
the fleet learn faster, it does not put the database on the latency path.

The worker also samples the queue depth once a second and serves its own /metrics, the same way the
assignment-3 consumer prints a status line and exposes HEALTH_PORT. Latency histograms are
per-process, so the report reads them from the worker (which is where the work happens) and the
queue numbers from either.
"""

import asyncio
import contextlib
import os
import signal
import socket
import time
from datetime import datetime, timezone
from typing import Any, Dict, Tuple

import uvicorn
from fastapi import FastAPI, Response

from . import cache, config, jobqueue, llm, metrics, store
from .agent import recap as recap_agent
from .agent.loop import AgentRequest, run as run_agent
from .resilience import CircuitBreaker
from .retrieval.corpus import index
from .tools import skitrak as tools

WORKER_ID = os.getenv("WORKER_ID") or f"{socket.gethostname()}-{os.getpid()}"

# one set of breakers for the process, not one per job
BREAKERS: Dict[str, CircuitBreaker] = {}

# the most recent arrival/service rates, sampled alongside queue depth. Queue depth is a lagging
# signal - it only reads high once skiers are already waiting - so this is what lets the overload
# control engage while the backlog is still small
RATES: Dict[str, float] = {"arrivalPerSecond": 0.0, "servicePerSecond": 0.0, "arrived": 0}


def _publish_open(name: str, open_ms: int) -> None:
    """A breaker opened here: tell the other workers. Best-effort and off the caller's path."""
    async def _write() -> None:
        try:
            await store.publish_breaker_open(name, open_ms, WORKER_ID)
            metrics.counters.add("breaker.published")
        except Exception:
            metrics.counters.add("breaker.publishFailed")
    try:
        asyncio.get_running_loop().create_task(_write())
    except RuntimeError:
        pass


def _wire(breaker: CircuitBreaker) -> CircuitBreaker:
    if breaker.on_open is None:
        breaker.on_open = _publish_open
    return breaker


async def sync_breakers() -> None:
    """Adopt breakers another worker has already opened.

    Fails open in the strictest sense: any error here leaves every local breaker exactly as it was,
    so the worst case is the per-process behaviour we had before, never a breaker that is open
    because the sync itself broke.
    """
    while True:
        try:
            _wire(llm.breaker)
            for breaker in BREAKERS.values():
                _wire(breaker)
            remote = await store.open_breakers()
            for name, remaining_ms in remote.items():
                local = llm.breaker if name == "llm" else BREAKERS.get(name)
                if local is not None and local.state != "open":
                    await local.adopt_open(remaining_ms)
                    metrics.counters.add("breaker.adopted")
        except Exception:
            metrics.counters.add("breaker.syncFailed")
        await asyncio.sleep(config.BREAKER_SYNC_MS / 1000.0)


def pressure(depth: int, rates: Dict[str, float]) -> Tuple[bool, bool]:
    """Is the system in trouble? Returns (already deep, heading there).

    Two signals, because one of them is always late. Queue depth is a *lagging* indicator: it only
    reads 20 once twenty skiers are already waiting, so a control loop driven by depth alone cannot
    help the jobs that built the backlog - which is exactly why p50 at 4 jobs/s measured worse than
    at 6, where the threshold was crossed sooner.

    Comparing arrivals with completions over a sliding window is the *leading* one: when more jobs
    are arriving than finishing, the queue is going to be deep, and that is knowable while it is
    still short. Acting on it moves the response from "after twenty people waited" to "before".

    The rate is ignored until the window holds RATE_MIN_SAMPLES arrivals, because two arrivals and
    one completion is a ratio of 2.0 and means nothing at all.
    """
    deep = 0 < config.ADAPTIVE_PLANNER_DEPTH <= depth
    if not config.PREDICTIVE_ADMISSION or rates.get("arrived", 0) < config.RATE_MIN_SAMPLES:
        return deep, False
    arriving = rates.get("arrivalPerSecond", 0.0)
    serving = max(rates.get("servicePerSecond", 0.0), 0.0)
    return deep, arriving > serving * config.PREDICTIVE_MARGIN


async def handle(payload: Dict[str, Any], redelivered: int) -> bool:
    """Run one job. Returns True when the message should be acked.

    Almost everything is acked, including jobs that fell back to a model-free answer: a degraded
    answer is a finished job, not a failed one, and requeueing it would send the same job back at a
    model that is already struggling. The only messages that are not acked are ones whose job row
    could not be read or written, which is an infrastructure problem the caller (consume) requeues.
    """
    job_id = payload["jobId"]
    job = await store.get_job(job_id)
    if job is None:
        # the row is gone - nothing to write an answer into. ack it rather than cycling it forever
        metrics.counters.add("jobs.orphaned")
        return True
    if job["status"] == "done":
        # a redelivery of a job that already finished: the agent is not run again
        metrics.counters.add("jobs.redeliveredAfterDone")
        return True
    if job["attempts"] >= config.JOB_MAX_ATTEMPTS:
        await store.fail_job(job_id, f"gave up after {job['attempts']} attempts")
        metrics.counters.add("jobs.gaveUp")
        return False

    submitted_at = job["submitted_at"]
    now = datetime.now(timezone.utc)
    metrics.queue_wait.record((now - submitted_at).total_seconds() * 1000)
    await store.mark_running(job_id, WORKER_ID)
    metrics.counters.add("jobs.started")
    if redelivered:
        metrics.counters.add("jobs.redelivered")

    # How much is this job still worth? Two signals, both read before any work starts.
    #
    # A job that has already waited JOB_STALE_S is answered from its tool results with no model
    # call at all: the skier has been waiting long enough that a plainer answer now beats a
    # better one in another four seconds, and it costs ~25 ms instead of ~4 s, which is what lets
    # the backlog behind it drain. A job that arrives while the queue is deep gets the
    # deterministic planner instead of the model picking tools - one model call instead of five.
    waited_s = (now - submitted_at).total_seconds()
    stale = 0 < config.JOB_STALE_S <= waited_s
    latest = metrics.queue_depth.latest()
    depth = (latest or {}).get("depth", 0)
    deep, predicted = pressure(depth, RATES)
    under_pressure = deep or predicted
    planner = "deterministic" if (stale or under_pressure) else None
    if stale:
        metrics.counters.add("jobs.staleSkippedModel")
    if under_pressure:
        metrics.counters.add("jobs.adaptivePlanner")
    if predicted and not deep:
        # the case the old depth-only trigger missed entirely: still shallow, already losing
        metrics.counters.add("jobs.predictedPressure")

    started = time.monotonic()
    try:
        if payload.get("agent") == "recap":
            result = await recap_agent.run(
                skier_id=payload["skierID"], day_id=payload.get("dayID"),
                resort_id=payload.get("resortID"), job_id=job_id, breakers=BREAKERS,
                planner=planner, skip_compose=stale)
        else:
            result = await run_agent(
                AgentRequest(
                    skier_id=payload["skierID"],
                    question=payload["question"],
                    resort_id=payload.get("resortID"),
                    day_id=payload.get("dayID"),
                    friend=payload.get("friend"),
                    agent=payload.get("agent") or "concierge",
                ),
                run_id=job_id,
                breakers=BREAKERS,
                planner=planner,
                skip_compose=stale,
            )
    except Exception as e:                       # the agent itself falls back rather than raising,
        # so reaching here means something structural went wrong. record it on the job and ack:
        # a retry would hit the same thing
        await store.fail_job(job_id, f"{type(e).__name__}: {e}")
        metrics.counters.add("jobs.failed")
        return True

    await store.complete_job(job_id, result.answer, result.degraded, result.degraded_reason,
                             result.as_dict())
    if not result.degraded:
        # only a real answer is cached. caching a fallback would make one bad minute echo for the
        # whole TTL, and the fallback is cheap to regenerate anyway
        cache.answers.put(
            AgentRequest(
                skier_id=payload["skierID"], question=payload["question"],
                resort_id=payload.get("resortID"), day_id=payload.get("dayID"),
                friend=payload.get("friend"), agent=payload.get("agent") or "concierge",
            ).cache_key(),
            {"answer": result.answer, "degraded": False},
        )
    metrics.counters.add("jobs.completed")
    if result.degraded:
        metrics.counters.add("jobs.degraded")
    metrics.end_to_end.record((datetime.now(timezone.utc) - submitted_at).total_seconds() * 1000)
    metrics.counters.add("jobs.workMs", int((time.monotonic() - started) * 1000))
    return True


async def sample_queue_depth() -> None:
    while True:
        try:
            depth = await jobqueue.depth()
            if depth is not None:
                counts = await store.job_counts()
                metrics.queue_depth.record(depth, counts.get("running", 0))
            if config.PREDICTIVE_ADMISSION:
                RATES.update(await store.arrival_and_service_rates(config.RATE_WINDOW_S))
        except Exception:
            # sampling is advisory; a failed sample must not stop the worker consuming
            metrics.counters.add("sampler.failed")
        await asyncio.sleep(config.QUEUE_SAMPLE_MS / 1000.0)

# the sweeper (problems 2 and 10). Values can be changed with environment variables
SWEEP_EVERY_S = int(os.getenv("SWEEP_EVERY_S", "30"))
# well above the worst-case job (~80 s: 5 model calls x 6 s timeout x 2 tries, plus tool retries),
# so the sweeper never fails a job that is still running - which a client retry with the same
# Idempotency-Key would otherwise turn into a second run and a second model bill
RUNNING_TIMEOUT_S = int(os.getenv("RUNNING_TIMEOUT_S", "300"))
ORPHAN_QUEUED_S = int(os.getenv("ORPHAN_QUEUED_S", "60"))
JOB_RETENTION_HOURS = int(os.getenv("JOB_RETENTION_HOURS", "24"))


async def sweeper() -> None:
    """Every SWEEP_EVERY_S: fail stuck 'running' rows, fail orphan 'queued' rows (only when no
    message is waiting in the queue), and delete finished jobs older than the retention. See
    store.sweep_jobs."""
    while True:
        await asyncio.sleep(SWEEP_EVERY_S)
        try:
            depth = await jobqueue.depth()
            swept = await store.sweep_jobs(RUNNING_TIMEOUT_S, ORPHAN_QUEUED_S,
                                           queue_is_empty=(depth == 0),
                                           retention_hours=JOB_RETENTION_HOURS)
            for name, n in swept.items():
                if n:
                    metrics.counters.add(f"sweeper.{name}", n)
            if any(swept.values()):
                print(f"[worker {WORKER_ID}] sweeper: {swept}", flush=True)
        except Exception:
            # like the sampler: a failed sweep must never stop the worker; it tries again next time
            metrics.counters.add("sweeper.failed")


# background tasks are kept here. asyncio holds only a WEAK reference to a task, and Python's docs
# warn that a task nobody references can be deleted while it runs - the same mistake as problem 4
_background_tasks: set = set()


def _start_background(coro) -> None:
    task = asyncio.create_task(coro)
    _background_tasks.add(task)

metrics_app = FastAPI(title="SkiTrak concierge worker")


@metrics_app.get("/metrics")
async def worker_metrics():
    depth = await jobqueue.depth()
    counts = await store.job_counts()
    return metrics.snapshot(
        breakers={"llm": llm.breaker.snapshot(),
                  **{name: breaker.snapshot() for name, breaker in BREAKERS.items()}},
        extra={"process": "worker", "worker": WORKER_ID,
               "queueNow": {"brokerDepth": depth, **counts},
               "rates": dict(RATES),
               "cache": cache.answers.stats()},
    )


@metrics_app.get("/healthz")
async def worker_health(response: Response):
    # healthy means "taking jobs", not just "process is alive": in test 7 the container said Up
    # while it had silently stopped consuming. 503 here lets a health check (or a person) see it
    consuming = jobqueue.is_consuming()
    response.status_code = 200 if consuming else 503
    return {"ok": consuming, "consuming": consuming, "worker": WORKER_ID,
            "llmBreaker": llm.breaker.state}

# how long a stopping worker waits for its jobs to finish (problem 8). The deployment must give it
# at least this long before force-killing: docker compose stop -t 40, or systemd's TimeoutStopSec
DRAIN_TIMEOUT_S = int(os.getenv("DRAIN_TIMEOUT_S", "25"))


async def main() -> None:
    index()                       # build the BM25 index before taking any work
    await store.open_pool()
    await jobqueue.connect()
    await jobqueue.consume(handle, prefetch=config.WORKER_PREFETCH)
    _start_background(sample_queue_depth())
    _start_background(sweeper())
    if config.BREAKER_SHARED:
        _start_background(sync_breakers())

    # graceful shutdown (problem 8). WE handle SIGTERM (docker stop, a deploy, systemd) and SIGINT
    # (Ctrl+C): they only set this event, and the shutdown below runs in order
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)

    server = uvicorn.Server(uvicorn.Config(metrics_app, host="0.0.0.0",
                                           port=config.WORKER_HTTP_PORT, log_level="warning"))
    # uvicorn would otherwise take these signals over, and after stopping it re-sends SIGTERM to the
    # process, which kills it before its jobs can finish. So uvicorn is told not to touch signals.
    # NOTE: capture_signals is an internal of uvicorn 0.34.0 (pinned in requirements.txt), not a
    # documented option; re-check this line, and the graceful-shutdown test, on any uvicorn upgrade
    server.capture_signals = contextlib.nullcontext
    server_task = asyncio.create_task(server.serve())
    print(f"[worker {WORKER_ID}] consuming {config.CONCIERGE_QUEUE}, prefetch {config.WORKER_PREFETCH}, "
          f"metrics on :{config.WORKER_HTTP_PORT}", flush=True)

    await stop.wait()             # ... runs until a stop signal arrives

    print(f"[worker {WORKER_ID}] stopping: no new jobs, finishing {jobqueue.in_flight()} in progress",
          flush=True)
    await jobqueue.stop_consuming()                      # 1. no new jobs
    finished = await jobqueue.drain(DRAIN_TIMEOUT_S)     # 2. finish the ones we hold
    if finished:
        print(f"[worker {WORKER_ID}] all jobs finished, exiting", flush=True)
    else:
        print(f"[worker {WORKER_ID}] gave up after {DRAIN_TIMEOUT_S}s; {jobqueue.in_flight()} job(s) "
              f"go back to the queue for another worker", flush=True)
    server.should_exit = True                            # 3. stop the metrics server
    await server_task
    await jobqueue.close()                               # 4. close connections
    await store.close_pool()
    await tools.close_http_client()
    await llm.close()


if __name__ == "__main__":
    asyncio.run(main())
