"""A recap is idempotent against redelivery, but it must not be frozen.

The original design returned a stored recap unconditionally, which is right for the case it was
written for - RabbitMQ redelivers a job when a worker dies mid-run, and the skier must not get two
differently-worded recaps for one day - and wrong for the case nobody had thought about: a day is
not over because a recap was written about it. A recap generated at noon kept claiming "26 runs"
after the skier took another thirty.

These tests pin down the distinction: *more runs than the stored copy describes* means regenerate,
anything else means serve what we have. They exercise the decision; the SQL that enforces the same
rule at the write is checked against a real Postgres by scripts/verify.py, since the conflict
clause is the part a unit test with no database cannot speak for.
"""

import pytest

from skitrak_concierge.agent import recap as recap_agent
from skitrak_concierge.tools import skitrak as tools
from skitrak_concierge.tools.base import ToolRunner


async def _runs_now(skier_id=42, resort_id=3, day_id=1):
    result = await ToolRunner("probe", {}).invoke(
        tools.STATS, {"skierID": skier_id, "resortID": resort_id, "dayID": day_id})
    return result.summary["day"]["runs"]


def _stored(runs):
    return {"runs": runs, "recap": "...", "degraded": False}


@pytest.mark.asyncio
async def test_a_stored_recap_is_served_while_the_day_still_matches_it(fake_services):
    runs = await _runs_now()
    fresh, _ = await recap_agent._still_current(_stored(runs), 42, 3, 1, None, None)
    assert fresh is True, "same day, same runs: serve the stored copy and pay no model call"


@pytest.mark.asyncio
async def test_a_recap_is_regenerated_once_the_skier_has_skied_more(fake_services):
    runs = await _runs_now()
    fresh, runs_now = await recap_agent._still_current(_stored(runs - 5), 42, 3, 1, None, None)
    assert fresh is False, "the day moved on: the stored recap now understates it"
    assert runs_now == runs


@pytest.mark.asyncio
async def test_a_redelivered_identical_run_is_not_treated_as_an_update(fake_services):
    """The idempotency the assignment asks for, kept intact by the same comparison.

    A redelivered job re-reads the same day, so it compares equal rather than greater - which is
    why the refresh rule can be 'strictly more runs' and need no separate flag to tell a retry
    apart from a genuinely later run.
    """
    runs = await _runs_now()
    for _ in range(3):
        fresh, _ = await recap_agent._still_current(_stored(runs), 42, 3, 1, None, None)
        assert fresh is True


@pytest.mark.asyncio
async def test_it_fails_fresh_when_the_stats_service_is_down(fake_services):
    """Never turn a dependency outage into a regeneration storm.

    If the freshness check cannot be made, the stored recap is served. Regenerating would need the
    very service that is unavailable, so the alternative is not a better recap - it is a degraded
    one, produced expensively, during an incident.
    """
    fake_services["fake_skitrak"].faults["down"] = True
    fresh, runs_now = await recap_agent._still_current(_stored(10), 42, 3, 1, None, None)
    assert fresh is True
    assert runs_now is None


@pytest.mark.asyncio
async def test_a_recap_with_no_recorded_run_count_is_left_alone(fake_services):
    # nothing to compare against: an older row written before runs were stored
    fresh, _ = await recap_agent._still_current(_stored(None), 42, 3, 1, None, None)
    assert fresh is True
