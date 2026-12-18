"""The overload control's decision function.

The saturation run showed the depth-only trigger had a real defect: p50 at 4 jobs/s (6,526 ms)
measured *worse* than at 6 jobs/s (5,338 ms), because the higher rate crossed the depth threshold
sooner and spent more of the run in cheap mode. Latency improving as load rises is the signature of
a control loop that reacts too late - every job that arrives before the threshold is crossed pays
full price.

Queue depth cannot fix that, because depth is a lagging indicator by construction. These tests pin
the leading one: arrivals measured against completions, which says a backlog is forming while it is
still small.
"""

import pytest

from skitrak_concierge import config
from skitrak_concierge.worker import pressure


def rates(arriving, serving, arrived=50):
    return {"arrivalPerSecond": arriving, "servicePerSecond": serving, "arrived": arrived}


def test_a_deep_queue_still_engages_the_cheap_planner():
    # the original trigger has to keep working: the predictive one is an addition, not a swap
    deep, predicted = pressure(config.ADAPTIVE_PLANNER_DEPTH + 5, rates(0, 0, arrived=0))
    assert deep is True


def test_arrivals_outrunning_completions_engages_it_while_the_queue_is_still_shallow():
    """The case the depth trigger misses entirely.

    Depth 2 is nothing - a depth-only control loop sees a healthy system. But 4 jobs/s arriving
    against 1.9/s being finished means the backlog is already being built, and every second spent
    waiting for depth to catch up is another two jobs that will pay full price.
    """
    deep, predicted = pressure(2, rates(4.0, 1.9))
    assert deep is False
    assert predicted is True


def test_keeping_up_does_not_engage_it():
    deep, predicted = pressure(2, rates(1.5, 1.9))
    assert (deep, predicted) == (False, False)


def test_a_rate_measured_from_too_few_arrivals_is_ignored():
    """Two arrivals and one completion is a ratio of 2.0 and means nothing.

    Without this guard the cheap planner would engage on arithmetic noise during idle periods -
    degrading answers for the first couple of requests after a quiet spell, which is the opposite
    of what the control loop is for.
    """
    deep, predicted = pressure(2, rates(2.0, 0.1, arrived=config.RATE_MIN_SAMPLES - 1))
    assert predicted is False


def test_a_stalled_worker_pool_counts_as_pressure():
    # nothing completing at all, jobs still arriving: the strongest possible signal
    deep, predicted = pressure(1, rates(3.0, 0.0))
    assert predicted is True


def test_the_predictive_trigger_can_be_turned_off(monkeypatch):
    monkeypatch.setattr(config, "PREDICTIVE_ADMISSION", False)
    deep, predicted = pressure(2, rates(10.0, 0.1))
    assert predicted is False, "the depth-only behaviour has to remain reachable for comparison"
