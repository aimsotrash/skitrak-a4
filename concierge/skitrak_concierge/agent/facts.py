"""Turning tool results into the handful of facts the answer is actually made of.

This is the step between "the tools returned JSON" and "the model writes a sentence", and it does
the arithmetic deliberately, on this side of the model. The agent knows the gap to the skier above
(the leaderboard endpoint computes it), and it knows every lift's vertical drop and ride time (the
corpus keeps them as numbers), so "nine more rides of the Obsidian Skyway" is a division, not a
guess. Handing those numbers to a language model and asking it to divide them would be the one
genuinely unreliable thing in this pipeline, and it is also the thing a skier would most notice
being wrong.

What comes out is a list of (key, value) pairs. The model is given them verbatim under a FACTS
heading and asked only to make them read like English - which is why the fallback path, with no
model at all, can still answer the question from the same list.
"""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..retrieval.corpus import Chunk, ResortInfoIndex


@dataclass
class Fact:
    key: str
    value: str
    source: str          # which tool or chunk it came from, for the trace


def _ordinal(n: int) -> str:
    if 10 <= n % 100 <= 20:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _lift_name(corpus: ResortInfoIndex, resort_id: Optional[int], lift_id: Optional[int]) -> str:
    if resort_id is None or lift_id is None:
        return ""
    record = corpus.lift_record(resort_id, lift_id)
    return f"{record['name']} (lift {lift_id})" if record else f"lift {lift_id}"


def best_lift_for_gap(corpus: ResortInfoIndex, resort_id: int, gap_ft: Optional[int]) -> Optional[Dict[str, Any]]:
    """The lift that closes a vertical gap fastest: most feet per minute of ride.

    Feet per minute rather than raw vertical, because the question is how long it takes to make up
    the difference, and a 397-foot gondola that takes two minutes is a better answer than a
    383-foot one that takes the same two minutes only if you ignore the ride. Queue time is not in
    the corpus as a number, so it is not in this calculation - the note on the chosen lift carries
    the crowding warning instead, and the report says so.
    """
    lifts = corpus.lifts_at(resort_id)
    if not lifts:
        return None
    best = max(lifts, key=lambda lift: lift["verticalFt"] / max(lift["rideMinutes"], 0.1))
    out = {
        "lift": best,
        "name": f"{best['name']} (lift {best['liftID']})",
        "feetPerMinute": round(best["verticalFt"] / max(best["rideMinutes"], 0.1)),
    }
    if gap_ft and gap_ft > 0:
        rides = -(-int(gap_ft) // int(best["verticalFt"]))      # ceiling division
        out["rides"] = rides
        out["minutes"] = round(rides * best["rideMinutes"], 1)
    return out


def build(
    stats: Optional[Dict[str, Any]],
    leaderboard: Optional[Dict[str, Any]],
    corpus: ResortInfoIndex,
    skier_id: int,
    friend: Optional[Dict[str, Any]] = None,
    chunks: Optional[List[Chunk]] = None,
) -> List[Fact]:
    facts: List[Fact] = []
    resort_id = None
    day = (stats or {}).get("day") or {}

    if stats is None:
        facts.append(Fact("note", "the stats service could not be reached, so today's numbers are missing",
                          "fallback"))
    elif not stats.get("found"):
        facts.append(Fact("note", "no swipes are stored for you yet today", "get_skier_stats"))
    else:
        resort_id = day.get("resortID")
        if day:
            facts.append(Fact("totalRuns", str(day.get("runs")), "get_skier_stats"))
            facts.append(Fact("totalVertical", f"{day.get('vertical'):,}", "get_skier_stats"))
            if day.get("favoriteLift"):
                name = _lift_name(corpus, resort_id, day.get("favoriteLift"))
                facts.append(Fact("favoriteLift", f"{name}, ridden {day.get('favoriteLiftRuns')} times",
                                  "get_skier_stats"))
            resort = corpus.resort_record(resort_id) if resort_id else None
            if resort:
                facts.append(Fact("resort", f"{resort['name']} (resort {resort_id}), day {day.get('dayID')}",
                                  "corpus"))
        else:
            facts.append(Fact("totalRuns", str(stats.get("totalRuns")), "get_skier_stats"))
            facts.append(Fact("totalVertical", f"{stats.get('totalVertical'):,}", "get_skier_stats"))
        if stats.get("asOf"):
            # the stats API reads the database, which the write-behind consumer is still catching up
            # to. saying so is not pedantry: the live leaderboard the skier can see on their phone
            # will be slightly ahead of this answer, and an agent that claims otherwise is wrong
            facts.append(Fact("asOf", f"counted up to {stats['asOf']}", "get_skier_stats"))

    gap = None
    if leaderboard is None:
        facts.append(Fact("leaderboardNote", "the leaderboard could not be reached", "fallback"))
    else:
        resort_id = resort_id or leaderboard.get("resortID")
        standings = {int(s["skierID"]): s for s in (leaderboard.get("standings") or [])}
        mine = standings.get(int(skier_id))
        if mine and mine.get("found"):
            facts.append(Fact("rank", f"{_ordinal(int(mine['rank']))} of {mine.get('skiers')} skiers"
                                      f" at resort {leaderboard.get('resortID')} today",
                              "get_resort_leaderboard"))
            gap = mine.get("verticalToPassNext")
            if gap:
                facts.append(Fact("gapToNext", f"{int(gap):,}", "get_resort_leaderboard"))
            else:
                facts.append(Fact("gapToNext", "0 - you are leading", "get_resort_leaderboard"))
        top = leaderboard.get("top") or []
        if top:
            facts.append(Fact("leader", f"skier {top[0]['skierID']} leads with {top[0]['vertical']:,}"
                                        " vertical feet", "get_resort_leaderboard"))
        if friend:
            facts.append(_friend_fact(friend, standings, mine))

    if resort_id:
        suggestion = best_lift_for_gap(corpus, int(resort_id), gap)
        if suggestion:
            if suggestion.get("rides"):
                laps = "lap" if suggestion["rides"] == 1 else "laps"
                facts.append(Fact("suggestedLift",
                                  f"{suggestion['name']} - {suggestion['lift']['verticalFt']} feet a ride, so"
                                  f" {suggestion['rides']} more {laps} (about {suggestion['minutes']} minutes"
                                  f" of riding) would move you up a place", "corpus"))
            else:
                facts.append(Fact("suggestedLift",
                                  f"{suggestion['name']} - the most vertical per minute here at"
                                  f" {suggestion['feetPerMinute']} feet a minute", "corpus"))

    for chunk in (chunks or []):
        if chunk.kind == "resort.hours":
            facts.append(Fact("hours", _hours_clause(chunk.text), chunk.id))
        elif chunk.kind in ("lift", "resort.conditions", "resort.trails"):
            # every chunk opens by identifying itself - "Cornice Carpet is lift 2 at Granite Peak",
            # "Granite Peak (resort 3) snow and crowds" - which the skier already knows and which
            # reads as a fragment when quoted. a lift chunk closes with the sentence worth
            # repeating; the others carry it immediately after the heading
            text = _last_sentence(chunk.text) if chunk.kind == "lift" else _sentence_after_heading(chunk.text)
            facts.append(Fact("resortNote", text, chunk.id))
            break
    return facts


def _friend_fact(friend: Dict[str, Any], standings: Dict[int, Dict[str, Any]],
                 mine: Optional[Dict[str, Any]]) -> Fact:
    name = friend.get("name") or f"skier {friend.get('skierID')}"
    theirs = standings.get(int(friend["skierID"])) if friend.get("skierID") else None
    if not theirs or not theirs.get("found"):
        return Fact("friend", f"{name} has not swiped in here today", "get_resort_leaderboard")
    if not mine or not mine.get("found"):
        return Fact("friend", f"{name} is {_ordinal(int(theirs['rank']))} with"
                              f" {int(theirs['vertical']):,} vertical feet", "get_resort_leaderboard")
    difference = int(theirs["vertical"]) - int(mine["vertical"])
    if difference > 0:
        return Fact("friend", f"{name} is {difference:,} vertical feet ahead of you, in"
                              f" {_ordinal(int(theirs['rank']))}", "get_resort_leaderboard")
    if difference < 0:
        return Fact("friend", f"{name} is {abs(difference):,} vertical feet behind you, in"
                              f" {_ordinal(int(theirs['rank']))}", "get_resort_leaderboard")
    return Fact("friend", f"{name} is level with you on vertical", "get_resort_leaderboard")


def _hours_clause(text: str) -> str:
    """The hours as a clause rather than a heading.

    The chunk starts "Granite Peak (resort 3) opening hours." - true, retrievable, and useless in a
    sentence. Drop that first sentence and keep the two that carry the times.
    """
    parts = [p.strip() for p in text.split(". ") if p.strip()]
    clause = ". ".join(parts[1:3]).rstrip(".")
    return clause[:1].lower() + clause[1:] if clause else text


def _first_sentences(text: str, n: int) -> str:
    parts = text.split(". ")
    return ". ".join(parts[:n]).rstrip(".") + "."


def _sentence_after_heading(text: str) -> str:
    parts = [p.strip() for p in text.split(". ") if p.strip()]
    return (parts[1].rstrip(".") + ".") if len(parts) > 1 else text


def _last_sentence(text: str) -> str:
    parts = [p.strip() for p in text.split(". ") if p.strip()]
    return (parts[-1].rstrip(".") + ".") if parts else text


def render(facts: List[Fact]) -> str:
    """The FACTS block. One `- key: value` line each - the shape the mock parses back out, and the
    shape a real model would be given too."""
    return "FACTS\n" + "\n".join(f"- {fact.key}: {fact.value}" for fact in facts)
