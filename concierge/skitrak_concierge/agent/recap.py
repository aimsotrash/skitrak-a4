"""The end-of-day recap agent.

Same loop, same tools, same budget as the concierge - the difference is the question it asks on the
skier's behalf, the system prompt it composes with, and that its answer is *written down*. That
last part is what makes it the interesting one for this assignment: the concierge only reads, so
"idempotent tools" is free, whereas the recap produces a per-skier artefact and a redelivered job
would otherwise produce a second one.

It is idempotent in two layers, and both matter for a different reason:

    before the run    if a recap already exists for this (skier, day, resort), it is returned as
                      it stands and no agent run happens at all. This is the cheap layer: a recap
                      is asked for repeatedly - the skier opens the app again, a load test repeats
                      a thread - and only the first ask should cost a model call.
    at the write      INSERT ... ON CONFLICT DO UPDATE ... WHERE the new run saw strictly more runs.
                      This is the correct layer: two workers can be running the same recap
                      concurrently (RabbitMQ redelivered it while the first was still going, which
                      is exactly what happens when a worker is slow rather than dead), and the
                      check above cannot catch that because neither had written yet when the other
                      looked. A redelivery re-reads the same day, compares equal, and writes
                      nothing.

The second layer is the one that makes the first safe to be a plain read with no locking.

Idempotent must not mean frozen. A recap summarises a day that may still be going, and returning
the stored copy unconditionally meant a recap generated at noon still claimed "26 runs" after the
skier took another thirty. So the cheap layer is now conditional on freshness, and the freshness
check is one tool call - no model, no tokens, a few milliseconds - which is cheap enough to pay on
every ask and decisive enough to avoid a ~4 s model call when nothing has changed.
"""

from typing import Any, Dict, Optional

from .. import config, metrics, store
from ..tools import skitrak as tools
from ..tools.base import ToolRunner
from .loop import AgentRequest, AgentResult, run as run_loop

QUESTION = ("Give me my end-of-day recap: what I skied today, my favourite lift, where I finished, "
            "and one thing to try tomorrow.")


async def _still_current(existing: Dict[str, Any], skier_id: int, resort_id: int,
                         day_id: int, job_id: Optional[str],
                         breakers: Optional[Dict[str, Any]]) -> tuple:
    """Is the stored recap still describing the day as it stands? One tool call, no model.

    Returns (fresh, runs_now). Fails *fresh*: if the stats call cannot be made - the service is
    down, the breaker is open - the stored recap is returned rather than regenerated, because a
    slightly old recap is a much better answer than an outage, and regenerating would need the same
    unavailable service anyway.
    """
    if not config.RECAP_REFRESH_ON_NEW_RUNS or existing.get("runs") is None:
        return True, None
    try:
        runner = ToolRunner(job_id or f"recap-check-{skier_id}", breakers if breakers is not None else {})
        result = await runner.invoke(tools.STATS,
                                     {"skierID": skier_id, "resortID": resort_id, "dayID": day_id})
        day = (result.summary or {}).get("day") or {}
        runs_now = day.get("runs")
    except Exception:
        metrics.counters.add("recap.freshnessCheckFailed")
        return True, None
    if runs_now is None:
        return True, None
    return int(runs_now) <= int(existing["runs"]), int(runs_now)


async def run(skier_id: int, day_id: Optional[int] = None, resort_id: Optional[int] = None,
              job_id: Optional[str] = None, breakers: Optional[Dict[str, Any]] = None,
              planner: Optional[str] = None, skip_compose: bool = False,
              refresh: bool = False) -> AgentResult:
    if resort_id is not None and day_id is not None and not refresh:
        existing = await store.get_recap(skier_id, day_id, resort_id)
        if existing:
            fresh, runs_now = await _still_current(existing, skier_id, resort_id, day_id,
                                                   job_id, breakers)
            if fresh:
                metrics.counters.add("recap.alreadyWritten")
                return AgentResult(
                    answer=existing["recap"],
                    degraded=existing["degraded"],
                    degraded_reason="returned the recap already stored for this skier-day",
                    trace={"recap": {"written": False, "reason": "already stored",
                                     "runs": existing["runs"],
                                     "createdAt": existing["created_at"].isoformat()}},
                )
            metrics.counters.add("recap.staleRegenerated")

    result = await run_loop(
        AgentRequest(skier_id=skier_id, question=QUESTION, resort_id=resort_id,
                     day_id=day_id, agent="recap"),
        run_id=job_id,
        breakers=breakers,
        planner=planner,
        skip_compose=skip_compose,
    )

    # the resort-day in the evidence, not the one the caller guessed: the recap is keyed by what
    # it describes. filing a recap of resort 1's skiing under resort 3 because the request said so
    # would make the row disagree with its own text
    day = ((result.trace.get("evidence") or {}).get("get_skier_stats") or {}).get("day") or {}
    resort = day.get("resortID") if day.get("resortID") is not None else resort_id
    day_number = day.get("dayID") if day.get("dayID") is not None else day_id
    if resort is None or day_number is None:
        # nothing to key a recap on: the skier has no stored swipes, or the stats tool was down.
        # the answer still goes back to the caller, it is just not written down as *the* recap for
        # a day we cannot name
        metrics.counters.add("recap.notStored")
        result.trace["recap"] = {"written": False, "reason": "no resort-day for this skier"}
        return result

    outcome = await store.save_recap(
        skier_id=skier_id,
        day_id=int(day_number),
        resort_id=int(resort),
        recap=result.answer,
        runs=day.get("runs"),
        vertical=day.get("vertical"),
        degraded=result.degraded,
        job_id=job_id,
    )
    metrics.counters.add({"inserted": "recap.written",
                          "refreshed": "recap.refreshed",
                          "unchanged": "recap.duplicateSuppressed"}[outcome])
    result.trace["recap"] = {
        "written": outcome != "unchanged",
        "outcome": outcome,
        "skierID": skier_id,
        "dayID": int(day_number),
        "resortID": int(resort),
        "runs": day.get("runs"),
        # 'unchanged' means another worker got there first with the same day, or this run saw
        # nothing new - the redelivery case. the job still succeeded; it just did not need to write.
        # 'refreshed' means the day had moved on since the stored copy and it has been brought up
        # to date, which is the thing a plain DO NOTHING could never do
        "reason": {"inserted": None,
                   "refreshed": "the day had more runs than the stored recap described",
                   "unchanged": "a recap for this skier-day already existed"}[outcome],
    }
    return result
