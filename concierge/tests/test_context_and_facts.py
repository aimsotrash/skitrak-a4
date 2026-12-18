"""The token budget, the fact arithmetic and the model-free fallback."""

from skitrak_concierge import config
from skitrak_concierge import tokens as token_count
from skitrak_concierge.agent import fallback
from skitrak_concierge.agent.context import ContextAssembler, truncate_to_tokens
from skitrak_concierge.agent.facts import Fact, best_lift_for_gap, build, render
from skitrak_concierge.agent.loop import AgentRequest
from skitrak_concierge.retrieval.corpus import index

STATS = {
    "skierID": 42, "found": True, "totalRuns": 38, "totalVertical": 14402,
    "asOf": "2026-12-04T19:44:03Z", "resortDays": 1, "resortsVisited": [3],
    "day": {"resortID": 3, "dayID": 1, "runs": 38, "vertical": 14402,
            "favoriteLift": 15, "favoriteLiftRuns": 9},
}
BOARD = {
    "resortID": 3, "dayID": 1, "asOf": "2026-12-04T19:44:03Z",
    "top": [{"rank": 1, "skierID": 9, "vertical": 20100}],
    "standings": [
        {"skierID": 42, "found": True, "rank": 3, "skiers": 200, "runs": 38,
         "vertical": 14402, "verticalToPassNext": 341},
        {"skierID": 7, "found": True, "rank": 57, "skiers": 200, "runs": 20, "vertical": 7944},
    ],
}


def test_prompt_never_exceeds_the_budget_even_with_a_huge_corpus_dump():
    corpus = index()
    # forty chunks offered where the budget has room for three or four
    chunks = [corpus.chunks[i] for i in range(40)]
    facts = [Fact(f"k{i}", "x" * 200, "test") for i in range(40)]
    assembler = ContextAssembler()
    assembled = assembler.build("system prompt", "a question", facts, chunks)
    assert assembled.prompt_tokens <= config.PROMPT_TOKEN_BUDGET
    assert assembled.report["withinBudget"] is True
    assert assembled.report["retrieval"]["dropped"]        # the overflow was recorded, not hidden


def test_retrieval_share_is_respected_and_what_was_dropped_is_named():
    corpus = index()
    chunks = [corpus.chunks[i] for i in range(10)]
    assembler = ContextAssembler()
    assembled = assembler.build("sys", "q", [Fact("a", "b", "t")], chunks)
    assert assembled.report["sections"]["retrieval"] <= config.RETRIEVAL_TOKEN_BUDGET
    included = set(assembled.report["retrieval"]["included"])
    dropped = set(assembled.report["retrieval"]["dropped"])
    assert included and dropped and not (included & dropped)
    assert included | dropped == {c.id for c in chunks}


def test_a_long_question_is_truncated_at_a_sentence_boundary():
    question = ("Which lift should I take next? " * 40).strip()
    assembler = ContextAssembler()
    assembled = assembler.build("sys", question, [], [])
    assert assembled.report["sections"]["question"] <= config.QUESTION_TOKEN_BUDGET + 2
    assert "question" in assembler.truncated


def test_truncation_prefers_a_sentence_boundary():
    text = "First sentence here. Second sentence here. Third sentence that runs on and on and on."
    cut = truncate_to_tokens(text, 8)
    assert cut.endswith(".")
    assert token_count.count(cut) <= 10


def test_token_count_matches_the_mock_that_bills_for_it():
    # the budget is only real if the counter the agent enforces with is the counter the model
    # charges with. these two files are kept identical
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools" / "mock-llm"))
    import tokens as mock_tokens
    for sample in ["", "a", "lift 7 at Granite Peak", "x" * 999]:
        assert mock_tokens.count(sample) == token_count.count(sample)


def test_gap_arithmetic_is_done_before_the_model_sees_it():
    facts = build(STATS, BOARD, index(), skier_id=42, friend={"skierID": 7, "name": "Sam"})
    values = {f.key: f.value for f in facts}
    assert values["totalRuns"] == "38"
    assert values["totalVertical"] == "14,402"
    assert values["rank"].startswith("3rd of 200")
    assert values["gapToNext"] == "341"
    assert "Sam is 6,458 vertical feet behind you" in values["friend"]
    # 341 feet of gap, closed by one ride of the resort's best feet-per-minute lift
    assert "1 more lap" in values["suggestedLift"]


def test_best_lift_maximises_vertical_per_minute_not_raw_vertical():
    corpus = index()
    best = best_lift_for_gap(corpus, 3, gap_ft=1000)
    rates = [lift["verticalFt"] / lift["rideMinutes"] for lift in corpus.lifts_at(3)]
    assert best["feetPerMinute"] == round(max(rates))
    assert best["rides"] == -(-1000 // best["lift"]["verticalFt"])


def test_a_friend_who_has_not_skied_is_said_so_not_guessed_at():
    board = {**BOARD, "standings": [BOARD["standings"][0], {"skierID": 7, "found": False}]}
    values = {f.key: f.value for f in build(STATS, board, index(), 42, {"skierID": 7, "name": "Sam"})}
    assert values["friend"] == "Sam has not swiped in here today"


def test_fallback_answers_from_the_same_facts_with_no_model():
    facts = build(STATS, BOARD, index(), 42, {"skierID": 7, "name": "Sam"})
    answer = fallback.compose(facts, AgentRequest(42, "how did I do"))
    assert "38" in answer and "14,402" in answer
    assert "3rd of 200" in answer
    assert answer.endswith(".")


def test_fallback_survives_every_tool_being_down():
    facts = build(None, None, index(), 42, None)
    answer = fallback.compose(facts, AgentRequest(42, "how did I do"))
    assert "could not be reached" in answer
    assert "incomplete" in answer


def test_render_emits_the_shape_the_model_parses_back_out():
    assert render([Fact("rank", "3rd of 200", "t")]) == "FACTS\n- rank: 3rd of 200"
