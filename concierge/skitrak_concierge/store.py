"""The job store: Postgres, in the same database the rest of SkiTrak uses.

Why a table and not an in-process dictionary. The concierge runs as more than one API instance
behind the same load balancer as the ingest servers, and more than one worker. The instance that
accepts POST /concierge/ask is almost never the one that later serves
GET /concierge/jobs/{id}, and is never the worker that ran the job. A dictionary would mean sticky
sessions, a job handle that only resolves on one host, and a result that vanishes when a worker is
restarted. A row costs one insert and one update per job - next to a multi-second model call, it
does not register.

Why Postgres rather than something new: the fleet has nine instances and no spare, and the database
is already there with capacity to spare at this volume (assignment 3 measured the write path at
200K swipes/s against the same host). Redis would be a cleaner cache but a tenth component.
"""

import json
import uuid
from typing import Any, Dict, Optional, Tuple

from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from . import config

_pool: Optional[AsyncConnectionPool] = None


async def open_pool() -> AsyncConnectionPool:
    global _pool
    if _pool is None:
        _pool = AsyncConnectionPool(
            config.dsn(),
            min_size=config.DB_POOL_MIN,
            max_size=config.DB_POOL_MAX,
            kwargs={"row_factory": dict_row},
            open=False,
            # the pool is the concierge's bulkhead on the database, the same way Hikari is the
            # servers': a slow database can hold at most DB_POOL_MAX of our tasks, and the rest
            # fail fast rather than queueing behind it
            timeout=2.0,
            check=AsyncConnectionPool.check_connection,
        )
        await _pool.open(wait=True, timeout=10)
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def create_job(request: Dict[str, Any], idempotency_key: Optional[str]) -> Tuple[str, bool]:
    """Insert a queued job, or return the existing one for this idempotency key.

    Returns (job id, created). `created` is False when the key had already been used, and the
    caller then returns the original handle without publishing to the queue - so a client that
    retries a submission gets one agent run and one model bill, not two.
    """
    job_id = str(uuid.uuid4())
    pool = await open_pool()
    async with pool.connection() as connection:
        if idempotency_key:
            async with connection.cursor() as cursor:
                await cursor.execute(
                    """INSERT INTO concierge_jobs
                         (job_id, idempotency_key, agent, skier_id, resort_id, day_id, question, request, status)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'queued')
                       ON CONFLICT (idempotency_key) DO NOTHING
                       RETURNING job_id""",
                    (job_id, idempotency_key, request["agent"], request["skierID"], request.get("resortID"),
                     request.get("dayID"), request["question"], json.dumps(request)),
                )
                row = await cursor.fetchone()
                if row:
                    return str(row["job_id"]), True
                # the key was used before. If that job FAILED (for example the broker was down and
                # the client got a 503), the client is retrying, so give the key a second chance:
                # reset the same row to 'queued' and let the caller publish again.
                # "AND status = 'failed'" makes this safe when two retries arrive at once: only one
                # UPDATE can match, the other one sees 'queued' and is treated as a duplicate.
                await cursor.execute(
                    """UPDATE concierge_jobs
                          SET status = 'queued', attempts = 0, answer = NULL, degraded = false,
                              degraded_reason = NULL, result = NULL, worker = NULL,
                              submitted_at = now(), started_at = NULL, finished_at = NULL
                        WHERE idempotency_key = %s AND status = 'failed'
                    RETURNING job_id""",
                    (idempotency_key,),
                )
                reused = await cursor.fetchone()
                if reused:
                    return str(reused["job_id"]), True
                await cursor.execute(
                    "SELECT job_id FROM concierge_jobs WHERE idempotency_key = %s", (idempotency_key,))
                existing = await cursor.fetchone()
                return str(existing["job_id"]), False
        await connection.execute(
            """INSERT INTO concierge_jobs
                 (job_id, agent, skier_id, resort_id, day_id, question, request, status)
               VALUES (%s, %s, %s, %s, %s, %s, %s, 'queued')""",
            (job_id, request["agent"], request["skierID"], request.get("resortID"),
             request.get("dayID"), request["question"], json.dumps(request)),
        )
    return job_id, True


async def mark_running(job_id: str, worker: str) -> None:
    pool = await open_pool()
    async with pool.connection() as connection:
        await connection.execute(
            """UPDATE concierge_jobs
                  SET status = 'running', started_at = now(), worker = %s, attempts = attempts + 1
                WHERE job_id = %s""",
            (worker, job_id),
        )


async def complete_job(job_id: str, answer: str, degraded: bool, degraded_reason: Optional[str],
                       result: Dict[str, Any]) -> None:
    pool = await open_pool()
    async with pool.connection() as connection:
        await connection.execute(
            """UPDATE concierge_jobs
                  SET status = 'done', answer = %s, degraded = %s, degraded_reason = %s,
                      result = %s, finished_at = now()
                WHERE job_id = %s""",
            (answer, degraded, degraded_reason, json.dumps(result), job_id),
        )


async def fail_job(job_id: str, error: str) -> None:
    pool = await open_pool()
    async with pool.connection() as connection:
        await connection.execute(
            """UPDATE concierge_jobs
                  SET status = 'failed', degraded = true, degraded_reason = %s, finished_at = now()
                WHERE job_id = %s""",
            (error[:500], job_id),
        )


async def get_job(job_id: str) -> Optional[Dict[str, Any]]:
    pool = await open_pool()
    async with pool.connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """SELECT job_id, agent, skier_id, resort_id, day_id, question, request, status, answer,
                          degraded, degraded_reason, result, attempts, worker,
                          submitted_at, started_at, finished_at,
                          extract(epoch FROM coalesce(finished_at, now()) - submitted_at) * 1000 AS elapsed_ms
                     FROM concierge_jobs WHERE job_id = %s""",
                (job_id,),
            )
            return await cursor.fetchone()


async def job_counts() -> Dict[str, Any]:
    """Queued and running counts, and the age of the oldest queued job.

    The queue depth the report graphs comes from RabbitMQ itself (that is the real queue); this is
    the same thing seen from the other end, and it is what catches a job that was taken off the
    queue and then stranded by a worker that died.
    """
    pool = await open_pool()
    async with pool.connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """SELECT status, count(*) AS n,
                          coalesce(max(extract(epoch FROM now() - submitted_at)), 0) AS oldest_s
                     FROM concierge_jobs GROUP BY status""")
            rows = await cursor.fetchall()
    out: Dict[str, Any] = {"queued": 0, "running": 0, "done": 0, "failed": 0, "oldestQueuedS": 0.0}
    for row in rows:
        out[row["status"]] = row["n"]
        if row["status"] == "queued":
            out["oldestQueuedS"] = round(float(row["oldest_s"]), 1)
    return out


async def oldest_queued_age_ms() -> float:
    """How long the oldest still-queued job has been waiting, in milliseconds.

    This is the admission signal. It is a direct measurement of the thing we care about - how long
    a new arrival would have to wait - rather than an estimate from worker count times job
    duration, so it stays correct when workers are added or removed and when the model slows down.

    One index scan: concierge_jobs_status is (status, submitted_at), so this is a lookup of the
    first row of one index range, not a count of the queue.
    """
    pool = await open_pool()
    async with pool.connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """SELECT extract(epoch FROM now() - submitted_at) * 1000 AS age
                     FROM concierge_jobs WHERE status = 'queued'
                    ORDER BY submitted_at LIMIT 1""")
            row = await cursor.fetchone()
            return float(row["age"]) if row else 0.0

async def sweep_jobs(running_timeout_s: int, orphan_queued_s: int, queue_is_empty: bool,
                     retention_hours: int) -> Dict[str, int]:
    """Clean up rows the normal flow can leave behind (problems 2 and 10). Every worker runs it
    every 30 s; running it from several workers at once is safe, because each statement only
    changes rows that still match its condition.

      stuck running  a worker took the job, then hung or died, and nobody has touched it for
                     running_timeout_s -> failed, so the skier gets an answer and can retry with
                     the same Idempotency-Key (create_job reuses failed rows). A redelivered job
                     calls mark_running, which moves started_at, so a job really being worked on
                     is never swept.
      orphan queued  'queued' with no message behind it (the publish failed and the row could
                     not even be marked failed). Only swept when RabbitMQ reports no messages
                     WAITING in the queue. That count leaves out messages a worker is holding
                     (prefetched, or waiting out the retry backoff), so a row can be swept while
                     its message still exists. That is harmless: when the worker gets to the job
                     it is not 'done', so it still runs and saves 'done'. One orphan row made
                     admission control refuse every request in test 6.
      old rows       finished jobs older than retention_hours are deleted, 1000 at a time, so the
                     table - and job_counts, which reads all of it every second - stays small.
    """
    out = {"stuckRunning": 0, "orphanQueued": 0, "deleted": 0}
    pool = await open_pool()
    async with pool.connection() as connection:
        cursor = await connection.execute(
            """UPDATE concierge_jobs
                  SET status = 'failed', degraded = true, finished_at = now(),
                      degraded_reason = 'worker stopped responding (sweeper)'
                WHERE status = 'running'
                  AND started_at < now() - make_interval(secs => %s)""",
            (running_timeout_s,),
        )
        out["stuckRunning"] = cursor.rowcount
        if queue_is_empty:
            cursor = await connection.execute(
                """UPDATE concierge_jobs
                      SET status = 'failed', degraded = true, finished_at = now(),
                          degraded_reason = 'never reached the queue (sweeper)'
                    WHERE status = 'queued'
                      AND submitted_at < now() - make_interval(secs => %s)""",
                (orphan_queued_s,),
            )
            out["orphanQueued"] = cursor.rowcount
        if retention_hours > 0:
            cursor = await connection.execute(
                """DELETE FROM concierge_jobs WHERE job_id IN (
                       SELECT job_id FROM concierge_jobs
                        WHERE status IN ('done', 'failed')
                          AND finished_at < now() - make_interval(hours => %s)
                        LIMIT 1000)""",
                (retention_hours,),
            )
            out["deleted"] = cursor.rowcount
    return out

async def save_recap(skier_id: int, day_id: int, resort_id: int, recap: str, runs: Optional[int],
                     vertical: Optional[int], degraded: bool, job_id: Optional[str]) -> str:
    """Write the recap. Returns 'inserted', 'refreshed' or 'unchanged'.

    Two different things want to happen on the same key, and a plain ON CONFLICT DO NOTHING only
    served the first:

      redelivery    RabbitMQ redelivers a message when a worker dies without acking, so the
                    *expected* behaviour of a crash is that the recap job runs a second time. It
                    must not produce a second, differently-worded recap for the same day.
      a longer day  a recap is a summary of a day that may not be over. The old write froze it at
                    whatever the day looked like when it was first asked: a recap generated at noon
                    still said "26 runs" after the skier took another thirty.

    The conflict clause tells them apart by the evidence rather than by a flag the caller passes:
    an update happens only when this run saw strictly more runs than the stored copy. A redelivery
    re-reads the same day and so compares equal and writes nothing, while a genuinely later run
    refreshes. `xmax = 0` is how Postgres distinguishes a fresh insert from an update in RETURNING.
    """
    pool = await open_pool()
    async with pool.connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """INSERT INTO concierge_recaps
                     (skier_id, day_id, resort_id, recap, runs, vertical, degraded, job_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                   ON CONFLICT (skier_id, day_id, resort_id) DO UPDATE
                     SET recap = EXCLUDED.recap, runs = EXCLUDED.runs,
                         vertical = EXCLUDED.vertical, degraded = EXCLUDED.degraded,
                         job_id = EXCLUDED.job_id, created_at = now()
                     WHERE EXCLUDED.runs IS NOT NULL
                       AND concierge_recaps.runs IS NOT NULL
                       AND EXCLUDED.runs > concierge_recaps.runs
                   RETURNING (xmax = 0) AS inserted""",
                (skier_id, day_id, resort_id, recap, runs, vertical, degraded, job_id),
            )
            row = await cursor.fetchone()
            if row is None:
                return "unchanged"
            return "inserted" if row["inserted"] else "refreshed"


async def get_recap(skier_id: int, day_id: int, resort_id: int) -> Optional[Dict[str, Any]]:
    pool = await open_pool()
    async with pool.connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """SELECT skier_id, day_id, resort_id, recap, runs, vertical, degraded, created_at
                     FROM concierge_recaps WHERE skier_id = %s AND day_id = %s AND resort_id = %s""",
                (skier_id, day_id, resort_id),
            )
            return await cursor.fetchone()


async def publish_breaker_open(name: str, open_ms: int, worker: str) -> None:
    """Record that this process opened a breaker, so its peers can adopt it.

    Written only on a transition, which is rare: a breaker opens at most once per BREAKER_OPEN_MS
    window per dependency. Nothing reads this to decide an individual call - the hot path stays in
    local memory - so this table is never on the latency path.
    """
    pool = await open_pool()
    async with pool.connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """INSERT INTO concierge_breaker_state (name, opened_at, open_ms, opened_by)
                   VALUES (%s, now(), %s, %s)
                   ON CONFLICT (name) DO UPDATE
                     SET opened_at = now(), open_ms = EXCLUDED.open_ms, opened_by = EXCLUDED.opened_by""",
                (name, open_ms, worker),
            )


async def open_breakers() -> Dict[str, int]:
    """Breakers some process has opened and whose window has not expired: name -> remaining ms.

    The window is computed in the database so that worker clocks do not have to agree with each
    other - only with Postgres, which they already must for every timestamp in the schema.
    """
    pool = await open_pool()
    async with pool.connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """SELECT name,
                          open_ms - EXTRACT(EPOCH FROM (now() - opened_at)) * 1000 AS remaining
                     FROM concierge_breaker_state
                    WHERE opened_at + (open_ms * interval '1 millisecond') > now()""")
            return {row["name"]: int(row["remaining"]) for row in await cursor.fetchall()
                    if row["remaining"] and row["remaining"] > 0}


async def arrival_and_service_rates(window_s: int) -> Dict[str, float]:
    """Jobs per second arriving, and jobs per second being finished, over a sliding window.

    Queue depth is a lagging indicator - it only reads high once people are already waiting.
    Comparing these two rates says a backlog is forming while it is still small, which is what
    lets the overload control engage before the latency it is meant to prevent has happened.

    One indexed scan over a short window, sampled on a timer rather than per job.
    """
    pool = await open_pool()
    async with pool.connection() as connection:
        async with connection.cursor() as cursor:
            await cursor.execute(
                """SELECT count(*) FILTER (WHERE submitted_at > now() - %(w)s * interval '1 second')
                            AS arrived,
                          count(*) FILTER (WHERE finished_at  > now() - %(w)s * interval '1 second')
                            AS finished
                     FROM concierge_jobs
                    WHERE submitted_at > now() - %(w)s * interval '1 second'
                       OR finished_at  > now() - %(w)s * interval '1 second'""",
                {"w": window_s},
            )
            row = await cursor.fetchone() or {}
            arrived, finished = int(row.get("arrived") or 0), int(row.get("finished") or 0)
            return {"arrivalPerSecond": arrived / window_s, "servicePerSecond": finished / window_s,
                    "arrived": arrived, "finished": finished}
