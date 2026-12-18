"""A small TTL cache of answers, in each process.

It earns its place twice over. Under load it is the cheapest line in the cost model: two skiers
asking the same question of the same resort-day inside the TTL cost one model call, not two, and
the recap agent in particular is asked the same thing repeatedly. And when the breaker is open it
is the *first* fallback the agent reaches for - a slightly stale real answer reads better than a
freshly generated plain one.

Deliberately per-process and not shared. A shared cache would hit more often, but it would be
another network call on the path of a request that is already waiting on a model, and another
component on a fleet that has no spare instance. The cost of that choice is that the hit rate falls
as instances are added, which the report states rather than hides.

Stale entries are kept until they are evicted rather than deleted on expiry, so `get(stale_ok=True)`
can still find one when the model is down. That is the difference between a cache and a fallback
store, and it is why the TTL check is at read time.
"""

import time
from collections import OrderedDict
from typing import Any, Dict, Optional, Tuple

from . import config, metrics


class AnswerCache:
    def __init__(self, ttl_s: int, capacity: int) -> None:
        self.ttl_s = ttl_s
        self.capacity = capacity
        self._entries: "OrderedDict[str, Tuple[float, Dict[str, Any]]]" = OrderedDict()

    def get(self, key: str, stale_ok: bool = False) -> Optional[Dict[str, Any]]:
        entry = self._entries.get(key)
        if entry is None:
            metrics.counters.add("cache.miss")
            return None
        stored_at, value = entry
        age = time.time() - stored_at
        if age > self.ttl_s and not stale_ok:
            metrics.counters.add("cache.expired")
            return None
        self._entries.move_to_end(key)
        metrics.counters.add("cache.staleHit" if age > self.ttl_s else "cache.hit")
        return {**value, "cacheAgeS": round(age, 1), "stale": age > self.ttl_s}

    def put(self, key: str, value: Dict[str, Any]) -> None:
        self._entries[key] = (time.time(), value)
        self._entries.move_to_end(key)
        while len(self._entries) > self.capacity:
            self._entries.popitem(last=False)

    def stats(self) -> Dict[str, Any]:
        return {"entries": len(self._entries), "capacity": self.capacity, "ttlSeconds": self.ttl_s}


answers = AnswerCache(config.ANSWER_CACHE_TTL_S, config.ANSWER_CACHE_MAX)
