"""Every setting the concierge has, read from the environment once at import.

Same convention as the rest of SkiTrak (deployment/consumer.env, deployment/setenv.sh): environment
variables with defaults that work on a laptop. The breaker settings are deliberately named the same
as the consumer's (BREAKER_FAILURES, BREAKER_OPEN_MS) because they mean the same thing.
"""

import os


def _str(name: str, default: str) -> str:
    value = os.getenv(name)
    return default if value is None or value == "" else value


def _int(name: str, default: int) -> int:
    return int(_str(name, str(default)))


def _float(name: str, default: float) -> float:
    return float(_str(name, str(default)))


def _bool(name: str, default: bool) -> bool:
    return _str(name, "true" if default else "false").strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------- the SkiTrak services (tools)

# the ALB in front of the ingest servers, or one server. the context path is /skitrak (war finalName)
SKITRAK_BASE_URL = _str("SKITRAK_BASE_URL", "http://localhost:8080/skitrak")

# a tool call is a network hop to a service that already has a bulkhead and answers 503 fast when it is
# saturated, so the timeout can be tight. the p99 of /skiers/{id}/stats in assignment 3 was single-digit ms
TOOL_CONNECT_TIMEOUT_MS = _int("TOOL_CONNECT_TIMEOUT_MS", 500)
TOOL_TIMEOUT_MS = _int("TOOL_TIMEOUT_MS", 1500)
TOOL_RETRY_ATTEMPTS = _int("TOOL_RETRY_ATTEMPTS", 3)      # total tries, not retries after the first
TOOL_RETRY_BASE_MS = _int("TOOL_RETRY_BASE_MS", 100)      # 100, 200, 400 ... with jitter

# ---------------------------------------------------------------- the model

LLM_BASE_URL = _str("LLM_BASE_URL", "http://localhost:9000")
LLM_MODEL = _str("LLM_MODEL", "mock-skitrak-1")
LLM_API_KEY = _str("LLM_API_KEY", "")                     # the mock ignores it; a real endpoint would not

# generation is seconds, not milliseconds, and the timeout bounds a worker's time on one call. both numbers
# come from measurement (load-tests/resilience/): on the course mock a normal answer took at most 1.7 s and a
# slow one 6 s or 15 s, so 2.5 s never cuts a normal answer, and giving up plus a fresh try beats waiting.
# with 40% of calls slow, 2.5 s x 3 tries gave 95% full answers and p95 7.2 s, against 83% and 12.7 s for 6 s x 2
LLM_TIMEOUT_MS = _int("LLM_TIMEOUT_MS", 2500)
LLM_CONNECT_TIMEOUT_MS = _int("LLM_CONNECT_TIMEOUT_MS", 1000)
LLM_RETRY_ATTEMPTS = _int("LLM_RETRY_ATTEMPTS", 3)          # total tries, not retries after the first
LLM_RETRY_BASE_MS = _int("LLM_RETRY_BASE_MS", 250)
# a 429 carries Retry-After. honour it, but not past this: a model that asks for 60 s is telling us to fall
# back, not to hold a worker for a minute
LLM_MAX_RETRY_AFTER_MS = _int("LLM_MAX_RETRY_AFTER_MS", 3000)
# an attempt with less time than this would usually time out, and that timeout would be counted
# against the model as if it were unwell. about the healthy p50 of the course mock (0.8-1.2 s)
LLM_MIN_ATTEMPT_MS = _int("LLM_MIN_ATTEMPT_MS", 1000)

# ---------------------------------------------------------------- circuit breakers

BREAKER_FAILURES = _int("BREAKER_FAILURES", 5)            # consecutive failures that open it
BREAKER_OPEN_MS = _int("BREAKER_OPEN_MS", 5000)           # how long it stays open before one probe goes through
BREAKER_HALF_OPEN_PROBES = _int("BREAKER_HALF_OPEN_PROBES", 1)

# The model's breaker uses a failure-rate policy; tool breakers keep N-in-a-row. The model fails
# partially (the degraded profiles are 40% slow / 30% 429), where N-in-a-row is noisy; a tool is
# usually either up or down, where N-in-a-row is the fastest to notice.
# Rate policy: open when LLM_BREAKER_FAILURE_RATE of the calls in the last LLM_BREAKER_WINDOW_MS
# failed, once there are LLM_BREAKER_MIN_CALLS. 0.7 is well above the degraded profiles and well
# below an outage; in simulation: ~0.3 false trips per 5 min at 40% (vs ~5 for 5-in-a-row), and it
# still opens ~3 s into an outage. LLM_BREAKER_POLICY=consecutive brings back the old behaviour.
LLM_BREAKER_POLICY = _str("LLM_BREAKER_POLICY", "rate")
LLM_BREAKER_FAILURE_RATE = _float("LLM_BREAKER_FAILURE_RATE", 0.7)
LLM_BREAKER_MIN_CALLS = _int("LLM_BREAKER_MIN_CALLS", 10)
LLM_BREAKER_WINDOW_MS = _int("LLM_BREAKER_WINDOW_MS", 10000)

# ---------------------------------------------------------------- the agent loop

# the loop is bounded, not open-ended: at most this many planner turns, so a confused planner cannot spend
# an unbounded number of model calls on one job
AGENT_MAX_STEPS = _int("AGENT_MAX_STEPS", 4)
AGENT_DEADLINE_MS = _int("AGENT_DEADLINE_MS", 20000)      # wall clock for one whole job, tools and model included

# who decides the next tool:
#   llm            the model plans every step. the most faithful agent loop, and the most expensive -
#                  one model call per tool plus one to compose, so four per job with three tools
#   hybrid         the model plans the first step, the deterministic planner finishes. two model calls
#   deterministic  no planner call at all; the model is used only to write the answer. one call
# the fallback when the model is unavailable is always the deterministic planner, whatever this says
AGENT_PLANNER = _str("AGENT_PLANNER", "llm")

# context assembly (agent/context.py). PROMPT_TOKEN_BUDGET is the hard ceiling on what gets sent; the rest
# are the shares inside it, biggest first. they sum to less than the budget on purpose - the slack absorbs
# the system prompt's own length
PROMPT_TOKEN_BUDGET = _int("PROMPT_TOKEN_BUDGET", 1600)
TOOL_RESULT_TOKEN_BUDGET = _int("TOOL_RESULT_TOKEN_BUDGET", 700)
RETRIEVAL_TOKEN_BUDGET = _int("RETRIEVAL_TOKEN_BUDGET", 500)
QUESTION_TOKEN_BUDGET = _int("QUESTION_TOKEN_BUDGET", 120)
COMPLETION_TOKEN_RESERVE = _int("COMPLETION_TOKEN_RESERVE", 300)   # max_tokens asked of the model

# how the corpus is searched:
#   bm25    keyword scoring, no dependencies, and the fastest to build and to query
#   vector  the assignment's bonus: TF-IDF reduced by SVD, searched by cosine (retrieval/vectors.py)
#   hybrid  the default. both, fused by reciprocal rank
#
# hybrid is the default on evidence, and the evidence changed once it was collected properly.
# Measured over 19 labelled queries the three modes were indistinguishable at top-1 and bm25 was
# the obvious choice; measured over 63 - every resort, every chunk kind - hybrid wins every group:
# 67% vs 57% hit@1 overall, and 43% vs 24% on paraphrased queries, which are most of what a person
# actually types. The first result was not wrong, it was underpowered, and the cost of being wrong
# about it is 50 microseconds a query. scripts/compare_retrieval.py reproduces both numbers.
RETRIEVAL_MODE = _str("RETRIEVAL_MODE", "hybrid")
VECTOR_DIMS = _int("VECTOR_DIMS", 128)                    # SVD rank for the vector index

RETRIEVAL_K = _int("RETRIEVAL_K", 4)                      # chunks kept from the ranking
RETRIEVAL_CANDIDATES = _int("RETRIEVAL_CANDIDATES", 20)   # scored before the top k is taken
CHUNK_TOKEN_CAP = _int("CHUNK_TOKEN_CAP", 160)            # a single chunk can never eat the whole budget
# a tool result inside the planner conversation. it stays in the messages for every later step,
# so it is charged once per remaining step, not once - which is why it is capped separately
# and more tightly than the facts block that goes into the final compose call
TOOL_MESSAGE_TOKEN_CAP = _int("TOOL_MESSAGE_TOKEN_CAP", 200)

CORPUS_DIR = _str("CORPUS_DIR", os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "corpus"))

# ---------------------------------------------------------------- queue, store, cache

RABBIT_HOST = _str("RABBIT_HOST", "localhost")
RABBIT_USER = _str("RABBIT_USER", "guest")
RABBIT_PASS = _str("RABBIT_PASS", "guest")
RABBIT_PORT = _int("RABBIT_PORT", 5672)
# the concierge's own queue. durable, with a length cap that rejects publishes rather than dropping the
# oldest job, the same choice the swipe queues make in Topology.java
CONCIERGE_QUEUE = _str("CONCIERGE_QUEUE", "concierge.jobs")
CONCIERGE_QUEUE_MAX = _int("CONCIERGE_QUEUE_MAX", 20000)
WORKER_PREFETCH = _int("WORKER_PREFETCH", 8)              # jobs in flight per worker process
WORKER_CONCURRENCY = _int("WORKER_CONCURRENCY", 8)        # asyncio tasks consuming them
WORKER_HTTP_PORT = _int("WORKER_HTTP_PORT", 8091)         # the worker's own /metrics, like the consumer's HEALTH_PORT
# how many times a job may be taken off the queue before it is given up on. a job that keeps
# failing the same way would otherwise cycle forever and crowd out live work
JOB_MAX_ATTEMPTS = _int("JOB_MAX_ATTEMPTS", 3)
QUEUE_SAMPLE_MS = _int("QUEUE_SAMPLE_MS", 1000)           # how often the worker samples queue depth

# ---------------------------------------------------------------- overload control
#
# The queue keeps the system stable under overload - jobs wait instead of failing - but stability
# is not the same as usefulness. A concierge answer is worth something for about as long as the
# skier is still on the chairlift; one delivered 84 seconds later has cost five model calls to
# produce something nobody will read. These three settings decide what to do when the backlog says
# we cannot answer in time, and all three prefer an honest refusal or a plainer answer over an
# expensive late one.

# at submit: if the oldest job still queued has been waiting longer than this, stop accepting new
# ones and answer 503 with Retry-After. Measured from the queue itself rather than estimated from
# a configured capacity, so it needs no retuning when workers are added or the model gets slower
ADMISSION_MAX_QUEUE_WAIT_S = _int("ADMISSION_MAX_QUEUE_WAIT_S", 15)
ADMISSION_SAMPLE_MS = _int("ADMISSION_SAMPLE_MS", 1000)   # how often the API re-reads that age

# at the worker: a job that has already waited this long skips the model entirely and is answered
# from its tool results. The numbers are the same; it costs ~25 ms and no tokens instead of ~4 s
# and five calls, which is also what lets a backlog drain quickly once one has formed
JOB_STALE_S = _int("JOB_STALE_S", 45)

# at the worker: above this queue depth, plan deterministically instead of asking the model which
# tool to call. Five model calls become one, so throughput rises about fivefold, and the
# deterministic planner picks the same tools anyway for the shape of question this agent gets.
# 0 disables it
ADAPTIVE_PLANNER_DEPTH = _int("ADAPTIVE_PLANNER_DEPTH", 20)

# ...and the same decision taken *before* the depth is there to see. Queue depth is a lagging
# signal: by the time it reads 20, twenty skiers are already waiting. Comparing the arrival rate
# with the rate we are actually finishing jobs says the backlog is coming while it is still small.
# This is what turns the control loop from reactive into predictive; measured over a sliding
# window from concierge_jobs, so it costs one indexed query per sample, not per job. 0 disables it
PREDICTIVE_ADMISSION = _bool("PREDICTIVE_ADMISSION", True)
PREDICTIVE_MARGIN = _float("PREDICTIVE_MARGIN", 1.0)      # engage when arrivals > completions * this
RATE_WINDOW_S = _int("RATE_WINDOW_S", 10)                 # sliding window both rates are measured over
RATE_MIN_SAMPLES = _int("RATE_MIN_SAMPLES", 5)            # below this many arrivals the rate is noise

# the breaker, shared across worker processes through concierge_breaker_state. Only transitions are
# written and readers poll on this interval, so an individual call still consults local memory and
# pays nothing extra. Set false to go back to a strictly per-process breaker
BREAKER_SHARED = _bool("BREAKER_SHARED", True)
BREAKER_SYNC_MS = _int("BREAKER_SYNC_MS", 500)

# a recap describes a day that may not be over. The stored copy is returned only while the skier's
# run count still matches it; one cheap tool call (no model, no tokens) decides that, so a stale
# recap is refreshed instead of being frozen at whatever the day looked like when it was first asked
RECAP_REFRESH_ON_NEW_RUNS = _bool("RECAP_REFRESH_ON_NEW_RUNS", True)

DB_HOST = _str("DB_HOST", "localhost")
DB_PORT = _int("DB_PORT", 5432)
DB_NAME = _str("DB_NAME", "skitrak")
DB_USER = _str("DB_USER", "skitrak")
DB_PASS = _str("DB_PASS", "skitrak")
DB_POOL_MIN = _int("DB_POOL_MIN", 2)
DB_POOL_MAX = _int("DB_POOL_MAX", 8)

def dsn() -> str:
    return (f"host={DB_HOST} port={DB_PORT} dbname={DB_NAME} user={DB_USER} password={DB_PASS}"
            " application_name=skitrak-concierge")


# answers are cached by (agent, skier, resort, day, normalised question). a cache hit skips the model
# entirely, which is the cheapest thing in the cost model and the first fallback when the breaker is open
ANSWER_CACHE_TTL_S = _int("ANSWER_CACHE_TTL_S", 60)
ANSWER_CACHE_MAX = _int("ANSWER_CACHE_MAX", 2000)

# ---------------------------------------------------------------- cost model

# mirror tools/mock-llm's defaults; the report quotes cost per 1000 requests from these
PRICE_PROMPT_PER_1K = _float("PRICE_PROMPT_PER_1K", 0.003)
PRICE_COMPLETION_PER_1K = _float("PRICE_COMPLETION_PER_1K", 0.015)
