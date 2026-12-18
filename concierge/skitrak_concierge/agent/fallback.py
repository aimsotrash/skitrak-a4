"""The answer the concierge gives when there is no model.

This is the "stats only, no narrative" degradation the assignment asks for, and it is the reason a
degraded model costs the skier a plainer sentence instead of an error. It writes from exactly the
same fact list the composer would have been given, so nothing in the answer changes except the
prose - every number is identical, and the answer still says what it is missing.

It is also what the cache falls back onto and what a job answers with when the deadline runs out,
so it has to work with a partial fact list: any of stats, leaderboard or retrieval may be absent.
"""

from typing import TYPE_CHECKING, Dict, List

from .facts import Fact

if TYPE_CHECKING:          # only for the annotation; importing loop here would be circular
    from .loop import AgentRequest


# the order the sentences come out in, and how each fact reads as a clause. keys not listed are
# left out of the prose (they are still in the trace) - asOf, for instance, is provenance rather
# than something to say out loud unless nothing else is there
TEMPLATES = [
    ("totalRuns", "You took {value} runs"),
    ("totalVertical", "for {value} vertical feet"),
    ("resort", "at {value}"),
    ("favoriteLift", "Your most-ridden lift was {value}"),
    ("rank", "That puts you {value}"),
    ("friend", "{value}"),
    ("gapToNext", "You need {value} more vertical feet to move up a place"),
    ("suggestedLift", "Try {value}"),
    ("hours", "{value}"),
    ("resortNote", "{value}"),
    ("note", "{value}"),
    ("leaderboardNote", "{value}"),
]

# which clauses join into one sentence rather than standing alone
JOINED = {("totalRuns", "totalVertical", "resort")}


def compose(facts: List[Fact], request: "AgentRequest" = None) -> str:
    values: Dict[str, str] = {fact.key: fact.value for fact in facts}
    if not values:
        return ("I could not reach the SkiTrak services just now, so I have nothing to report on your "
                "day. Try again in a moment.")

    sentences: List[str] = []
    opening = [key for key in ("totalRuns", "totalVertical", "resort") if key in values]
    if opening:
        clause = " ".join(
            next(template for key, template in TEMPLATES if key == k).format(value=values[k])
            for k in opening
        )
        sentences.append(clause + ".")

    for key, template in TEMPLATES:
        if key in opening or key not in values:
            continue
        text = template.format(value=values[key])
        sentences.append(text if text.endswith(".") else text + ".")

    answer = " ".join(sentences)
    missing = [values[k] for k in ("note", "leaderboardNote") if k in values]
    if missing:
        answer += " (Some of this is incomplete - the rest was unavailable when I looked.)"
    return answer
