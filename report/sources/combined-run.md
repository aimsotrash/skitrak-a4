# Combined run: the swipe pipeline while the concierge runs on a degraded LLM

Asked for in Piazza @83: one run with both workloads on the same deployment.

**Setup (EC2, us-west-2, 2026-12-18; `main` @ 18efb96).**
- **Swipe pipeline:** the Part A fleet: an ALB, 2 Tomcat servers, 3 RabbitMQ brokers, the consumer and PostgreSQL 17. Every host is an m8azn.large. The servers run Part A's settings (pool 32, 10 s stats cache). The database was preloaded with 10M swipes.
- **Concierge:** one extra m8azn.large running the `deployment/local` stack (API, 1 worker, job store, RabbitMQ, course mock). Its tools call the same ALB, so stats and leaderboard reads hit the same servers and database as the swipes.
- **Load:** both JMeter plans run from the laptop (Piazza @82).
  - `skitrak.jmx`: 10K requests/s, 70% stats reads and 30% swipe POSTs, 1,000 threads, 5 minutes.
  - `concierge.jmx`: 3 jobs/s for 4 minutes, with skier/resort/day drawn from the preloaded data. The course mock is in the slow-tail profile (`MOCK_LLM_TAIL_RATE=0.4`, `MOCK_LLM_TAIL_LATENCY_MS=15000`).
- **Overlap:** the concierge ran for 3.7 of the 4.5 measured swipe minutes.

| Swipe API (10K/s) | Swipes only (run 2) | Swipes + concierge |
|---|---|---|
| Throughput | 9,915 req/s | 9,910 req/s |
| GET p50 / p95 / p99 | 15 / 20 / 33 ms | 15 / 20 / 32 ms |
| POST p50 / p95 / p99 | 15 / 20 / 33 ms | 15 / 19 / 32 ms |
| Errors | 0 | 0 |
| DB CPU (avg) | 27% | 30% |
| DB transactions/s | 10.5K | 10.5K |

Notes on the table:
- **Run 1 (swipes only)** was the first run after a restart, with cold caches and a cold ALB. It reached 9,815 req/s with p99 122 ms. It is kept in `results/fixed-final-swipes-only` as a measure of run-to-run spread.
- **Cache hit rate** in the combined run was 25.6%.

| Concierge (tail 40% @ 15 s) | |
|---|---|
| Jobs (transactions) | 780 |
| End-to-end p50 / p95 / p99 | 9.3 / 18.7 / 21.8 s |
| Shed at admission (503 + Retry-After) | 16 |
| Degraded answers (no model) | 44 of 746 |
| Failed | 0 |
| Peak queue depth | 56 |
| Cost | $1.92 per 1K answers |

![combined run](part-a/images/combined_run.png)

**Result.** The swipe pipeline is unaffected.
- Throughput, latency and errors match the swipes-only run within noise.
- DB CPU rose 3 points from the concierge's stats and leaderboard reads.
- The concierge's slowness stayed behind its own queue. It shed 16 requests and degraded 44 answers, and failed none.
- The isolation comes from two things:
  - the concierge is a separate process tier, connected only by its job queue;
  - its only touch on SkiTrak is read calls through the ALB, each with its own timeout and breaker.

**Seen during setup.** Postgres restarted once while the stack was being set up. Afterwards the servers' Hikari pools kept handing out dead connections, and stats reads returned 503 "database busy" until Tomcat was restarted. Hikari did not replace them on its own. In production this needs a connection test on borrow or a short `maxLifetime`.

Data:
- `load-tests/jmeter/results/fixed-final-swipes-only{,-2}` and `fixed-final-swipes-with-concierge` (swipes)
- `load-tests/runs/concierge-course-20261217-225850/tail` (concierge)
