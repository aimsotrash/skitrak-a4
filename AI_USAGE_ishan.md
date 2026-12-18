# AI usage: Ishan Chaudhary (Part B: resilience layer and final EC2 runs)

**Tool:** Claude (claude.ai). **Chat:** https://claude.ai/share/52fec28e-a0b0-44c5-9ce3-df840bf7b047

I own the resilience layer: the timeout, retry and deadline rules, the circuit breaker and its
settings, and the final EC2 concierge runs. I used Claude as a pair programmer to review code with me,
draft changes and scripts, and draft report text. Every change was reproduced or measured before it
went in, and every number in my section was checked against the run files.

## Where I used it

- **Code review and changes.** Walking through `resilience.py` and `llm.py`, then drafting the
  deadline rule, the breaker fixes, the failure-rate policy and the breaker counters. I reproduced each
  problem first (a 3 s call taking 7.1 s; a breaker jammed after a 4xx probe), reviewed each change and
  ran the tests after every step (82 to 104).
- **Experiments and tooling.** The breaker simulation, the latency probe, a remote version of the team's
  run script (JMeter on my laptop, stack on EC2), a summary script and the breaker figures.
- **Writing.** A first draft of my report section from my results; I set the structure and checked
  every number.

## Suggestions I accepted

1. **One deadline per job.** Every attempt and every retry wait must fit in the job's remaining time.
   Accepted after reproducing retries ignoring the deadline: a 3 s budget took 7.1 s, and 3.3 s after
   the change.
2. **Choose the timeout from measurement.** Before accepting 2.5 s with 3 tries I questioned it: why not
   6.5 s, and is a retry of the same question really faster? The probe and an A/B run through the whole
   pipeline settled it: 95.0 % vs 82.8 % full answers, p95 7.2 s vs 12.7 s.

## Suggestions I rejected or changed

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

## What the AI got wrong

- **Outage timings in the report draft.** It wrote that the breaker probed every 5 s and closed 6 s
  after recovery. The breaker logs showed a probe about every 8 s (5 s open plus the failed probe's
  2.5 s timeout) and closing about 7 s after recovery. Corrected before submission.
- **Overconfident estimates.** It predicted the breaker would open about 3 s into an outage; on EC2 it
  took 7 s, because each failure is only known after its 2.5 s timeout.
- **A git command that staged hundreds of generated JMeter report files.** I caught it in `git status`
  before committing.

## Takeaway

It saved time on scripts, commands and drafts. The decisions held up because each one was measured, and
its mistakes were caught by checking numbers against the raw run files.
