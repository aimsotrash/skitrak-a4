# Part B: The Async Pipeline (P3a)

## 1. Sync vs. async: why the concierge runs as a background job

**Why async.** A concierge answer takes about 5 s (up to 15 s with the degraded mock), and about 99%
of that is waiting for the AI model. If the API answered synchronously, every waiting request would
hold a server thread for that long, and a slow model would slow down all of SkiTrak. So the agent
runs as a background job: a slow model only makes the queue longer, and the rest of the system stays
fast.

**What part is synchronous (the client waits, about 50 ms):** `POST /concierge/ask` checks the input,
checks admission control and the answer cache, saves a job row in Postgres, publishes the job to
RabbitMQ, and returns **202 with a job ID**. Cheap answers are also returned right away: bad input
(422), a cached answer (200), a repeated `Idempotency-Key` (200 with the original job), and a full
or unavailable queue (503 + `Retry-After`).

**What part is asynchronous (in the background, 5–15 s):** a worker takes the job from RabbitMQ, runs the
agent (SkiTrak tools, BM25 search, the AI model), saves the answer in Postgres, and only then acks
the message. The client gets the answer by polling `GET /concierge/jobs/{id}` or through an SSE
stream.

**The cost.** The client must poll or stream instead of getting one reply, and we need a job table
and idempotency because delivery is at least once.

---

## 2. How the pipeline works

![The flow of one question, numbered 1 to 9](images/p3a-async/p3a_flow_numbered.png)
_Figure: the flow of one question. Left of the red line the client is waiting; right of it the work runs in the background._

1. The client sends `POST /concierge/ask` to the API.
2. The API checks the request (validation, admission control, cache, idempotency key) and saves a job row with status `queued` in Postgres.
3. The API publishes the job to the RabbitMQ queue and waits for the broker's confirm.
4. The API answers **202 with the job ID**. The client's wait ends here.
5. RabbitMQ delivers the job to a worker (each worker holds at most 8 at once).
6. The worker marks the job `running` and runs the agent: SkiTrak tools, BM25 search and the slow AI model.
7. The worker saves the answer in Postgres with status `done`.
8. Only then does the worker ack the job to RabbitMQ; if it crashed before this, RabbitMQ gives the job to another worker.
9. The client polls `GET /concierge/jobs/{id}` or keeps an SSE stream open, and gets the answer from the API, which reads the job row.

---

## 3. Problems found and how I fixed them

I tested the pipeline by breaking it on purpose (stopping RabbitMQ, stopping Postgres, killing a
worker, sending a bad message) and fixed every problem I found. Each fix was checked by running the
same test again.

| #   | Problem                                                                                                           | My fix                                                                                         | Result                                             |
| --- | ----------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------- | -------------------------------------------------- |
| 1   | **RabbitMQ down:** the API crashed with a 500 and left a stuck `queued` job, so it then refused **every** request | catch every publish error, mark the job `failed`, return 503 + Retry-After                     | clean 503, and the API keeps working               |
| 2   | **RabbitMQ restarted:** the worker looked fine but had **stopped taking jobs**                                    | keep a reference to the queue so the consumer is restored; `/healthz` shows if it is consuming | the worker picks up jobs again by itself           |
| 3   | **A bad message:** one unreadable message looped **3,915 times a second**                                         | drop messages that cannot be read                                                              | dropped once                                       |
| 4   | **Postgres down:** failed jobs were retried instantly, **402 times in 2 minutes**                                 | wait before retrying: 0.5 s, doubling up to 10 s                                               | about 50 retries a minute; all jobs finished later |
| 5   | **The cache was never used**, so repeated questions ran the AI again                                              | the API saves the answer when it hands it to the client                                        | same question again: 200 in 13 ms, no AI call      |
| 6   | **Stuck jobs** stayed `running` or `queued` forever                                                               | a sweeper every 30 s marks them `failed`                                                       | cleaned up within 30 s                             |

Six smaller fixes: a retry with the same Idempotency-Key gets a fresh try after a 503; dead database
connections are replaced after a Postgres restart; old jobs are deleted after 24 h; background loops
cannot be lost; the worker finishes its jobs before stopping (graceful shutdown); and the SSE stream
reads the database less often. Before/after screenshots for all of them are in `images/p3a-async/`.

---

## 4. Queue depth under load

**What it shows.** Queue depth is the number of jobs waiting in RabbitMQ for a worker. A worker
runs at most 8 jobs at once (prefetch 8); anything more waits in the queue.

**How it was measured.** During each load test, a small script (`concierge/scripts/queue_sampler.py`)
read `GET /concierge/metrics` once a second and saved three numbers to a CSV: jobs waiting in
RabbitMQ, jobs running, and how long the oldest waiting job had waited. `report/plot_queue_depth.py`
draws the graph from the CSVs.

**Setup.** The stack ran on EC2 (m5.large) with the **course mock LLM** (`mock_llm.py`), 1 worker and
the answer cache off. JMeter on a laptop sent a steady **3 requests per second for 240 s**. The load
was the same for all three runs; only the mock's setting changed: course defaults (healthy), a slow
tail (`MOCK_LLM_TAIL_RATE=0.4 MOCK_LLM_TAIL_LATENCY_MS=15000`), and rate limiting
(`MOCK_LLM_RATE_LIMIT_RATE=0.3`).

![Queue depth on EC2 with the course mock: healthy, slow tail, rate limited](images/p3a-async/queue_depth_course_mock_ec2.png)
_Figure: queue depth on EC2. Top: jobs waiting (blue) and running (orange). Bottom: wait of the
oldest job, with the 15 s admission limit (red)._

|                          | Healthy | Slow tail (40% of calls take 15 s) | Rate limited (30% get 429) |
| ------------------------ | ------- | ---------------------------------- | -------------------------- |
| Accepted (202)           | 797     | 780                                | 794                        |
| Refused (503)            | 0       | **7**                              | 0                          |
| Peak jobs waiting        | 12      | **64**                             | 31                         |
| Peak jobs running        | 8       | 8                                  | 8                          |
| Longest wait (oldest job)| 1.4 s   | **16.6 s**                         | 5.1 s                      |

**Healthy:** a small bump at the start, then the queue stays at zero. The worker keeps up.

**Slow tail:** the slow calls fill all 8 slots, so new jobs pile up and the queue rises in waves up
to 64. When slow calls time out and fall back, it drains again. The waves do not get bigger. When the
oldest job waited past 15 s, admission control refused 7 requests (under 1%) with 503 +
`Retry-After`, so the queue could not grow without limit. (The run ended in the middle of a wave;
every earlier wave drained to zero.)

**Rate limited:** 429s are retried with backoff, which causes short bumps, but the worker catches
up each time. The longest wait was 5.1 s.

**Result:** in all three runs the queue stayed bounded and kept coming back down. In the worst case,
admission control at 15 s is what stopped it from growing.

---

## 5. Tradeoffs in the design

Each choice in the pipeline gives something up. These are the five most important, and why we accepted them.

| Choice                                                                    | What we gain                                                                 | What we give up                                                                   | Why we accepted it                                                                          |
| ------------------------------------------------------------------------- | ---------------------------------------------------------------------------- | --------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| **Async job instead of a direct answer**                                  | the API answers in ~50 ms; a slow model cannot slow down the rest of SkiTrak | the client must poll or stream; we need a job table and more moving parts         | the model takes 5–15 s; holding a request open that long is the bigger risk                 |
| **At-least-once delivery** (ack only after the answer is saved)           | no job is lost when a worker crashes                                         | a crashed job runs again, so its model calls are paid twice                       | losing a skier's answer is worse than paying for it twice; the repeat is rare               |
| **Admission control** (refuse new jobs when the oldest has waited > 15 s) | the queue stays short; the jobs we accept still finish in reasonable time    | some skiers get a 503 and must retry                                              | a fast "busy, try again in N s" is better than an answer that arrives too late to be useful |
| **Backoff before a retry** (0.5 s doubling to 10 s)                       | no busy loop while the database is down; far fewer errors                    | after the DB recovers, a job can wait up to ~10 s before its next try             | a few extra seconds after an outage is cheap compared with thousands of wasted retries      |
| **Per-process answer cache**                                              | a repeated question costs 13 ms and no model call; no extra service to run   | each API instance has its own cache, so the hit rate drops as instances are added | fine at our scale; a shared Redis cache is the next step (section 6)                        |

---

## 6. Scaling to the Week 13 target (50,000 concurrent users)

We did not run 50,000 users; this is an estimate from our measured numbers. If each user asks about
one question a minute, that is about **830 questions per second**:

- about **4,200 jobs in progress** at once (830/s × ~5 s per job), and about 170–350 workers;
- about **4,000 database reads per second** just from clients asking "is it done yet?";
- about **$23,000 an hour** in model calls without caching (~$0.0077 per job);
- only ~830 messages a second for RabbitMQ, which is easy for it.

So the queue is not the bottleneck at this scale; the workers, the polling and the model's cost are.
What we would change:

- **Autoscale workers on queue age** (not CPU, since workers mostly wait on the model).
- **Push results instead of polling** (Postgres `LISTEN/NOTIFY` or Redis pub/sub, then SSE).
- **A shared Redis cache**, so every API instance benefits from every cached answer.
- **Precompute recaps** in a quiet-time batch on their own queue.
- **A global limit on model calls**, with fallback answers, to stay under the provider's rate limit.
- **PgBouncer, a quorum queue and a dead-letter queue** for the database connections and the queue.

---

## Appendix A. What each part of the pipeline does

![Async concierge pipeline: the API answers in ~50 ms on the left of the red line; the slow agent and model work happens in the workers on the right](images/p3a-async/p3a_architecture_async.png)
_Figure: the async concierge pipeline._

- **Job states:** `queued` (row written, message in RabbitMQ) → `running` (a worker has it,
  `attempts + 1`) → `done` (answer saved) or `failed` (publish failed, gave up after 3 attempts,
  or the sweeper found it stuck).
- **Ack after save:** the worker acks the message only after the answer is written. If it dies
  first, RabbitMQ gives the message to another worker. A redelivered job that is already `done` is
  acked and skipped, so it is not run twice.
- **Queue:** durable, persistent messages, publisher confirms, `x-max-length` 20,000 with
  `reject-publish`. Each worker takes at most 8 jobs at once (prefetch 8).
- **Admission control:** before accepting a job, the API checks how long the oldest queued job has
  been waiting. Over 15 s it answers 503 with `Retry-After`, because a skier would wait too long.

## Appendix B. Running it

New settings (environment variables, all optional):

| Variable              | Default | Meaning                                                                                                                    |
| --------------------- | ------- | -------------------------------------------------------------------------------------------------------------------------- |
| `SWEEP_EVERY_S`       | 30      | how often the sweeper runs                                                                                                 |
| `RUNNING_TIMEOUT_S`   | 300     | a `running` job untouched this long is marked `failed` (well above the ~80 s worst-case job, so a live job is never swept) |
| `ORPHAN_QUEUED_S`     | 60      | a `queued` job this old is marked `failed`, only when no message is waiting in the queue                                   |
| `JOB_RETENTION_HOURS` | 24      | finished jobs older than this are deleted                                                                                  |
| `DRAIN_TIMEOUT_S`     | 25      | how long a stopping worker waits for its jobs                                                                              |

- A stopping worker needs up to ~30 s to finish its jobs. `docker-compose.yml` gives it 40 s
  (`stop_grace_period: 40s`); under systemd, the default `TimeoutStopSec` of 90 s is enough.
- The new index has to be created once on an existing database:
  `CREATE INDEX IF NOT EXISTS concierge_jobs_finished ON concierge_jobs (finished_at) WHERE status IN ('done','failed');`
- The worker's `/healthz` returns 503 with `"consuming": false` when it is not taking jobs, so a
  health check can tell a stuck worker from a working one.
