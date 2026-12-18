# Part B — The SkiTrak Concierge

**Author:** Preethi Gajawada (preethi.gajawada@skitrak.invalid)
**Branch:** `preethi`, merged to `main` (PR #1)
**Baseline:** Nikhil's Assignment 3 server
**Date:** December 2026

---

## 0. Scope: what is mine

| Owned | Not mine |
|---|---|
| Tool wrappers over the A3 stats API and resort leaderboard | Async pipeline — queue, worker, SSE (Prakshi) |
| BM25 keyword index over the resort-info corpus | Resilience layer — breaker, timeouts, retries (Ishan) |
| Vector store over the same corpus (bonus) | Part A optimization and its JMeter runs |
| The agent loop: plan → tools + retrieval → compose | Assembly of the combined group PDF |
| Context assembly under an explicit token budget | |
| The end-of-day recap agent | |
| Job store and overload control | |
| A mock LLM with controllable latency, errors and rate limits | |
| End-to-end JMeter harness for the concierge, and the cost model | |

**Size:** 60 files. Excluding a 9,452-line generated JSON corpus (400 lifts × 10 resorts), about
**7,400 lines** of source, SQL, tests, scripts and deployment config. **83 tests pass**, plus 30
end-to-end checks against a live stack. One new Java servlet (164 lines) was added to the A3 server.

Two paragraphs on the one thing I'd want read before the rest:

> The model is not the system. It is a **slow, flaky, expensive downstream dependency** that happens
> to speak English. Every design decision below follows from treating it that way — putting it
> behind a queue, behind a breaker, behind a timeout, and behind a token budget — rather than from
> treating it as a magic box that answers questions.
>
> The corollary shaped the whole implementation: **the model is never allowed to be the source of a
> number.** Every figure in every answer is computed in Python from a tool result, handed to the
> model as a fact, and templated into the sentence. The model chooses words. It never does
> arithmetic, and it is never trusted to remember a value.

---

## 1. Tool wrappers around the A3 stats API and the resort leaderboard

### 1.1 What was built

Three tools, each a typed wrapper exposed to the model as an OpenAI-style function schema
(`skitrak_concierge/tools/skitrak.py`):

| Tool | Backs onto | Returns |
|---|---|---|
| `get_skier_stats` | A3 `GET /skiers/{id}/days/{day}` | runs, total vertical, per-lift ride counts |
| `get_resort_leaderboard` | **new** `GET /resorts/{id}/leaderboard` | rank, standings, gap to next skier |
| `search_resort_info` | local BM25 / vector index | top-k corpus chunks |

The leaderboard endpoint did not exist in A3, so I wrote it: `server-v3/src/main/java/ResortServlet.java`,
mapped at `/resorts/*` in `web.xml`. Two queries serve it. The first uses a window function placed
**before** `ORDER BY`/`LIMIT`, so a single scan yields both the top-N standings and the freshness
timestamp:

```sql
SELECT skier_id AS "skierID", vertical, runs,
       max(last_ts) OVER () AS "asOf"
FROM skier_day WHERE resort_id = ? AND day_id = ?
ORDER BY vertical DESC, skier_id LIMIT ?
```

The second computes one skier's rank with filtered aggregates rather than a self-join, and returns
`verticalToPassNext` — the concrete number of feet needed to overtake the skier above:

```sql
SELECT count(*) FILTER (WHERE vertical > ? OR (vertical = ? AND skier_id < ?)) + 1 AS rank,
       count(*) AS skiers,
       min(vertical) FILTER (WHERE vertical > ?) AS "verticalAbove"
FROM skier_day WHERE resort_id = ? AND day_id = ?
```

The tie-break (`vertical DESC, skier_id`) is identical in both, so a skier's displayed rank always
agrees with their position in the displayed list.

### 1.2 What makes them *tools* rather than HTTP clients

Four things sit between the model and the network, in `tools/base.py`:

1. **Argument validation.** The model proposes arguments; `agent/loop.py::_validate` decides them.
   Proposed values are checked against the request and overridden where the request already knows
   better. This closed a real bug: the planner would guess a `resortID` and retrieve another
   resort's opening hours for a skier who had never been there. The known resort is now always
   injected for `search_resort_info`, and evidence beats the planner's guess for the leaderboard.
2. **A per-run memo.** Results are keyed on `sha256(json.dumps(args, sort_keys=True))`, so a planner
   that asks the same question twice in one run pays once. Sorted keys make the hash
   argument-order-independent.
3. **Error classification.** `_raise_for_status` maps 404 → *not a failure* (a skier with no swipes
   is a valid answer), 429 → transient, honouring `Retry-After`; 5xx → transient; other 4xx →
   permanent, so a malformed request is never retried.
4. **A per-tool circuit breaker and retry policy** — in the resilience layer, which is Ishan's;
   see `part-b-resilience.md`. The wrappers classify the error, the layer decides what to do about it.

Each result is projected down to the fields the agent actually uses before it enters the prompt.
A 40-lift day becomes a handful of tokens, not a JSON dump.

---

## 2. A keyword index over the resort-info corpus

### 2.1 The corpus

450 chunks: 400 lift chunks (one per lift, 10 resorts × 40) and 50 resort chunks
(10 resorts × 5 sections — hours, trails, terrain, facilities, policies). Lift data is generated
from the A3 schema (`scripts/build_corpus.py`); resort prose is hand-written
(`corpus/resorts.json`). Mean chunk length is 89 tokens.

### 2.2 Okapi BM25

`retrieval/bm25.py` — standard scoring with k₁ = 1.5, b = 0.75 and the non-negative idf form, over
an inverted index. The interesting work was not the formula; it was tokenization, where two bugs
each cost real accuracy:

**Decimals were being split.** The tokenizer broke `1.7` into `1` and `7`. Because `7` then appeared
in nearly every lift chunk, its idf collapsed and **lift 7 became unfindable**. Fixed by matching
decimal and colon-joined numbers as single tokens:

```python
TOKEN = re.compile(r"[a-z0-9']+(?:[.:][0-9]+)+|[a-z0-9']+")
```

**The first stemmer was worse than no stemmer.** It mapped `minutes` → `minut` while leaving
`minute` as `minute` — so the two inflections of one word stopped matching each other, which is the
exact opposite of what a stemmer is for. The rewrite is deliberately conservative: `-ies` → `y`;
`-ing`/`-ed` stripped only if ≥ 4 characters remain; `-es` removed whole only after a sibilant
(`s, x, z, ch, sh`), otherwise only the `-s`; and words ≤ 3 characters, pure digits, and `-ss`/`-us`
endings are skipped entirely. I verified it by asserting that 12 inflection pairs collapse to the
same stem **and** that 8 words that merely look inflected survive intact.

**Measured effect:** hit@1 on the keyword query set went from **70% → 100%**.

`explain()` returns the per-term score contributions for any hit, which is how both bugs were found.

---

## 3. The vector store (bonus) — and a conclusion that reversed

`retrieval/vectors.py` implements LSA: TF-IDF (log1p term frequency, smoothed idf, L2-normalised) →
truncated SVD to 128 dimensions → cosine similarity, with queries folded in via
`q @ components.T / singular`. A hybrid mode fuses both rankings with reciprocal rank fusion
(constant 60). Index build: 450 chunks, 676-term vocabulary, **0.892 explained variance, 93 ms**.

**This section originally reported that the bonus did not pay off. That conclusion was wrong, and
the way it was wrong is the more interesting result.**

The first evaluation used 19 labelled queries. On that set the three modes were indistinguishable
at top-1 (12/19 each) and the vector store's entire advantage was one query at rank 3. The
reasonable reading was that a 450-chunk corpus over a 676-word vocabulary is too small and too
keyword-friendly for embeddings to earn their cost, so BM25 stayed the default.

Nineteen queries is enough to catch a tokenizer bug. It is not enough to rank two retrieval
systems. Re-run over **63** labelled queries — every resort, every chunk kind, the same three
groups — the ordering is unambiguous and it is not the one originally reported:

| Group | n | BM25 hit@1 / @3 | Vector hit@1 / @3 | Hybrid hit@1 / @3 |
|---|---|---|---|---|
| keyword (terms appear in the chunk) | 30 | 29/30 (97%) / 30 | 29/30 (97%) / 30 | **30/30 (100%)** / 30 |
| paraphrase (same idea, other words) | 21 | 5/21 (24%) / 10 | 7/21 (33%) / 13 | **9/21 (43%)** / 13 |
| unseen (vocabulary absent from corpus) | 12 | 2/12 (17%) / 3 | 2/12 (17%) / 5 | **3/12 (25%)** / 5 |
| **all** | **63** | 36/63 (57%) / 43 | 38/63 (60%) / 48 | **42/63 (67%) / 48** |

Mean search latency: BM25 **0.02 ms**, vector 0.07 ms, hybrid 0.07 ms.

**Hybrid wins every group**, by 10 points of hit@1 overall and by 19 points on paraphrased queries —
which are most of what a person actually types. The cost of the switch is **50 microseconds per
query**. `RETRIEVAL_MODE` now defaults to `hybrid`.

Two things are worth drawing out of this, because they matter more than which index won:

**The first result was not a mistake in the measurement; it was an underpowered measurement.** The
19 queries were correctly labelled and correctly scored. They simply could not resolve a 10-point
difference. An evaluation set that is too small does not return "no answer" — it returns a
confident wrong one, and nothing about the output says which you got.

**The original conclusion was the comfortable one.** "The simpler thing won, so we shipped the
simpler thing" is an easy result to write up and a hard one to doubt. It survived precisely because
it sounded like good engineering judgement. What dislodged it was deciding to grow the evaluation
set *before* looking at whether the existing answer felt right.

The caveat that remains: these queries were written by the same person who read the corpus, so the
absolute hit rates are optimistic. The *relative* ordering is not affected — all three modes are
scored against identical labels — but a set written by someone who had never seen the corpus would
report lower numbers for everyone.

## 4. The agent loop

### 4.1 Shape

`agent/loop.py`. Plan → act → observe, repeated, then compose:

```
plan      ask the model which tool to call next, given the question and what is known
act       validate the proposed arguments, invoke the tool through the resilience layer
observe   project the result down, add it to the evidence, bound it for the planner messages
compose   build facts from the evidence, assemble a bounded prompt, ask for the sentence
```

A real run from `verify.py`, against the live stack:

```
planner: llm   steps: 3   model calls: 5   duration: 5001 ms
tool call order: get_skier_stats -> get_resort_leaderboard -> search_resort_info
facts: totalRuns, totalVertical, favoriteLift, resort, asOf, rank, gapToNext,
       leader, friend, suggestedLift, resortNote
answer: "You skied 10,808 vertical feet across 38 runs today. Your favourite lift was
         Alpenglow Tram (lift 6), ridden 18 times. That puts you at 9th of 696 skiers…"
```

### 4.2 Bounding the loop

An agent loop is an unbounded `while` around a paid network call, so it gets three independent
stops. Any one of them alone is a liveness bug:

| Guard | Setting | Stops |
|---|---|---|
| step count | `AGENT_MAX_STEPS` = 4 | a planner that keeps asking |
| wall-clock deadline | `AGENT_DEADLINE_MS` = 20000 | slow calls that each individually succeed |
| compose reserve | `LLM_TIMEOUT_MS + 500` | **planning starving composing** |

The third was found by measurement, not by reasoning. In an early run, **4 of 30 jobs** finished with
"deadline exceeded before composing" — the loop had spent its whole budget gathering evidence and
had nothing left to write the sentence with. The loop condition now reserves time for the final
call:

```python
while steps < config.AGENT_MAX_STEPS and deadline.remaining_ms > compose_reserve_ms:
```

and each call's timeout is clamped to the remaining budget. That failure mode went to **zero**.

### 4.3 Arithmetic happens before the model

`agent/facts.py` computes every number — totals, rank, gap-to-next, best lift for the remaining
time (max feet-per-minute, ceiling division) — and renders the sentence from a fact list. Three
answer-quality bugs were fixed here, all found by reading output rather than by tests: "1 more laps"
(plural agreement), a suggestion that read as describing the *friend* rather than the skier
(narrative ordering), and a `resortNote` that quoted a chunk's self-identifying heading fragment
instead of its content (`_last_sentence` / `_sentence_after_heading`).

### 4.4 Submitting does not block

`POST /concierge/ask` returns **202 + a job handle in ~4 ms**; the run itself takes ~5,000 ms.
The request thread is never held open across a model call. RabbitMQ carries the job (publisher
confirms on), a worker pool consumes it, and Postgres `concierge_jobs` holds the state machine.
Idempotency is enforced at both ends: a unique `idempotency_key` column rejects duplicate
submissions, and the recap write is `ON CONFLICT DO NOTHING`.

---

## 5. Context assembled under an explicit size limit

**This is the section the assignment asks the report to explain, so it is the most detailed one.**

The budget is fixed **before anything is retrieved**. Retrieval is fitted to the budget; the budget
is never grown to fit retrieval. `agent/context.py`:

| Section | Share | Enforcement |
|---|---|---|
| **Total prompt** | `PROMPT_TOKEN_BUDGET` = 1600 | hard ceiling; nothing is sent above it |
| system instructions | ~70 measured | fixed text, measured rather than assumed |
| question | 120 | truncated at a sentence boundary if longer |
| facts (tool results) | 700 | projected down inside each tool; trimmed from the end if still over |
| retrieval | 500 | top-k chunks, each capped at `CHUNK_TOKEN_CAP` = 160 |
| completion reserve | 300 | sent as `max_tokens`, on top of the prompt |

The shares sum deliberately to less than the ceiling; the slack absorbs chat framing.

**Retrieval is bounded three times over:** 20 candidates are scored, `RETRIEVAL_K` = 4 are
considered, and however many of those *fit the 500-token share* are sent — in practice 3, since the
mean chunk is 89 tokens.

Two properties make this a real bound rather than a nominal one:

1. **Every section is measured with the same counter the model bills with.** `tokens.py` is
   byte-identical in the concierge and in the mock LLM, and a test asserts it. The number the agent
   enforces is the number it is charged for. A budget measured with a different ruler than the
   biller's is not a budget.
2. **Overflow drops whole items in a fixed priority order** — retrieval first (the answer is made of
   the facts; retrieval is the least load-bearing thing in the prompt), then facts from the end.
   Nothing is truncated mid-sentence, because **half a sentence of evidence is worse than none**:
   the model composes around a fragment as though it were complete, and produces a confident wrong
   answer. Dropping it whole produces a correct, shorter one.

A tighter cap (`TOOL_MESSAGE_TOKEN_CAP` = 200) applies to tool results inside the *planner*
conversation, because those persist in the message list for every later step — they are charged
once per remaining step, not once.

**Measured, from a real job:**

```
prompt 650 tokens of a 1600 budget (+300 reserved for the reply)
sections: {facts: 176, system: 70, question: 14, retrieval: 377}
retrieval: k=4 of 20 scored, 4 included, 0 dropped
```

**Measured, under deliberate stress** — 40 facts and 40 chunks forced into the same budget:

```
prompt 1198 tokens, 33 chunks dropped, 31 facts dropped   → still within 1600
```

Every job row stores this budget report: sections, what was considered, what was included, what was
dropped, and whether the result was within budget. The accounting is auditable per request, not
asserted once in a README.

One bug worth recording: the retrieval block initially overran its 500-token share, reaching **525**,
because the block header and the per-chunk `[id]` prefixes were not being counted. The budget was
honest about everything except its own formatting.

---

## 6. The end-of-day recap agent

`agent/recap.py` runs the same loop with a fixed question and writes the result to
`concierge_recaps`, primary-keyed on `(skier_id, day_id, resort_id)`.

The write started as `ON CONFLICT DO NOTHING`, which is exactly right for the case it was written
for and silently wrong for one nobody had considered. RabbitMQ redelivers a message when a worker
dies without acking, so the *expected* behaviour of a crash is that the recap job runs twice; the
skier must not end up with two differently-worded recaps for one day. But **a day is not over
because a recap was written about it**. A recap generated at noon kept claiming "26 runs" after the
skier took another thirty, and nothing would ever correct it.

Idempotent must not mean frozen. The fix distinguishes the two cases by evidence rather than by a
flag the caller passes:

```sql
ON CONFLICT (skier_id, day_id, resort_id) DO UPDATE
  SET recap = EXCLUDED.recap, runs = EXCLUDED.runs, ...
  WHERE EXCLUDED.runs > concierge_recaps.runs
```

A redelivery re-reads the same day, compares equal, and writes nothing — the idempotency is intact.
A genuinely later run sees more runs and refreshes. An out-of-order *older* reading is also ignored,
which matters because out-of-order delivery is normal, not exceptional.

The cheap read-before-run layer needed the same treatment: it returned the stored recap
unconditionally. It now checks freshness first with **one tool call — no model, no tokens, a few
milliseconds** — against the ~4 s and five model calls that regenerating costs. The same function
guards the API's synchronous fast path, so the two cannot disagree. It **fails fresh**: if the
stats service is unreachable the stored recap is served, because regenerating would need the very
service that is down, and the alternative to a slightly stale recap would be a degraded one
produced expensively during an incident.

Verified against real Postgres (`scripts/evidence.py recap`): insert → unchanged on redelivery →
**refreshed** when the day grew → unchanged again for a late smaller reading.


---

> **§7 (the resilience layer) is not in this document.** Timeouts, retries and the circuit
> breaker are Ishan's deliverable; the section was moved to `part-b-resilience.md` unchanged.
> Later sections keep their original numbers so existing cross-references still resolve.

## 8. Capacity and overload control

### 8.1 Finding the cliff

`scripts/saturation.py` submits at a fixed open-loop rate and samples queue depth. The measured
service rate was **~1.9 jobs/s per worker**, so saturation sits just under 2/s. Above it:

| Rate | Queue depth | p50 | Drain |
|---|---|---|---|
| 1/s | 0.0 | 3,944 ms | 2.0 s |
| 2/s | 1.2 | 4,592 ms | 4.1 s |
| 3/s | 19.5 | 13,605 ms | 23.2 s |
| 4/s | 40.1 | 23,879 ms | 43.5 s |
| 6/s | 80.9 | 42,849 ms | 82.0 s |

646 jobs, **0 failed, 0 degraded**. The failure was linear, not a cliff — no thrashing, no cascade,
nothing touching the ingest path.

That is a *stable* failure, but it is still a bad one, and the defect is **admission control, not
stability**. At 6/s the system accepted every request and answered some after 84 seconds, spending
five model calls each on answers nobody would still be waiting for — and it would have gone on
accepting until 20,000 jobs were queued, about three hours of backlog.

### 8.2 Four mechanisms

| Mechanism | Trigger | Effect |
|---|---|---|
| **Shed at the door** (`api.py`) | oldest queued job has waited > 15 s | 503 + `Retry-After` |
| **Don't pay for stale work** (`worker.py`) | job waited > 45 s | skip the model; answer from tool results, ~25 ms, 0 tokens |
| **Degrade quality, not correctness** (`worker.py`) | queue depth > 20 | plan deterministically: 5 model calls → 1 |
| **…before the depth is there to see** (`worker.pressure`) | arrivals > completions over a 10 s window | the same cheap plan, engaged while the queue is still short |

**The invariant across all four: the saving comes out of the planning, never the evidence.** Both
cheap paths still call all three tools. Two tests assert exactly that, including that the real
vertical figure survives into the answer.

Shedding decides on **waiting time, not queue depth** — a depth of 40 is comfortable with twenty
workers and hopeless with one, while "the oldest job has waited twenty seconds" means the same thing
in both, and needs no retuning when workers are added or the model slows down. It also **fails
open**: if the probe itself errors, we accept. Refusing traffic because a health check broke is
worse than the overload it was guarding against.

### 8.3 The same test again

| Rate | Queue depth | p50 | Drain |
|---|---|---|---|
| 1/s | 0.0 → 0.0 | 3,944 → 3,981 ms | 2.0 → 2.0 s |
| 2/s | 1.2 → 1.1 | 4,592 → 4,726 ms | 4.1 → 4.1 s |
| 3/s | 19.5 → **12.7** | 13,605 → **8,154 ms** | 23.2 → **10.1 s** |
| 4/s | 40.1 → **16.2** | 23,879 → **6,526 ms** | 43.5 → **11.1 s** |
| 6/s | 80.9 → **20.7** | 42,849 → **5,338 ms** | 82.0 → **10.1 s** |

At 3× capacity: **p50 improved 8×**, depth 4×, drain 8×. Cost fell **$8.52 → $6.14** per 1K.
**Zero** degraded answers — every one still composed by the model. Below capacity nothing changed,
which is the point: the machinery is invisible until it is needed.

### 8.4 Three findings from that run, and what later changed two of them

**It became a feedback loop.** Queue depth *within* the 6/s phase went 20.2 → 21.3. Flat. Depth
rises to the threshold, the cheap planner engages, throughput jumps ~5×, depth stops climbing. The
system settles at its own setpoint instead of growing unbounded. I did not design a controller; one
fell out of putting a threshold on a queue.

**Higher load gave better latency.** p50 at 6/s (5,338 ms) beats 4/s (6,526 ms), because at 6/s the
threshold is crossed sooner and more of the phase runs in cheap mode. That inversion is a genuine
property of *reactive* adaptation and an honest weakness: jobs arriving before the threshold is
crossed pay full price.

> **Since fixed.** The predictive trigger (§8.2, last row) compares arrivals with completions
> instead of waiting for depth. Under a forced overload it engaged **121 times out of 121 while the
> queue was still shallow** — meaning depth never got to be the trigger at all. The latency
> inversion was a symptom of acting late, and acting early removes it.

**Only the cheapest mechanism ever fired.** Of 645 jobs, 286 (44%) used the adaptive planner.
`staleSkippedModel` and `shedAtAdmission` were both **0** — no job ever waited 45 s, and no arrival
ever found a 15-second-old job at the head of the queue. The gentlest intervention absorbed the
entire overload. The blunter two remain worth having for a different failure: if the *model* goes
down, every call burns its full 6-second timeout and no amount of planner adaptation helps.

> **Since demonstrated.** "Never fired" is not the same as "works", and reporting an unexercised
> mechanism as a feature was the weakest claim in this report. `scripts/evidence.py shed` tightens
> the thresholds to where a 30-second run reaches them: **78 of 237 requests refused**, every
> refusal carrying `Retry-After`, counters moving as quoted. The mechanism is now observed rather
> than assumed — and the default thresholds remain slack on purpose, because a shed request is a
> failure from the skier's point of view and should be the last resort, not the first.

One number needs a caveat: the post-fix run reports service rate as **0.74–3.26 jobs/s**, a much
wider band than the flat 1.9 before. That is not instability — service rate is now *load-dependent*,
because cheap planning is roughly 5× faster than full planning.

---

### 8.5 Scaling the worker pool

Everything above was measured on **one** worker, so "scale out by adding workers" was an assertion.
Measured, at three (`docker compose up -d --scale concierge-worker=3`):

| Rate | 1 worker: depth / p50 / drain | 3 workers: depth / p50 / drain |
|---|---|---|
| 1/s | 0.0 / 3,981 ms / 2.0 s | 0.0 / 3,879 ms / 2.0 s |
| 2/s | 1.1 / 4,726 ms / 4.1 s | 0.0 / 1,198 ms / 2.0 s |
| 3/s | 12.7 / 8,154 ms / 10.1 s | 0.0 / 1,154 ms / 2.0 s |
| 4/s | 16.2 / 6,526 ms / 11.1 s | 0.0 / 3,408 ms / 3.0 s |
| 6/s | 20.7 / 5,338 ms / 10.1 s | **0.0 / 1,034 ms / 1.0 s** |

Pushing further to find the new ceiling:

| Rate | 9/s | 12/s | 15/s | 18/s |
|---|---|---|---|---|
| depth | 2.8 | 8.0 | 10.1 | 27.1 |
| p50 | 2,162 ms | 2,440 ms | 1,921 ms | 3,038 ms |
| drain | 3.1 s | 4.1 s | 1.0 s | 3.1 s |

**The saturation point moved from just under 2/s to about 15/s** — roughly 7× for 3× the workers.
That is better than linear, and not because of anything clever in the thread model: three workers
keep the queue shallow enough that *each individual job* is more likely to be planned cheaply, so
adding capacity and reducing per-job cost compound. 0 failed jobs at every rate, and p50 never
exceeded 3.1 s even at nine times the single-worker capacity.

The honest caveat is the same one as §8.4: the measured service rate is reported as a wide band
(3.93–32.92 jobs/s) because it is now load-dependent by design.

## 9. Limitations: what was found, fixed, and what remains

An earlier draft of this report listed eight limitations. Of the seven that fall in the parts
reported here, four have since been closed with code and evidence, one reversed the finding it
was attached to, and two remain. The eighth — the circuit breaker being per-process — belongs to
the resilience layer and is reported with it in `part-b-resilience.md`. Both lists are here, because
which ones were fixable — and what fixing them revealed — is itself part of the result.

### Closed

| # | Limitation | What it took | Evidence |
|---|---|---|---|
| 1 | Overload trigger was reactive; depth is a lagging signal | arrival-vs-service rate comparison (`worker.pressure`) | **121 of 121** engagements fired while the queue was still shallow |
| 2 | Shedding and stale-skip never observed firing | `scripts/evidence.py shed` with tightened thresholds | **78 real 503s**, every one carrying `Retry-After` |
| 3 | Vector store "didn't pay off" | 19 → 63 labelled queries | **conclusion reversed**; hybrid is now the default (§3) |
| 7 | A recap was frozen once written | conditional upsert on strictly-greater run count | insert → unchanged → refreshed → unchanged, on real Postgres |
| 8 | Service rate measured on one worker only | scaled the pool to 3 | ceiling moved **~2/s → ~15/s** (§8.5) |

Number 1 deserves the detail. The old trigger watched queue depth, which cannot help the jobs that
built the backlog — hence p50 at 4/s measuring *worse* than at 6/s. The new one compares arrivals
with completions over a sliding window, so it fires while the queue is still short. Under a forced
overload, `predictedPressure` and `adaptivePlanner` came back **equal at 121**: every single
engagement happened before depth would have triggered at all. The lagging signal is still there as
a backstop; it simply never gets there first any more.

One measurement is worth flagging because it reads backwards. Under the slow-tail load profile the
median *fell*, 4,082 ms → 525 ms, which looks like the degraded system outperforming the healthy
one. It is the opposite: the distribution splits, and three in five answers return in under a
second only because the model was never called and the answer was templated from the tool results
already gathered. A p50 quoted on its own from that run argues for a conclusion the data does not
support — which is why those percentiles are reported over answered requests and next to the
degraded count, never alone.

### Remaining

**The LLM is a mock.** I cannot buy a real model for this, so the measurements stand as they are.
What *was* closed is the weaker version of the complaint — that the client might only speak the
mock's dialect. Three contract tests (`tests/test_llm_contract.py`) pin the request to the OpenAI
chat-completions shape: path, `Authorization: Bearer`, the `model`/`messages`/`max_tokens`/`tools`/
`tool_choice` body, and the `choices[0].message` plus `usage` fields read back, including
429 + `Retry-After`. Pointing at a real provider is `LLM_BASE_URL` and `LLM_API_KEY`, with no code
change. So: the measurements used a mock; the implementation is not mock-specific.

**The retrieval evaluation is self-labelled.** 63 queries, written by the person who read the
corpus. Good enough to reverse a ranking (§3); not an unbiased estimate of absolute accuracy.

### Still true, and by choice

The predictive trigger uses a sliding window over `concierge_jobs`, so it reacts in about a second
rather than instantly, and a burst shorter than the window is absorbed without it engaging — which
is the intended behaviour, not a gap. Shedding still fails open: if the probe errors, we accept.
Refusing traffic because a health check broke remains worse than the overload it guards against.

## 10. How to verify every claim

```bash
cd deployment/local && docker compose up -d      # ports 55432 / 55672 / 18080 / 8090 / 8091 / 9000
cd concierge
python -m pytest -q                              # 83 tests
python scripts/verify.py                         # all five deliverables, end to end, live stack
python scripts/compare_retrieval.py              # §3 retrieval table, 63 queries
python scripts/degrade.py                        # degradation under injected faults
python scripts/saturation.py                     # §8 capacity table
```

The three mechanisms that the normal settings rarely reach have their own script, because asserting
them was not the same as showing them:

```bash
python scripts/evidence.py recap                 # §6 conditional upsert, against real Postgres
docker compose -f docker-compose.yml -f overload.yml up -d
python scripts/evidence.py shed                  # §8 a real 503 + Retry-After
docker compose up -d                             # back to the defaults
```

Scaling for §8.5:

```bash
docker compose up -d --scale concierge-worker=3
python scripts/saturation.py --rates 6,9,12,15,18
```

`verify.py` checks each deliverable against the running stack and prints PASS/FAIL per claim —
that the loop planned and bounded itself, that both services were called as tools, that retrieval
happened inside the loop, that the answer is grounded in tool results, that submission did not
block, that the prompt fitted its budget and reported its own drops, and that the recap is
idempotent. **All 30 checks pass** as of the final commit.

### Where the code lives

| | |
|---|---|
| `concierge/skitrak_concierge/agent/` | loop, context assembly, facts, prompts, fallback, recap |
| `concierge/skitrak_concierge/retrieval/` | BM25, vector store, corpus |
| `concierge/skitrak_concierge/tools/` | tool base + SkiTrak wrappers |
| `concierge/skitrak_concierge/` | api, worker, store, jobqueue, resilience, llm, metrics, config |
| `concierge/tests/` | 83 tests |
| `concierge/scripts/` | verify, evidence, degrade, saturation, compare_retrieval, demo, build_corpus, seed_db |
| `server-v3/src/main/java/ResortServlet.java` | the leaderboard endpoint |
| `tools/mock-llm/` | the controllable LLM |
| `concierge/README.md` | 522 lines of design notes behind this summary |
