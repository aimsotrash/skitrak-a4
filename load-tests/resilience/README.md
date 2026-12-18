# Concierge resilience measurements

Measurements behind the concierge's model-call settings: the per-call timeout and the number of tries.
All runs use the course's mock LLM.

## Model latency baseline

`model_latency_baseline.csv` records 200 direct calls to the mock on its default settings (800 ms plus up
to 400 ms, with 5% of calls taking 6 s), 16 at a time, collected with `concierge/scripts/llm_latency_probe.py`.

| | Calls | Latency |
|---|---|---|
| Normal answers | 192 | p99 1,599 ms, max 1,665 ms |
| Slow answers | 8 | 6,005 to 6,521 ms |

No answer fell between 2 s and 6 s. Seven of the eight slow answers arrived within 11 ms after 6 s, so a
6 s timeout abandons them just before they complete. A 2.5 s timeout sits 50% above the slowest normal
answer and cuts slow calls short, leaving time for further tries within the same budget.

## Timeout and retry comparison

Both runs drive the full pipeline (API, queue, worker, mock) under the assignment's degraded profile, where
40% of model calls take 15 s. Load is identical: one job per second for 240 s. The answer cache is disabled
so that every job calls the model.

| | 6 s timeout, 2 tries | 2.5 s timeout, 3 tries |
|---|---|---|
| Jobs | 256 | 258 |
| Full answers | 212 (82.8%) | 245 (95.0%) |
| Fallback answers | 44 | 13 |
| Job time p50 / p95 / p99 | 1,554 / 12,702 / 12,761 ms | 1,553 / 7,189 / 8,651 ms |
| Cost per 1,000 answers | $1.53 | $1.74 |
| Cost per 1,000 full answers | $1.85 | $1.83 |
| Circuit-breaker trips | 0 | 0 |
| Jobs shed, rejected or failed | 0 | 0 |

- The unchanged p50 shows that the shorter timeout never cut off a normal answer.
- Cost per answer rises only because more jobs receive a model-written answer (fallbacks cost nothing);
  cost per full answer is unchanged.
- In the 2.5 s run the model breaker recorded 245 successes and 147 failures (37.5%), below its 70%
  threshold, so it correctly stayed closed.
- Job times include JMeter's 500 ms polling interval.

The concierge now defaults to a 2.5 s timeout with 3 tries (`concierge/skitrak_concierge/config.py`).

## Contents

| Path | What it holds |
|---|---|
| `model_latency_baseline.csv` | Status and latency of every probe call |
| `timeout_6000ms_2tries/` | Run with a 6 s timeout and 2 tries |
| `timeout_2500ms_3tries/` | Run with a 2.5 s timeout and 3 tries |
| `timeout_2500ms_3tries_breaker.csv` | Model breaker state, sampled every second, during the 2.5 s run |

Each run folder contains the run settings (`settings.txt`), raw JMeter samples (`results.jtl`), queue depth
over time (`queue.csv`), and API and worker metrics before and after the run. JMeter's HTML reports are not
included; they can be regenerated from `results.jtl`.

## Reproducing

```bash
# stack against the course mock, with the timeout settings passed through
cd deployment/local
docker compose -f docker-compose.yml -f course-mock.yml -f resilience-tuning.yml up -d

# model latency baseline (mock on its defaults)
MOCK_LLM_TAIL_RATE=0.05 docker compose -f docker-compose.yml -f course-mock.yml up -d --force-recreate course-mock-llm
python concierge/scripts/llm_latency_probe.py --url http://127.0.0.1:9001 --calls 200 --concurrency 16

# one comparison run; set the worker first, e.g. LLM_TIMEOUT_MS=6000 LLM_RETRY_ATTEMPTS=2
LLM_TIMEOUT_MS=2500 LLM_RETRY_ATTEMPTS=3 docker compose -f docker-compose.yml -f course-mock.yml \
  -f resilience-tuning.yml up -d --force-recreate concierge-worker
cd ../../load-tests/jmeter
./run-concierge.sh --mock course tail -Jrate=60 -Jthreads=24 -Jduration=240
```
