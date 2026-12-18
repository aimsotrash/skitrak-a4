# AI Usage (Part B: agent core, retrieval, and the load-test harness)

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
