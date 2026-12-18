# AI Usage:(Part B, async pipeline)

## Where I used it

- **Turning my test ideas into commands.** For few tests I described what I wanted to check, in simple words: "what happens to a job if the worker dies in the middle?", "what if RabbitMQ is down when someone asks a question?". The assistant turned each one into the exact Docker, curl and SQL commands. I ran every command myself, read the output and decided whether the test passed.
- **Writing a piece of code: the publish error handling in `api.py`.** When RabbitMQ was down, the code only caught a "queue full" error, so every other error crashed the request with a 500. I
  asked how to catch all of them. The assistant suggested to change `except jobqueue.QueueFull` to
  `except Exception`, so any publish error now marks the job `failed` and returns a 503 with
  `Retry-After`. After implementing the change, rebuilt, and stopped RabbitMQ again to check that the 500
  became a 503.
- **Graph scripts.** I explained the graph I needed (queue depth over time, healthy vs degraded),
  and the assistant wrote the sampler and plot scripts. I ran them on my own local runs.
- **Took help to get docker commands for testing**

## Suggestions I accepted

1. **Catch every publish error, not only "queue full".** When I stopped RabbitMQ, the API returned 500 and left a job stuck as `queued`. After that, the API refused every request. The fix marks
   the job `failed` and returns a clean 503. I accepted it because re-running the same test showed
   a 503, and the API kept working.
2. **Wait before retrying a failed job.** With the database down, the worker retried the same jobs with no pause (402 times in under 2 minutes). In jobqueue.py, when a job fails, the worker now waits before giving it back (0.5 s doubling up to 10 s, with random jitter) instead of requeueing it instantly. Retries dropped from 402 in 2 minutes to about 50 a minute, and all jobs still finished when the database returned.

## Suggestions I rejected or had to correct.

1. **I went against its advice to skip a fix.** The live result stream (SSE) pushes the answer to the client, but inside the API it checked the database "is the job done yet?" every 0.25 s. The assistant said this was low priority and suggested
   leaving it as "future work". I decided to fix it anyway, because with many users streaming at
   once those reads could use up the API's 8 database connections and slow down new questions. We
   changed the check to slow down over time (0.25 s up to 1 s), and I measured it: one stream went from about
   23 database reads to 9, with no visible extra wait for the answer.

2. **I reasoned through the cache design myself** instead of taking the "more correct" default. The assistant initially suggested backing the answer cache with Redis so it would be shared across API replicas. I pushed back because we only run a single concierge-api container for this assignment, a shared cache solves a problem for large scale. Instead in API I kept the simpler per-process, in-memory cache, filled from Postgres when it serves a finished answer, so the same question again is answered in about 13 ms with no AI call. This becomes simple and easy then considering Redis cache for small scale.

## Chat transcript link:

https://claude.ai/share/d5aa16df-0fb8-4a2b-a1b0-3781cb19bcad
