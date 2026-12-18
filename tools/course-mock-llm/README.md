# The course's mock LLM

`mock_llm.py` is **the file handed out with the assignment, unmodified**. Nothing in this directory
patches it; the Dockerfile copies it in and runs it the way its own docstring says to.

```
sha256  54c1469901c2b85da782a60407c21916a57f4d8302f9c15cff2004bfa0e55062
```

It lives here so the graded runs are reproducible from the repo, and so the difference between it
and `tools/mock-llm/` (which is ours) is visible rather than a matter of who ran what.

## Running it

```bash
cd deployment/local
docker compose -f docker-compose.yml -f course-mock.yml up -d
```

That starts it on **host port 9001** (9000 inside the network, so both mocks can run at once) and
repoints the concierge at it. Our own mock stays on 9000 and is untouched.

For the load runs, use the runner rather than driving it by hand:

```bash
cd load-tests/jmeter
./run-concierge.sh --mock course all
```

## How it differs from ours, and what we had to change

Our client needs **no code change**: the wire shape is the OpenAI one we already speak, and
`test_llm_contract.py` is what makes that true rather than lucky. Four things do differ, and three
of them changed how the runs are driven.

### It does not return tool calls by default

`MOCK_LLM_TOOL_CALL_RATE` defaults to `0.0`, so the model never asks for a tool. Our agent loop
reads that correctly as "the planner says it has enough" and stops gathering (`agent/loop.py`), so
with `AGENT_PLANNER=llm` **every job would call zero tools and retrieve nothing** — and
`verify.py`'s grounding check would fail, along with most of Part B's evidence.

Turning the knob up does not fix it. At `MOCK_LLM_TOOL_CALL_RATE=1.0` the mock always returns
`tools[0]` with a hardcoded `{"skierID": 12345}`, so the agent would call one tool repeatedly and
never the other two. (Our `_validate()` does override that skier id with the one the request is
actually about, which is the guard doing its job.)

Two things answer that. The loop no longer treats an empty tool-call list on the *first*
turn as "the planner has enough": with nothing gathered, composing would answer the skier from no
evidence at all, so the run switches to the deterministic planner and records
`planner proposed no tools; gathered deterministically`. That makes the repo work against the
course mock out of the box, whatever the planner setting. And `course-mock.yml` still sets
**`AGENT_PLANNER=deterministic`** by default, which skips the one wasted planning call per job;
override it with `AGENT_PLANNER=llm docker compose ...` to exercise the fallback.

**This is a material difference and the report has to say so** — against the course mock the model
does not plan, either way.

Measured, with the course mock and the default `llm` planner (so the fallback doing the work):
`scripts/verify.py` passes **28 of its 30 checks**, including all four that depend on the agent
calling tools. The two failures are both in the recap section and are both the canned prose, not a
defect: `it reports runs and vertical` asserts `any(c.isdigit())` over the answer text, and the
course mock's sentence has no digits; `asking again returns the same recap` then compares that
sentence against a recap stored earlier with real numbers in it.

A side effect worth knowing: that leaves exactly **one model call per job** instead of 1.8–5, which
is why the Flask development server is not the bottleneck it would otherwise be.

### The answer text is a fixed sentence

It does not generate, and unlike ours it does not template from the `FACTS` block in the prompt. It
returns `"This is a mock SkiTrak concierge response. Replace the mock server with a real LLM
endpoint for production behavior."` for every request. Numbers in the answer come from our own
templating, but any screenshot of answer *prose* against this mock shows that sentence.

### The knobs are set at startup, not at runtime

There is no `POST /admin/config`; `GET /config` is read-only and `CFG` is built once at import. The
course's own docstring says to "restart with" new settings. So `run-concierge.sh --mock course`
recreates the container between profiles instead of pushing config mid-run, which is why a
course-mock run takes longer than the same run against ours.

`concierge/scripts/degrade.py` and `scripts/evidence.py` still use `/admin/config` and therefore
still require **our** mock. They are mechanism checks, not graded load numbers, so this is left
alone deliberately.

### Minor

| | ours | the course's |
|---|---|---|
| liveness | `GET /healthz` | `GET /health` |
| its own counters | `GET /metrics` | none |
| tokenizer | `round(len/4)` | `len // 4` |
| prices per 1K | 0.003 / 0.015 | 0.003 / 0.015 |

The prices are identical, and the tokenizers differ by at most one token per string, so **the cost
model carries over unchanged**. The missing `/metrics` costs nothing in the load runs: those read
token cost from the worker's own counters, which come from the `usage` fields in the response.
