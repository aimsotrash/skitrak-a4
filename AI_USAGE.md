# AI Usage Reflection: CS6650 Assignment 4 (SkiTrak)

Each member wrote up their own component: where AI was used, suggestions accepted and rejected, and what the AI got wrong. The same statements are in Appendix B of the final report (`report/final/CS6650_A4_SkiTrak_Group.pdf`).

| Member | Part | Section |
|---|---|---|
| Nikhil Pawar | Part A: baseline, optimizations, JMeter; combined run | [below](#nikhil-pawar-part-a) |
| Preethi Gajawada | Part B: agent, tools, retrieval, cost model | [below](#preethi-gajawada-part-b-agent) |
| Prakshi Agrawal | Part B: async pipeline | [below](#prakshi-agrawal-part-b-async-pipeline) |
| Ishan Chaudhary | Part B: resilience | [below](#ishan-chaudhary-part-b-resilience) |


---

## Nikhil Pawar (Part A)

_Source: `AI_USAGE_nikhil.md`_


**Tool:** Claude Code (Claude Opus/Sonnet) in VS Code, plus Gemini for the blind baseline audit.
**Transcript:** [`transcripts/nikhil-part-a.md`](../../transcripts/nikhil-part-a.md) (my messages and the assistant's
replies; tool output removed; emails, IPs and AWS ids scrubbed).

### What I used it for
- **Baseline selection:** a Claude reviewer scored the four anonymized A3 documents; Gemini ranked them blind and then
  audited that review for bias (see `baseline-selection.pdf`).
- **JMeter:** I wrote a first `skitrak.jmx`; the AI found the mistakes and turned it into the full plan and `run.sh`.
- **Deploying and running tests:** it rebuilt the 7-host fleet from the A3 scripts, ran the JMeter runs with host and DB
  monitors, and condensed the results (`summarize.py`, `plots.py`).
- **Code review:** I added the Caffeine cache from a web example and asked it to check my changes.
- **Report:** it drafted this report from the results; I chose the framing and checked the numbers.

### Suggestions I accepted
1. **Run before and after at a fixed rate and compare DB CPU and transactions/s, not only latency.** At the graded
   333/s every host is under 5% CPU, so latency could not show any change. The fixed 10K/s runs showed the cache halving
   DB work.
2. **Add a skewed 80/20 read option, but report uniform results as well.** With uniform reads over 100K skiers the cache
   hit rate is about 1–7%, which would hide the effect; reporting both keeps the comparison honest.
3. **Fixes to my code:** the Caffeine `<dependency>` was outside `<dependencies>` in the pom, so the build failed, and
   my `counters()` was an empty TODO, so `/metrics` had no hit rate.
4. **A strict self-grade before submitting.** The AI pointed out that the cache gain was shown only with skewed reads,
   and that the report had no per-host resource graphs. I added uniform uncapped runs (no cache, cache, no cache again,
   so the gain is measured against drift: +19%, DB CPU 91–100% to 60%), a CPU-per-host plot and the JMeter dashboard tables.

### Suggestions I rejected or changed
1. **Redis plus new indexes as the first plan.** I chose Caffeine (no spare instances in the Learner Lab, and a
   per-server cache is enough) and a short TTL instead of invalidating on every consumer commit.
2. **Pool 64 as the default.** The AI's config shipped `DB_POOL_SIZE=64`; the runs showed 64 gives the highest DB CPU
   for the same work, so I kept 32.
3. **A third, DB-side optimization (read replica or a favourite-lift rollup).** With the deadline on Friday I kept
   two optimizations and put the time into the report.

### What the AI got wrong (and I had to catch or reason through)
- **My own idea was wrong first:** I proposed a `skier_lift` count table. The AI pointed out that my A3 had already
  benchmarked exactly that and it cut writes from 146K to 28K swipes/s, while the favourite-lift query was already an
  index-only scan.
- **It blamed my laptop for the low uncapped throughput** (claimed home bandwidth). I measured 900 Mbps and an idle
  CPU, which made it look at the ALB metrics and find time queueing inside the servers instead.
- **It reported a "10K/s" comparison that was not rate-limited.** The JMeter timer mode it chose does not throttle
  above about 1K/s; the first pool results (18.3K → 23.4K) came from accidentally uncapped runs. When I asked whether
  those runs were set up like the others, the clean repeat showed pool 8 at 20.0K and pool 32 at 18.4K, so I dropped
  the 23.4K claim. The pool result is reported as "no gain, the DB is the bottleneck".
- **Shell slips:** several commands broke because it assumed bash word-splitting in zsh (one run went out capped
  under a wrong name); it noticed and reran them.

### Takeaway
The AI was fast at the mechanical work (deploys, JMeter, parsing GBs of results) but twice reached a confident
conclusion from a bad measurement. Asking "was this set up the same as the others?" and "why did p99 move when p50
didn't?" is what caught them.

---

## Preethi Gajawada (Part B, agent)

> Both sessions are in the repository in full — my messages and the assistant's replies, tool
> calls omitted:
> [`transcripts/preethi-part-b-build.md`](transcripts/preethi-part-b-build.md) (5–8 December,
> building the agent) and
> [`transcripts/preethi-part-b-load.md`](transcripts/preethi-part-b-load.md) (16–18 December,
> the load campaigns, the cost model and the reports).

### Where I used it

- **The agent core itself** — the tool wrappers, the BM25 index and the vector store, the agent
  loop, the context budget, the recap agent, the job store and overload control. I gave the
  assistant the assignment and my slice of it and had it write the code, but I did not take
  design decisions on its say-so: at each one I asked for the tradeoffs first and then chose
  ("tell me tradeoffs of each choice"), which is how RabbitMQ over Kafka, the retrieval design
  and the loop's bounds were settled. I also refused to move on until I could explain the thing
  myself — I made it tell me what an agent is *for* before accepting any of it, walk me through
  one real request end to end, and justify whether an agent being slower than a normal request
  path was acceptable and whether the assignment required measuring that. The code is largely the
  assistant's; the architecture calls and the standard of evidence are mine.

- **Closing the limitations rather than listing them.** When I asked what the limitations were, I
  did not accept the list as an answer — I told it to fix all of them. Six of eight were then
  closed with code and measured evidence, and one of those reversed the finding it was attached
  to: the vector store had been written off as not paying for itself on 19 labelled queries, and
  on 63 it became the default.

- **Reviewing a teammate's pull request.** I asked for a review of the async pipeline PR rather
  than reading 825 lines myself. It produced eleven findings; I read each one against the code
  before deciding what to pass on, and I sent them as chat messages rather than posting them to
  the PR, so the wording stayed mine.

- **Building the concierge JMeter plan.** I described what had to be measured — end to end, not
  the 202 — and the assistant wrote `concierge.jmx`, `run-concierge.sh` and
  `report/sources/plot_jmeter_latency.py`. I had it install JMeter and start Docker so the plan could
  actually be run, which is where the bugs below surfaced.

- **Working out what the course's `mock_llm.py` would do to us.** I gave it the file and asked
  whether our numbers were still valid. It read the source and predicted the behaviour; I had it
  verify every prediction against the running file rather than take the reading on trust.

- **The load campaigns and the cost model.** Six campaigns in all, against both mocks. The prose
  and the framing of those report sections are the assistant's draft; every number in them is
  from a run I had it execute and commit, with the metric snapshots kept beside the figures so
  each one can be traced back.

### Suggestions I accepted

1. **Treat "the planner asked for no tool" differently on the first turn.** Against the course's
   mock, which never returns a tool call, our loop read the empty list as "the planner has enough"
   and composed an answer from no evidence — zero tools, zero retrieval, on every job. The
   assistant proposed falling through to the deterministic planner when nothing has been gathered
   yet. I accepted it because the argument holds regardless of which mock is in use: answering a
   skier from no evidence is never right. Verified after the change — `verify.py` went from
   failing its four tool-dependent checks to passing 28 of 30 against the course mock, and the two
   that still fail are that mock's canned answer text, not the agent.

2. **Run the course's mock as a second service rather than replacing ours.** Our mock templates
   its answers from the real tool results, so it is what the grounded-answer evidence depends on;
   the course's is what the graded numbers may have to come from. I accepted keeping both — ours
   on 9000, the course's on 9001 — because it costs one compose override and means neither set of
   evidence has to be thrown away.

3. **Make the runner refuse to start in the wrong configuration.** A course-mock run needs the
   deterministic planner; started from the base compose file it would produce a complete-looking
   set of numbers in which no tool was ever called. The runner now checks the planner the API
   reports and exits rather than measure that. I accepted it because that failure is silent, and a
   silent wrong number is worse than no number.

### Suggestions I rejected or had to correct

1. **I would not let it keep an experiment I had not asked for.** Kafka was offered as an
   alternative to RabbitMQ early on; I chose RabbitMQ and explicitly parked Kafka as a
   non-priority, so it stayed out of the deliverable rather than becoming unbudgeted work.

2. **Its own JMeter plan was wrong, and only running it showed that.** The assistant committed the
   plan with a note saying to smoke-test it before trusting a long run. When I had it do that, the
   first run reported p50 525 ms with every job marked TIMEOUT, while the workers were visibly
   completing jobs and billing for them. The cause was in its own code: the request-building
   pre-processor was attached to the transaction rather than to the submit sampler, so JMeter
   re-ran it before every poll and blanked the job id. After the fix, p50 3,064 ms and 54 of 54
   successful. A second bug in the same file would have failed silently — a missing sampler script
   that produced no queue data without stopping the run.

3. **It measured an empty database for three campaigns and did not notice.** The JMeter plan drew
   skier ids from 100,000 against a database holding 2,000, over 10 resorts and 60 days against 3
   resorts and 1 day, so roughly one request in ten thousand touched real data and the rest took a
   correct but much shorter no-data path. It surfaced only when a cost measurement disagreed with
   itself. Re-run properly, cost per answer was 35% higher; latency barely moved, which is why
   three campaigns passed without looking wrong. The plan's population defaults are now pinned to
   what the seeder creates.

4. **I did not accept its reading of the spec.** A teammate said the course requires its own
   `mock_llm.py` for the graded numbers. I asked the assistant to confirm; instead of agreeing it
   separated the two halves — our mock is definitely ours, but nothing in the repo or the file
   itself says the spec mandates it — and told me that part was still unverified. I passed that on
   as an open question to the group rather than as a fact.

5. **Its estimates were repeatedly worse than measurement, in both directions.** It predicted the
   course mock would be 3–4× faster per job (about 2× at first measurement); it modelled the
   answer cache as scaling cost by (1−h), which is exact at a 12% hit rate and short by 36% at
   89%, because the load the cache removes is the load the adaptive planner needs; and it expected
   the cost gap between the mocks to narrow on real data when it widened. Each time the run
   settled it, which is why the report quotes measured numbers and flags the ones that are still
   projections.

6. **I kept my report mine.** I rejected a combined write-up and had it produce `report_preethi`
   covering only my own work, and told it not to touch Nikhil's existing `report.pdf` while doing
   so. When the resilience layer became Ishan's deliverable I had that section removed from my
   report rather than left in as something I could be read as claiming.

### Takeaway

It wrote the code faster than I would have, and was wrong about its own measurements three times
in ways that still looked right: an empty database behind three campaigns, a cache model short by
a third at a high hit rate, and two predictions the runs reversed. None of those were caught by
reading — all of them by running it and asking why two numbers disagreed with each other. Asking
for the tradeoffs before each decision, instead of the recommendation, is what kept the design
mine rather than its.



## Prakshi Agrawal (Part B, async pipeline)

_Source: `AI_USAGE_prakshi.md`_


### Where I used it

- **Turning my test ideas into commands.** For few tests I described what I wanted to check, in simple words: "what happens to a job if the worker dies in the middle?", "what if RabbitMQ is down when someone asks a question?". The assistant turned each one into the exact Docker, curl and SQL commands. I ran every command myself, read the output and decided whether the test passed.
- **Writing a piece of code: the publish error handling in `api.py`.** When RabbitMQ was down, the code only caught a "queue full" error, so every other error crashed the request with a 500. I
  asked how to catch all of them. The assistant suggested to change `except jobqueue.QueueFull` to
  `except Exception`, so any publish error now marks the job `failed` and returns a 503 with
  `Retry-After`. After implementing the change, rebuilt, and stopped RabbitMQ again to check that the 500
  became a 503.
- **Graph scripts.** I explained the graph I needed (queue depth over time, healthy vs degraded),
  and the assistant wrote the sampler and plot scripts. I ran them on my own local runs.
- **Took help to get docker commands for testing**

### Suggestions I accepted

1. **Catch every publish error, not only "queue full".** When I stopped RabbitMQ, the API returned 500 and left a job stuck as `queued`. After that, the API refused every request. The fix marks
   the job `failed` and returns a clean 503. I accepted it because re-running the same test showed
   a 503, and the API kept working.
2. **Wait before retrying a failed job.** With the database down, the worker retried the same jobs with no pause (402 times in under 2 minutes). In jobqueue.py, when a job fails, the worker now waits before giving it back (0.5 s doubling up to 10 s, with random jitter) instead of requeueing it instantly. Retries dropped from 402 in 2 minutes to about 50 a minute, and all jobs still finished when the database returned.

### Suggestions I rejected or had to correct.

1. **I went against its advice to skip a fix.** The live result stream (SSE) pushes the answer to the client, but inside the API it checked the database "is the job done yet?" every 0.25 s. The assistant said this was low priority and suggested
   leaving it as "future work". I decided to fix it anyway, because with many users streaming at
   once those reads could use up the API's 8 database connections and slow down new questions. We
   changed the check to slow down over time (0.25 s up to 1 s), and I measured it: one stream went from about
   23 database reads to 9, with no visible extra wait for the answer.

2. **I reasoned through the cache design myself** instead of taking the "more correct" default. The assistant initially suggested backing the answer cache with Redis so it would be shared across API replicas. I pushed back because we only run a single concierge-api container for this assignment, a shared cache solves a problem for large scale. Instead in API I kept the simpler per-process, in-memory cache, filled from Postgres when it serves a finished answer, so the same question again is answered in about 13 ms with no AI call. This becomes simple and easy then considering Redis cache for small scale.

### Chat transcript link:

https://claude.ai/share/d5aa16df-0fb8-4a2b-a1b0-3781cb19bcad

---

## Ishan Chaudhary (Part B, resilience)

_Source: `AI_USAGE_ishan.md`_


**Tool:** Claude (claude.ai). **Chat:** https://claude.ai/share/52fec28e-a0b0-44c5-9ce3-df840bf7b047

I own the resilience layer: the timeout, retry and deadline rules, the circuit breaker and its
settings, and the final EC2 concierge runs. I used Claude as a pair programmer to review code with me,
draft changes and scripts, and draft report text. Every change was reproduced or measured before it
went in, and every number in my section was checked against the run files.

### Where I used it

- **Code review and changes.** Walking through `resilience.py` and `llm.py`, then drafting the
  deadline rule, the breaker fixes, the failure-rate policy and the breaker counters. I reproduced each
  problem first (a 3 s call taking 7.1 s; a breaker jammed after a 4xx probe), reviewed each change and
  ran the tests after every step (82 to 104).
- **Experiments and tooling.** The breaker simulation, the latency probe, a remote version of the team's
  run script (JMeter on my laptop, stack on EC2), a summary script and the breaker figures.
- **Writing.** A first draft of my report section from my results; I set the structure and checked
  every number.

### Suggestions I accepted

1. **One deadline per job.** Every attempt and every retry wait must fit in the job's remaining time.
   Accepted after reproducing retries ignoring the deadline: a 3 s budget took 7.1 s, and 3.3 s after
   the change.
2. **Choose the timeout from measurement.** Before accepting 2.5 s with 3 tries I questioned it: why not
   6.5 s, and is a retry of the same question really faster? The probe and an A/B run through the whole
   pipeline settled it: 95.0 % vs 82.8 % full answers, p95 7.2 s vs 12.7 s.

### Suggestions I rejected or changed

1. **Breaker threshold: 50 % to 70 %.** A failure-rate breaker at the common 50 % default was the first
   proposal. My simulation showed it was worse than five-in-a-row (10.1 vs 5.1 false trips per 5
   minutes under a 40 % slow tail), because 40 % failures is the normal degraded condition here. I set
   70 % over 10 s with a 10-call minimum: 0.3 false trips, and it still opens in an outage. On EC2 it
   never tripped under the tail, while the old rule tripped 9 times.
2. **One half-open probe, not three.** The first design allowed three. More probes close the breaker
   sooner but send more calls to a model that may still be failing; one is enough to learn that it has
   recovered.
3. **No cached-answer fallback.** Serving a stored answer when the model is down was on the list. I kept
   the template answer from fresh tool results instead, because for "how did I do today" current
   numbers matter more than wording. A stale answer only helps when the tools are down too, so it stays
   future work.

### What the AI got wrong

- **Outage timings in the report draft.** It wrote that the breaker probed every 5 s and closed 6 s
  after recovery. The breaker logs showed a probe about every 8 s (5 s open plus the failed probe's
  2.5 s timeout) and closing about 7 s after recovery. Corrected before submission.
- **Overconfident estimates.** It predicted the breaker would open about 3 s into an outage; on EC2 it
  took 7 s, because each failure is only known after its 2.5 s timeout.
- **A git command that staged hundreds of generated JMeter report files.** I caught it in `git status`
  before committing.

### Takeaway

It saved time on scripts, commands and drafts. The decisions held up because each one was measured, and
its mistakes were caught by checking numbers against the raw run files.
