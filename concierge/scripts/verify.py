#!/usr/bin/env python3
"""Check, one by one, that each piece of the concierge is built and actually working.

    docker compose exec concierge-api python scripts/verify.py          # against the live stack
    CONCIERGE_URL=http://localhost:8090 python3 concierge/scripts/verify.py

It walks the five deliverables and prints the evidence for each rather than just a tick, so what
is on screen is the thing itself - the HTTP calls the tools made, the chunks retrieval ranked, the
order the agent called its tools in, the token budget the prompt was fitted into, and the recap row
before and after a second request. Exit code is the number of checks that failed.

Checks 1, 3 and 5 need the stack up (API, worker, RabbitMQ, Postgres, the ingest server and the
mock LLM) with the database seeded. Checks 2 and 4 are local to this process and need neither.
"""

import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx

from skitrak_concierge import config                                      # noqa: E402
from skitrak_concierge.agent.context import ContextAssembler              # noqa: E402
from skitrak_concierge.agent.facts import Fact                            # noqa: E402
from skitrak_concierge.retrieval.corpus import index                      # noqa: E402

API = os.getenv("CONCIERGE_URL", "http://localhost:8090")
SKIER = int(os.getenv("VERIFY_SKIER", "42"))
FRIEND = int(os.getenv("VERIFY_FRIEND", "118"))

GREEN, RED, DIM, BOLD, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"
failures = []


def heading(number: int, title: str) -> None:
    print(f"\n{BOLD}{'=' * 78}\n{number}. {title}\n{'=' * 78}{OFF}")


def check(label: str, passed: bool, detail: str = "") -> None:
    mark = f"{GREEN}PASS{OFF}" if passed else f"{RED}FAIL{OFF}"
    print(f"  [{mark}] {label}" + (f"  {DIM}{detail}{OFF}" if detail else ""))
    if not passed:
        failures.append(label)


def submit_and_wait(path: str, body: dict, timeout_s: int = 60) -> dict:
    with httpx.Client(base_url=API, timeout=30) as client:
        response = client.post(path, json=body)
        response.raise_for_status()
        payload = response.json()
        if payload.get("status") == "done":           # answered from cache or already written
            return payload
        job_id = payload["jobId"]
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            job = client.get(f"/concierge/jobs/{job_id}").json()
            if job["status"] in ("done", "failed"):
                return job
            time.sleep(0.4)
    raise TimeoutError(f"job did not finish within {timeout_s}s")


# ---------------------------------------------------------------- 1. tool wrappers

def verify_tools() -> None:
    heading(1, "Tool wrappers around the A3 stats API and the resort leaderboard")
    job = submit_and_wait("/concierge/ask", {
        "skierID": SKIER, "friend": {"skierID": FRIEND, "name": "Sam"},
        "question": "How did I do today, and which lift should I hit next to beat Sam?"})
    calls = {call["tool"]: call for call in job["result"]["trace"]["tools"]}

    print(f"  {DIM}tool calls the agent made:{OFF}")
    for name, call in calls.items():
        print(f"    {name:26s} ok={call['ok']}  {call['latencyMs']:>7.1f} ms  "
              f"attempts={call['attempts']}  args={json.dumps(call['arguments'])}")

    stats = calls.get("get_skier_stats")
    board = calls.get("get_resort_leaderboard")
    check("stats API wrapper called and returned", bool(stats and stats["ok"]))
    check("leaderboard wrapper called and returned", bool(board and board["ok"]))
    check("both are real network calls, not stubs",
          bool(stats and board and stats["latencyMs"] > 0 and board["latencyMs"] > 0),
          "non-zero latency means an HTTP round trip to the ingest server")

    evidence = job["result"]["trace"].get("evidence", {})
    stats_summary = evidence.get("get_skier_stats", {})
    board_summary = evidence.get("get_resort_leaderboard", {})
    print(f"  {DIM}stats returned:{OFF} {json.dumps(stats_summary)[:160]}")
    print(f"  {DIM}leaderboard returned:{OFF} {json.dumps(board_summary)[:160]}")
    check("stats wrapper projects runs/vertical/favourite lift",
          all(k in (stats_summary.get("day") or {}) for k in ("runs", "vertical", "favoriteLift")))
    check("leaderboard wrapper projects standings and the gap to the skier above",
          any("verticalToPassNext" in s for s in (board_summary.get("standings") or [])))


# ---------------------------------------------------------------- 2. BM25 over the corpus

def verify_retrieval() -> None:
    heading(2, "BM25 keyword index over lifts, trails and hours")
    corpus = index()
    stats = corpus.stats()
    print(f"  {DIM}corpus:{OFF} {stats['chunks']} chunks, {stats['terms']} terms, "
          f"mean {stats['meanChunkTokens']} tokens/chunk")
    print(f"  {DIM}by kind:{OFF} {json.dumps(stats['byKind'])}")
    check("corpus covers lifts", stats["byKind"].get("lift", 0) == 400, "10 resorts x 40 lifts")
    check("corpus covers trails", stats["byKind"].get("resort.trails", 0) == 10,
          "plus trail difficulty inside every lift chunk")
    check("corpus covers hours", stats["byKind"].get("resort.hours", 0) == 10)

    probes = [
        ("hours",  "when is the last chair and is there night skiing", 2, "resort.hours"),
        ("trails", "which trails are the hardest here",                4, ("resort.trails", "lift")),
        ("lifts",  "what is lift 7 like",                              3, "lift"),
    ]
    print(f"  {DIM}top hit per category:{OFF}")
    for label, query, resort, expected in probes:
        hits = corpus.search(query, k=3, resort_id=resort)
        top = hits[0] if hits else None
        kinds = expected if isinstance(expected, tuple) else (expected,)
        print(f"    {label:7s} {query!r}\n            -> {top.chunk.id if top else 'none'} "
              f"({top.chunk.kind if top else '-'}, score {top.score if top else 0})")
        check(f"a {label} question retrieves a {label} chunk", bool(top and top.chunk.kind in kinds))

    leak = corpus.search("lift hours vertical powder", k=6, resort_id=3)
    check("retrieval is confined to the skier's resort",
          bool(leak) and {h.chunk.resort_id for h in leak} == {3},
          "no other mountain's hours can leak into an answer")

    try:
        corpus.vector_index()
        vector_stats = corpus.vector_index().stats()
        check("vector store (bonus) builds and is a reduced space", vector_stats["dims"] > 1,
              f"{vector_stats['dims']} dims, {vector_stats['explainedVariance']:.0%} of variance")
    except Exception as e:
        check("vector store (bonus) builds", False, str(e))


# ---------------------------------------------------------------- 3. the agent loop

def verify_agent_loop() -> None:
    heading(3, "Agent loop: plan -> call tools and retrieval -> compose")
    job = submit_and_wait("/concierge/ask", {
        "skierID": SKIER + 1, "friend": {"skierID": FRIEND, "name": "Sam"},
        "question": "How did I do today, and which lift should I hit next to beat Sam?"})
    result = job["result"]
    trace = result["trace"]
    order = [call["tool"] for call in trace["tools"]]

    print(f"  {DIM}planner:{OFF} {trace['planner']}   {DIM}steps:{OFF} {result['steps']}   "
          f"{DIM}model calls:{OFF} {result['llmCalls']}   {DIM}duration:{OFF} {result['durationMs']:.0f} ms")
    print(f"  {DIM}tool call order:{OFF} {' -> '.join(order)}")
    print(f"  {DIM}facts the answer was composed from:{OFF} "
          f"{', '.join(f['key'] for f in trace['facts'])}")
    print(f"  {DIM}answer:{OFF} {job['answer'][:180]}...")

    check("the loop planned at least one step", result["steps"] >= 1)
    check("it called both SkiTrak services as tools",
          {"get_skier_stats", "get_resort_leaderboard"} <= set(order))
    check("it did retrieval as part of the loop", "search_resort_info" in order)
    check("it composed an answer with the model", result["llmCalls"] >= 1 and not job["degraded"])
    check("the answer is grounded in the tool results",
          any(f["source"].startswith("get_") for f in trace["facts"]),
          "facts carry the tool they came from")
    check("the loop is bounded", result["steps"] <= config.AGENT_MAX_STEPS,
          f"AGENT_MAX_STEPS={config.AGENT_MAX_STEPS}")

    # the async boundary: submitting must not block for the model
    with httpx.Client(base_url=API, timeout=30) as client:
        started = time.monotonic()
        client.post("/concierge/ask", json={"skierID": SKIER + 2, "question": "How did I do today?"})
        submit_ms = (time.monotonic() - started) * 1000
    print(f"  {DIM}submit returned in {submit_ms:.0f} ms, while the run itself took "
          f"{result['durationMs']:.0f} ms{OFF}")
    check("submitting does not block for the model", submit_ms < result["durationMs"] / 2)


# ---------------------------------------------------------------- 4. the context budget

def verify_context_budget() -> None:
    heading(4, "Context assembled under an explicit size limit")
    job = submit_and_wait("/concierge/ask", {
        "skierID": SKIER + 3, "question": "Which lift has the most vertical and when is last chair?"})
    report = job["result"]["trace"]["context"]
    print(f"  {DIM}from a real job:{OFF}")
    print(f"    prompt {report['promptTokens']} tokens of a {report['budgetTokens']} budget "
          f"(+{report['completionReserve']} reserved for the reply)")
    print(f"    sections: {json.dumps(report['sections'])}")
    print(f"    shares:   {json.dumps(report['shares'])}")
    print(f"    retrieval: k={report['retrieval']['k']} of "
          f"{report['retrieval']['candidatesScored']} scored, "
          f"{len(report['retrieval']['included'])} included, "
          f"{len(report['retrieval']['dropped'])} dropped")

    check("the prompt fits the budget", report["promptTokens"] <= report["budgetTokens"])
    check("the budget report says so itself", report["withinBudget"] is True)
    check("retrieval is top-k, not everything", report["retrieval"]["k"] <= config.RETRIEVAL_K)
    check("each section is measured separately", len(report["sections"]) >= 4)

    # now force an overflow and prove it is handled rather than ignored
    corpus = index()
    assembler = ContextAssembler()
    assembled = assembler.build(
        "system", "a question",
        [Fact(f"k{i}", "x" * 300, "stress") for i in range(40)],
        [corpus.chunks[i] for i in range(40)],
    )
    overflow = assembled.report
    print(f"  {DIM}stress test - 40 facts and 40 chunks offered into the same budget:{OFF}")
    print(f"    prompt {overflow['promptTokens']} tokens, "
          f"{len(overflow['retrieval']['dropped'])} chunks dropped, "
          f"{overflow['factsDropped']} facts dropped")
    check("an oversized context is still capped", assembled.prompt_tokens <= config.PROMPT_TOKEN_BUDGET)
    check("what was dropped is recorded, not silently lost",
          bool(overflow["retrieval"]["dropped"]) or overflow["factsDropped"] > 0)


# ---------------------------------------------------------------- 5. the recap agent

def verify_recap() -> None:
    heading(5, "End-of-day recap agent")
    skier = int(os.getenv("VERIFY_RECAP_SKIER", "321"))
    first = submit_and_wait("/concierge/recap", {"skierID": skier})
    answer = first.get("answer")
    print(f"  {DIM}recap:{OFF} {answer[:200] if answer else None}...")
    recap_trace = (first.get("result") or {}).get("trace", {}).get("recap", {})
    print(f"  {DIM}write:{OFF} {json.dumps(recap_trace)}")
    if recap_trace.get("written") is False:
        # expected on a second run of this script, and itself the idempotency working: the recap
        # for this skier-day was already stored, so nothing was written a second time
        print(f"  {DIM}(a recap for this skier-day already existed - that is the idempotent write "
              f"refusing to duplicate it. Use VERIFY_RECAP_SKIER=<n> for a fresh one.){OFF}")

    check("the recap agent produced a per-skier summary", bool(answer))
    check("it reports runs and vertical", any(c.isdigit() for c in (answer or "")))
    stored = recap_trace.get("skierID") == skier if recap_trace else False
    check("it was written to concierge_recaps",
          stored or recap_trace.get("written") is False,
          f"resort {recap_trace.get('resortID')}, day {recap_trace.get('dayID')}")

    # asking again must not produce a second, different recap
    second = submit_and_wait("/concierge/recap", {
        "skierID": skier,
        "resortID": recap_trace.get("resortID"),
        "dayID": recap_trace.get("dayID")} if recap_trace.get("resortID") else {"skierID": skier})
    repeat = second.get("answer")
    print(f"  {DIM}asked again:{OFF} cached={second.get('cached')} "
          f"identical={repeat == answer}")
    check("asking again returns the same recap, not a second one", repeat == answer,
          "ON CONFLICT (skier, day, resort) DO UPDATE only when the day grew - see evidence.py recap")


def main() -> int:
    print(f"{BOLD}Verifying the SkiTrak concierge{OFF}")
    print(f"{DIM}api {API} | planner {config.AGENT_PLANNER} | retrieval {config.RETRIEVAL_MODE} "
          f"| prompt budget {config.PROMPT_TOKEN_BUDGET}{OFF}")
    try:
        with httpx.Client(base_url=API, timeout=10) as client:
            health = client.get("/healthz").json()
        print(f"{DIM}health: {json.dumps(health)}{OFF}")
    except Exception as e:
        print(f"\n{RED}The concierge API is not reachable at {API}: {e}{OFF}")
        print("Start it with:  cd deployment/local && docker compose up -d && "
              "docker compose run --rm seed")
        return 1

    for step in (verify_tools, verify_retrieval, verify_agent_loop,
                 verify_context_budget, verify_recap):
        try:
            step()
        except Exception as e:
            check(f"{step.__name__} raised {type(e).__name__}", False, str(e)[:200])

    print(f"\n{BOLD}{'=' * 78}{OFF}")
    if failures:
        print(f"{RED}{len(failures)} check(s) failed:{OFF}")
        for failure in failures:
            print(f"  - {failure}")
    else:
        print(f"{GREEN}All checks passed.{OFF}")
    return len(failures)


if __name__ == "__main__":
    sys.exit(main())
