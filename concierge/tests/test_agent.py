"""The agent loop end to end, against both services mounted in-process.

These are the tests for the behaviours the assignment grades: the loop calls the tools and does
retrieval, a retried tool call does not count twice, and a model that is slow, rate-limited or
dead degrades the answer instead of failing the job.
"""

import pytest

from skitrak_concierge import llm
from skitrak_concierge.agent.loop import AgentRequest, run
from skitrak_concierge.resilience import CircuitBreaker
from skitrak_concierge.tools import skitrak as tools
from skitrak_concierge.tools.base import ToolRunner, idempotency_key

QUESTION = "How did I do today, and which lift should I hit next to beat Sam?"


def _request(**overrides):
    base = dict(skier_id=42, question=QUESTION, resort_id=3, day_id=1,
                friend={"skierID": 7, "name": "Sam"})
    base.update(overrides)
    return AgentRequest(**base)


@pytest.mark.asyncio
async def test_the_loop_calls_both_services_and_retrieval_then_answers(fake_services):
    result = await run(_request())
    called = [call["tool"] for call in result.trace["tools"]]
    assert set(called) == {"get_skier_stats", "get_resort_leaderboard", "search_resort_info"}
    assert result.degraded is False
    assert result.llm_calls >= 2                       # at least one plan and one compose
    assert "vertical feet" in result.answer
    assert result.trace["context"]["withinBudget"] is True


@pytest.mark.asyncio
async def test_retrieval_is_confined_to_the_skiers_resort(fake_services):
    result = await run(_request())
    considered = result.trace["context"]["retrieval"]["considered"]
    assert considered
    assert all(chunk_id.startswith("resort-3-") for chunk_id in considered)


def test_the_idempotency_key_does_not_depend_on_argument_order():
    # a model emits argument objects in whatever order it likes; two orderings of the same call
    # must not be treated as two different calls
    a = idempotency_key("run1", "get_skier_stats", {"skierID": 1, "dayID": 2})
    b = idempotency_key("run1", "get_skier_stats", {"dayID": 2, "skierID": 1})
    assert a == b
    assert a != idempotency_key("run2", "get_skier_stats", {"skierID": 1, "dayID": 2})
    assert a != idempotency_key("run1", "get_skier_stats", {"skierID": 2, "dayID": 2})


@pytest.mark.asyncio
async def test_a_repeated_tool_call_in_one_run_is_served_from_the_memo(fake_services):
    """The double-counting guard. A planner that asks for the same thing twice, or a job
    redelivered mid-run, must not read the pipeline twice and compose from two different reads."""
    runner = ToolRunner("run-1", {})
    first = await runner.invoke(tools.STATS, {"skierID": 42})
    second = await runner.invoke(tools.STATS, {"skierID": 42})
    assert first.ok and second.ok
    assert first.from_cache is False
    assert second.from_cache is True
    assert second.latency_ms == 0.0
    assert second.data == first.data                   # the same bytes, not a second read
    assert len(runner.trace) == 2                      # both calls are still visible in the trace


@pytest.mark.asyncio
async def test_a_skier_with_no_swipes_is_an_answer_not_a_failure(fake_services):
    # 404 from the stats API means the write-behind has not caught up, or the skier has not swiped.
    # treating it as a failure would retry it three times and then trip a breaker on a healthy service
    result = await run(_request(skier_id=99999, resort_id=3))
    stats_call = next(c for c in result.trace["tools"] if c["tool"] == "get_skier_stats")
    assert stats_call["ok"] is True
    assert stats_call["attempts"] == 1
    assert "no swipes" in result.answer.lower() or "could not find" in result.answer.lower()


@pytest.mark.asyncio
async def test_a_dead_model_still_gathers_evidence_and_answers_from_the_facts(fake_services):
    """The headline degradation: with the model returning 500s, the planner falls back to the
    deterministic one, every tool still runs, and the answer is written without a model. The numbers
    in it are the real ones."""
    fake_services["mock_llm"].knobs.error_rate = 1.0
    result = await run(_request())
    called = {call["tool"] for call in result.trace["tools"]}
    assert called == {"get_skier_stats", "get_resort_leaderboard", "search_resort_info"}
    assert result.degraded is True
    assert result.trace["planner"] == "deterministic"
    assert "14,402" in result.answer                   # the real vertical, from the stats service
    assert "3rd of 200" in result.answer


@pytest.mark.asyncio
async def test_the_model_breaker_opens_and_later_jobs_stop_paying_for_the_timeout(fake_services):
    fake_services["mock_llm"].knobs.error_rate = 1.0
    for _ in range(3):
        await run(_request())
    assert llm.breaker.state == "open"
    before = llm.breaker.rejected
    result = await run(_request())                     # this one must not call the model at all
    assert llm.breaker.rejected > before
    assert result.degraded is True
    assert result.llm_calls == 0


@pytest.mark.asyncio
async def test_a_rate_limited_model_is_retried_and_then_falls_back(fake_services):
    fake_services["mock_llm"].knobs.rate_limit_rate = 1.0
    fake_services["mock_llm"].knobs.retry_after_s = 0
    result = await run(_request())
    assert result.degraded is True
    assert "rate limited" in (result.degraded_reason or "") or "breaker" in (result.degraded_reason or "")
    assert "14,402" in result.answer


@pytest.mark.asyncio
async def test_a_dead_stats_service_degrades_the_answer_rather_than_the_job(fake_services):
    fake_services["fake_skitrak"].faults["down"] = True
    result = await run(_request())
    assert all(call["ok"] is False for call in result.trace["tools"]
               if call["tool"] != "search_resort_info")
    assert result.answer                               # there is still an answer
    assert "could not be reached" in result.answer


@pytest.mark.asyncio
async def test_a_tool_breaker_opens_so_a_dead_service_is_asked_once_not_once_per_job(fake_services):
    fake_services["fake_skitrak"].faults["down"] = True
    breakers = {}
    runner = ToolRunner("run-breaker", breakers)
    for _ in range(3):
        await runner.invoke(tools.STATS, {"skierID": 42})
    breaker: CircuitBreaker = breakers["get_skier_stats"]
    assert breaker.state == "open"
    result = await runner.invoke(tools.STATS, {"skierID": 42})
    assert result.ok is False
    assert "circuit breaker" in result.error
    assert result.attempts == 0                        # the call never left the process


@pytest.mark.asyncio
async def test_the_resort_in_the_evidence_beats_the_one_the_caller_guessed(fake_services):
    """A caller who names a resort the skier has not skied today must not get an answer that
    reports one resort's runs while quoting another's leaderboard. The fake data puts every skier
    at resort 3, so asking about resort 7 has to resolve back to 3."""
    result = await run(_request(resort_id=7))
    board = next(c for c in result.trace["tools"] if c["tool"] == "get_resort_leaderboard")
    assert board["arguments"]["resortID"] == 3
    assert all(chunk.startswith("resort-3-") for chunk in result.trace["context"]["retrieval"]["considered"])
    assert "3rd of 200" in result.answer


# --------------------------------------------------------------- overload control

@pytest.mark.asyncio
async def test_the_cheap_planner_answers_the_same_facts_for_one_model_call(fake_services):
    """Under queue pressure the worker plans deterministically instead of asking the model which
    tool to call. The saving has to come out of the planning, not the evidence: every tool still
    runs and the numbers are identical."""
    full = await run(_request())
    cheap = await run(_request(skier_id=43), planner="deterministic")
    assert {c["tool"] for c in cheap.trace["tools"]} == {c["tool"] for c in full.trace["tools"]}
    assert cheap.llm_calls == 1                     # compose only
    assert full.llm_calls > cheap.llm_calls
    assert cheap.degraded is False                  # still a composed answer
    assert cheap.prompt_tokens < full.prompt_tokens


@pytest.mark.asyncio
async def test_skipping_compose_answers_with_no_model_call_at_all(fake_services):
    """What a job gets once it has waited past JOB_STALE_S: the tools still run, the model is
    never called, and the answer carries the same numbers in plainer words."""
    result = await run(_request(), planner="deterministic", skip_compose=True)
    assert result.llm_calls == 0
    assert result.prompt_tokens == 0 and result.completion_tokens == 0
    assert result.degraded is True
    assert "backlog" in (result.degraded_reason or "")
    assert "14,402" in result.answer               # the real vertical, with no model involved
    assert {c["tool"] for c in result.trace["tools"]} == {
        "get_skier_stats", "get_resort_leaderboard", "search_resort_info"}


@pytest.mark.asyncio
async def test_a_model_that_never_asks_for_a_tool_still_gathers_the_evidence(fake_services,
                                                                             monkeypatch):
    """A planner that offers no tool on the FIRST turn must not mean "compose from nothing".

    The course's own mock_llm.py never emits a tool call unless MOCK_LLM_TOOL_CALL_RATE is raised,
    and then it always names the same one with a hardcoded skierID. Read literally, an empty
    tool_calls list means "the planner has enough" - but on turn zero it has gathered nothing, so
    answering now would answer the skier from no evidence at all. The run switches to the
    deterministic planner instead, and the answer is still grounded in real tool results.
    """
    monkeypatch.setattr(fake_services["mock_llm"], "_next_tool_call", lambda body: None)
    result = await run(_request())

    called = {call["tool"] for call in result.trace["tools"]}
    assert called == {"get_skier_stats", "get_resort_leaderboard", "search_resort_info"}
    assert result.trace["planner"] == "deterministic"
    # one refused plan, then compose - the model is not asked to plan again
    assert result.llm_calls == 2
    assert "14,402" in result.answer                   # the real vertical, from the stats service
