"""The fixed text in the prompts, kept in one file so the token budget can be measured against it.

Both system prompts are short deliberately. Every token of instruction is a token that cannot be
spent on evidence, and the thing the model is being asked to do here is narrow: turn a list of
facts into two or three sentences. The planner prompt carries the request context as a
`CONTEXT key=value` line because that is how the planner is expected to fill in tool arguments it
was not told in words.
"""

from typing import Any, Dict, Optional

PLANNER_SYSTEM = (
    "You are the SkiTrak concierge's planner. Decide which tool to call next to answer the skier's "
    "question. Call get_skier_stats for their own runs and vertical, get_resort_leaderboard for "
    "standings and gaps to other skiers, and search_resort_info for lifts, trails, difficulty and "
    "opening hours. Call each tool at most once. When you have enough, answer instead of calling "
    "another tool."
)

COMPOSER_SYSTEM = (
    "You are the SkiTrak concierge, talking to a skier at the end of a run. Write two to four "
    "short sentences using only the facts given. Do not invent numbers, lifts or times, and do not "
    "repeat the fact labels. If a fact says something is missing, say so plainly rather than "
    "guessing."
)

RECAP_SYSTEM = (
    "You are the SkiTrak concierge writing a skier's end-of-day recap. Use only the facts given. "
    "Three or four sentences: what they did today, their best lift, where they finished, and one "
    "thing to try tomorrow. Warm but brief, and never invent a number."
)


def context_line(skier_id: int, resort_id: Optional[int] = None, day_id: Optional[int] = None,
                 friend: Optional[Dict[str, Any]] = None) -> str:
    """The request's identifiers, for the planner to put into tool arguments.

    A real model infers these from the conversation; this gives them to it directly. Either way the
    concierge validates every argument before it runs a tool, so a planner that invents a skier ID
    cannot make the agent read someone else's day.
    """
    parts = [f"skierID={skier_id}"]
    if resort_id is not None:
        parts.append(f"resortID={resort_id}")
    if day_id is not None:
        parts.append(f"dayID={day_id}")
    if friend and friend.get("skierID"):
        parts.append(f"friendSkierID={friend['skierID']}")
    # the question itself is not put here: it is the user message, and a CONTEXT value cannot carry
    # spaces. the planner asks for retrieval in the skier's own words instead
    return "CONTEXT " + " ".join(parts)
