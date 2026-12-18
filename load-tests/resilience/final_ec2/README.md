# Final concierge runs on EC2

Stack on one EC2 m5.large in us-west-2 (current `main`: 2.5 s model timeout with 3 tries, failure-rate
breaker); JMeter on a laptop, as the course requires. Course mock LLM, answer cache off, JMeter at 3 jobs/s
(180/min) for 240 s per run, one concierge worker unless noted. Driven with
`load-tests/jmeter/run-concierge-remote.sh` (the team's run script, with the mock's profile switch sent to
EC2 over SSH). `SUMMARY.txt` has every figure below, recomputed by `load-tests/jmeter/summarize_run.py`.

| Run | Folder | Full answers | p50 / p95 / p99 | Breaker trips | Queue after 30 s | Cost / 1K |
|---|---|---|---|---|---|---|
| Healthy | `three_profiles/healthy` | 797 / 797 (100%) | 1.6 / 2.2 / 2.7 s | 0 | avg 0.1 | $1.84 |
| Tail, 40% at 15 s | `three_profiles/tail` | 723 / 766 (94.4%) | 9.5 / 18.4 / 21.5 s | 0 | avg 21.5 (plateau) | $1.73 |
| Rate limited, 30% | `three_profiles/ratelimit` | 772 / 794 (97.2%) | 2.2 / 5.3 / 6.5 s | 0 | avg 1.4 | $1.78 |
| Tail, original breaker rule | `tail_old_breaker` | 436 / 781 (55.8%) | 4.8 / 11.7 / 14.6 s | 9 | avg 10.2 | $1.03 |
| Outage, then recovery | `outage_recovery` | 369 / 790 (fallback during the outage) | 1.1 / 2.7 / 6.6 s | 15 | avg 0.1 | $0.85 |
| Tail, 2 workers | `tail_2workers` | 730 / 779 (93.7%) | 1.7 / 8.3 / 9.8 s | 0 | avg 0.2 | $1.70 |

- Submissions: healthy 797 accepted; tail 780 accepted and 7 shed at admission (503) by the overload
  control; rate limited 794 accepted. No job failed in any run.
- Tail with one worker: all 8 worker slots stayed busy, so jobs queued (longest wait 16.6 s) on a stable
  plateau. A second worker removes the queueing with the same full-answer rate.
- Outage: the model hung on every call from the start of the load and was restored 112 s in. The breaker
  opened 7 s after the load started, sent one probe after each 5 s open period, and closed on the first
  probe after recovery, about 7 s later.
- The first ~15 s of every queue trace is JMeter's ramp-up burst.

Breaker state sampled every second: `breaker_three_profiles.csv`, `breaker_tail_old_policy.csv`,
`breaker_outage.csv`, `breaker_tail_2workers.csv`, each with a `.transitions.json` of state changes. The
2-worker run's transitions file also holds one worker's stored history from the outage run (same worker);
that run itself had no trips.
