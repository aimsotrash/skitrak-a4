# Mock LLM

An OpenAI-shaped inference endpoint whose latency and failure behaviour are set by environment
variables. The concierge points at it instead of a real model so the load runs in the report are
repeatable: the same request mix can be driven against a healthy model and then a degraded one with
nothing changed on the concierge side.

## Run it

```bash
pip install -r requirements.txt
uvicorn app:app --port 9000
```

or `docker compose up mock-llm` from `deployment/local/`.

## API

`POST /v1/chat/completions` takes and returns the OpenAI chat-completions shape, tool calling
included (`tools`, `tool_choice`, `message.tool_calls`, `finish_reason: "tool_calls"`), and reports
`usage.prompt_tokens` / `usage.completion_tokens`. `GET /metrics` reports what the process has
served, including the running token bill. `GET /healthz` is liveness.

Two things it deliberately does not do: it does not generate. The answer is templated from the
`- key: value` lines the concierge puts under `FACTS` in its prompt, so the sentences in a
screenshot are the numbers the SkiTrak tools actually returned. And its planner policy is fixed -
call each offered tool once, then answer - because what is being graded is the wire protocol and
the behaviour under failure, not the quality of the model's choices.

## Knobs

Set as environment variables at startup, or `POST /admin/config` with the same field names to change
one mid-run (no restart, so a degradation run can be flipped while load is flowing).

| Variable | `/admin/config` field | Default | What it does |
|---|---|---|---|
| `MOCK_LLM_BASE_LATENCY_MS` | `base_latency_ms` | 800 | generation time before jitter |
| `MOCK_LLM_LATENCY_JITTER_MS` | `latency_jitter_ms` | 400 | uniform ± jitter |
| `MOCK_LLM_TAIL_RATE` | `tail_rate` | 0.0 | fraction of requests that get the tail latency |
| `MOCK_LLM_TAIL_LATENCY_MS` | `tail_latency_ms` | 15000 | that tail |
| `MOCK_LLM_ERROR_RATE` | `error_rate` | 0.0 | fraction answered 500, after the latency is spent |
| `MOCK_LLM_RATE_LIMIT_RATE` | `rate_limit_rate` | 0.0 | fraction answered 429 + `Retry-After` |
| `MOCK_LLM_RETRY_AFTER_S` | `retry_after_s` | 2 | the `Retry-After` it sends |
| `MOCK_LLM_MAX_CONCURRENCY` | `max_concurrency` | 0 | 0 = unlimited; above it, shed as 429 |
| `MOCK_LLM_PRICE_PROMPT_PER_1K` | `price_prompt_per_1k` | 0.003 | USD, for the cost model |
| `MOCK_LLM_PRICE_COMPLETION_PER_1K` | `price_completion_per_1k` | 0.015 | USD |
| `MOCK_LLM_SEED` | - | unset | fix the RNG for a reproducible run |

The assignment's two degraded configurations:

```bash
MOCK_LLM_TAIL_RATE=0.4 MOCK_LLM_TAIL_LATENCY_MS=15000 uvicorn app:app --port 9000
MOCK_LLM_RATE_LIMIT_RATE=0.3 uvicorn app:app --port 9000
```

or, against a running one:

```bash
curl -XPOST localhost:9000/admin/config -d '{"tail_rate":0.4,"tail_latency_ms":15000}'
curl -XPOST localhost:9000/admin/config -d '{"rate_limit_rate":0.3}'
```

## Token accounting

`tokens.py` is byte-identical to `concierge/skitrak_concierge/tokens.py`: four characters to a
token. It is not a real BPE tokenizer, and it does not need to be - every figure in the report is a
ratio (cost per 1K requests with and without caching), so a constant factor cancels. What matters is
that the budget the agent enforces before it sends a prompt is the number the mock bills it for.
