-- Assignment 4, part B: the concierge's own tables, in the same skitrak database.
--   psql -h DB_HOST -U skitrak -d skitrak -f concierge/sql/concierge_schema.sql
--
-- Two tables and nothing else. The queue itself is RabbitMQ (concierge.jobs); these tables hold the
-- state that has to outlive the worker that was processing a job, which the queue cannot:
--
--   concierge_jobs    the job handle. the API writes a row and returns its id, a worker fills in
--                     the answer, and GET /concierge/jobs/{id} reads it back - from any instance
--                     behind the load balancer, which is the reason this is a table and not a
--                     dictionary in the API process.
--   concierge_recaps  the end-of-day recap per skier, written once.
--
-- Neither is on the swipe path. The ingest servers and the write-behind consumer never touch them,
-- so the concierge cannot slow the pipeline down by writing here - the only shared resource is the
-- database itself, which is why the concierge gets its own small pool rather than the servers'.

CREATE TABLE IF NOT EXISTS concierge_jobs (
  job_id           uuid        PRIMARY KEY,
  -- the caller's Idempotency-Key, if it sent one. unique, so submitting the same request twice
  -- (a retry, a double-tapped button, a JMeter thread group that repeats) returns the first job's
  -- id instead of queueing a second agent run with its own model bill
  idempotency_key  text        UNIQUE,
  agent            text        NOT NULL,          -- concierge | recap
  skier_id         integer     NOT NULL,
  resort_id        smallint,
  day_id           smallint,
  question         text        NOT NULL,
  request          jsonb       NOT NULL,
  status           text        NOT NULL,          -- queued | running | done | failed
  answer           text,
  degraded         boolean     NOT NULL DEFAULT false,
  degraded_reason  text,
  result           jsonb,                         -- the trace: tools, timings, context budget, breakers
  attempts         smallint    NOT NULL DEFAULT 0,
  submitted_at     timestamptz NOT NULL DEFAULT now(),
  started_at       timestamptz,
  finished_at      timestamptz,
  worker           text
);

-- the queue-depth query ("how many are still queued, and how old is the oldest") and the sweeper
-- (worker.sweeper, every 30 s) that fails jobs left in 'running' or orphaned in 'queued'
CREATE INDEX IF NOT EXISTS concierge_jobs_status ON concierge_jobs (status, submitted_at);

-- the sweeper's clean-up of finished jobs older than the retention: finds them by finish time
-- without reading the whole table. Partial index: only finished rows are in it
CREATE INDEX IF NOT EXISTS concierge_jobs_finished ON concierge_jobs (finished_at)
  WHERE status IN ('done', 'failed');

-- the end-of-day recap, one per skier per resort-day. the primary key is what makes the write
-- idempotent: a job redelivered by RabbitMQ after a worker died mid-run inserts nothing the second
-- time, so a skier cannot end up with two different recaps for the same day. the same trick the
-- assignment-3 consumer uses for swipes (INSERT ... ON CONFLICT DO NOTHING on the event id)
CREATE TABLE IF NOT EXISTS concierge_recaps (
  skier_id    integer     NOT NULL,
  day_id      smallint    NOT NULL,
  resort_id   smallint    NOT NULL,
  recap       text        NOT NULL,
  runs        integer,
  vertical    integer,
  degraded    boolean     NOT NULL DEFAULT false,  -- written without the model
  job_id      uuid,
  created_at  timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (skier_id, day_id, resort_id)
);

-- Shared circuit-breaker state. Without this the breaker is per *process*: each worker has to burn
-- its own BREAKER_FAILURES timeouts to discover a model that another worker already knows is down,
-- so a fleet of N workers wastes N x 5 full timeouts instead of 5. That is fine at one worker and
-- wrong at twenty, which is exactly the scale this assignment is about.
--
-- Only state *transitions* are written here (opening is rare), and readers poll on a timer rather
-- than per call, so the hot path keeps its local in-memory check and pays nothing. This table makes
-- the fleet learn faster; it is not consulted to decide an individual call.
CREATE TABLE IF NOT EXISTS concierge_breaker_state (
  name       text        PRIMARY KEY,            -- llm | get_skier_stats | ...
  opened_at  timestamptz NOT NULL DEFAULT now(),
  open_ms    integer     NOT NULL,
  opened_by  text                                -- which worker found out first
);
