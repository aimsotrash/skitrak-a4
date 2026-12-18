# The resilience layer

> Lifted out of `part-b-concierge.md`. The breaker, timeout and retry layer is Ishan's
> deliverable and he reports it, so the standalone report does not claim it. Kept here
> unchanged so the measured degradation table is not lost and a combined group report can
> use it. Section numbering is the original (§7) and no longer matches `part-b-concierge.md`.

## Resilience

Every model and tool call passes through `resilience.py`:

| Mechanism | Setting |
|---|---|
| Per-call timeout | tools `TOOL_TIMEOUT_MS` = 1500 (connect 500); model `LLM_TIMEOUT_MS` = 6000 |
| Retry with exponential backoff + **full jitter** | transient only; `Retry-After` honoured when given |
| Circuit breaker, per tool and for the model | `BREAKER_FAILURES` = 5, `BREAKER_OPEN_MS` = 5000, explicit half-open probe |
| **Breaker state shared across workers** | `concierge_breaker_state`, synced every `BREAKER_SYNC_MS` = 500 |
| Fallback | a templated answer from the facts, with no model call |

Full jitter rather than fixed backoff because synchronized retries from a worker pool re-create the
overload that caused the failure.

### 7.1 The breaker is shared between processes, not just within one

A module-level breaker is per *process*. With N workers, a dead model costs the fleet
**N × `BREAKER_FAILURES`** full timeouts before everyone stops calling it — 5 wasted 6-second
timeouts at one worker, 100 at twenty. Fine at the scale this was first measured at, wrong at the
scale the assignment is about.

The first worker to open a breaker writes it to `concierge_breaker_state`; the others adopt it on
their next sync. Three properties make this safe:

- **The hot path never touches the database.** Only transitions are written (opening is rare), and
  readers poll on a timer. An individual call still consults local memory, so this makes the fleet
  learn faster without putting Postgres on the latency path.
- **The remaining window is carried over, not restarted.** An adopter reopens at the moment the
  discoverer would have. Restarting the window would ratchet the outage longer with every sync.
- **It fails open.** Any error in the sync leaves every local breaker exactly as it was, so the
  worst case is the per-process behaviour we had before — never a breaker that is open because the
  sync itself broke.

Measured with three workers (`scripts/evidence.py breaker`): a peer publishes, and all three adopt
within 1.5 s having recorded **zero failures of their own** — against the 10 extra failed calls a
per-process breaker would have charged.

### 7.2 Measured degradation

`scripts/degrade.py`, 80 runs at concurrency 8 per profile, against the mock LLM with faults
injected (`tools/mock-llm`, an OpenAI-shaped service with knobs for latency, tail latency, 500s,
429s, concurrency limit and token prices):

| Profile | p50 | p95 | Degraded | Breaker | Cost / 1K | Failed |
|---|---|---|---|---|---|---|
| healthy | 4,004 ms | 5,170 ms | 0 / 80 | closed, 0 trips | $8.52 | **0** |
| 40% tail latency @ 15 s | **2 ms** | 13,735 ms | 76 / 80 (95%) | **2 trips, 360 calls refused** | **$0.53** | **0** |
| 30% rate limited | 5,057 ms | 6,874 ms | 3 / 80 (3.8%) | **closed, 0 trips** | $7.90 | **0** |

Three things in that table are the actual result:

- **p50 of 2 ms under the worst fault.** Once the breaker opens, the fallback path answers from
  already-gathered tool results with no model call. The answer is shorter, still correct, and
  arrives in single-digit milliseconds. The p95 of 13.7 s belongs to the requests that went through
  *before* the breaker opened.
- **Cost fell 16× during the outage** ($8.52 → $0.53 per 1K). The mock received **54 requests
  instead of 400** — the breaker refused 360 calls that would each have burned a 6-second timeout.
  A breaker is a cost control as much as a latency control.
- **The breaker correctly stayed closed under rate limiting.** 126 calls were rate limited, 100 were
  retried, 374 succeeded, and only 3 answers degraded. A 429 with a `Retry-After` is a *scheduling*
  instruction, not a failure, and tripping a breaker on it would have converted a slow dependency
  into an unavailable one. Classification is load-bearing.

**Zero failed jobs in all three profiles.** The system degrades answer quality; it does not drop work.
