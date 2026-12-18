# AI usage: Nikhil (Part A, baseline and optimization)

**Tool:** Claude Code (Claude Opus/Sonnet) in VS Code, plus Gemini for the blind baseline audit.
**Transcript:** [`transcripts/nikhil-part-a.md`](../../transcripts/nikhil-part-a.md) (my messages and the assistant's
replies; tool output removed; emails, IPs and AWS ids scrubbed).

## What I used it for
- **Baseline selection:** a Claude reviewer scored the four anonymized A3 documents; Gemini ranked them blind and then
  audited that review for bias (see `baseline-selection.pdf`).
- **JMeter:** I wrote a first `skitrak.jmx`; the AI found the mistakes and turned it into the full plan and `run.sh`.
- **Deploying and running tests:** it rebuilt the 7-host fleet from the A3 scripts, ran the JMeter runs with host and DB
  monitors, and condensed the results (`summarize.py`, `plots.py`).
- **Code review:** I added the Caffeine cache from a web example and asked it to check my changes.
- **Report:** it drafted this report from the results; I chose the framing and checked the numbers.

## Suggestions I accepted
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

## Suggestions I rejected or changed
1. **Redis plus new indexes as the first plan.** I chose Caffeine (no spare instances in the Learner Lab, and a
   per-server cache is enough) and a short TTL instead of invalidating on every consumer commit.
2. **Pool 64 as the default.** The AI's config shipped `DB_POOL_SIZE=64`; the runs showed 64 gives the highest DB CPU
   for the same work, so I kept 32.
3. **A third, DB-side optimization (read replica or a favourite-lift rollup).** With the deadline on Friday I kept
   two optimizations and put the time into the report.

## What the AI got wrong (and I had to catch or reason through)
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

## Takeaway
The AI was fast at the mechanical work (deploys, JMeter, parsing GBs of results) but twice reached a confident
conclusion from a bad measurement. Asking "was this set up the same as the others?" and "why did p99 move when p50
didn't?" is what caught them.
