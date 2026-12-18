"""The tools the agent can call: the two assignment-3 HTTP services, and local retrieval.

The HTTP ones are thin on purpose. They turn the service's JSON into the smallest structure that
can answer the question (`summary`), and they keep the full response in `data` for the trace,
because the model never needs the whole document and the context budget could not afford it
anyway - a stats response for a skier with ten resort-days is already larger than the entire
prompt budget.

The error mapping is the part that matters for resilience. The assignment-3 services distinguish
their failures and the tools have to preserve that distinction, because it decides whether a retry
is useful:

    503 "database busy"     the bulkhead - every Hikari connection is in use. transient, back off.
    503 "database unavailable"  Postgres is down. transient, but it will keep failing: this is what
                            trips the breaker, and the breaker is what stops the agent retrying a
                            dead database once per job for the rest of the run.
    404                     not a failure at all: the skier has no stored swipes yet, or the
                            write-behind has not caught up. a real answer, returned as found=false.
    400                     our bug. permanent, never retried, does not count towards the breaker.
"""

import asyncio
from typing import Any, Dict, List, Optional

import httpx

from .. import config
from ..resilience import PermanentError, TransientError
from ..retrieval.corpus import index
from .base import Tool, ToolResult

_client: Optional[httpx.AsyncClient] = None
_client_lock = asyncio.Lock()


async def http_client() -> httpx.AsyncClient:
    """One connection pool per process, shared by every tool call.

    Not a new client per call: the SkiTrak servers sit behind an ALB, and a fresh TCP plus TLS
    handshake for every tool call would add more latency than the query itself takes.
    """
    global _client
    if _client is None:
        async with _client_lock:
            if _client is None:
                _client = httpx.AsyncClient(
                    base_url=config.SKITRAK_BASE_URL,
                    timeout=httpx.Timeout(
                        config.TOOL_TIMEOUT_MS / 1000.0,
                        connect=config.TOOL_CONNECT_TIMEOUT_MS / 1000.0,
                    ),
                    limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
                    headers={"Accept": "application/json"},
                )
    return _client


async def close_http_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None


async def _get(path: str, params: Dict[str, Any], key: str) -> httpx.Response:
    client = await http_client()
    try:
        return await client.get(path, params=params, headers={"Idempotency-Key": key})
    except httpx.TimeoutException as e:
        raise TransientError(f"timeout calling {path}") from e
    except httpx.HTTPError as e:
        raise TransientError(f"transport error calling {path}: {e}") from e


def _raise_for_status(response: httpx.Response, path: str) -> None:
    status = response.status_code
    if status < 400 or status == 404:
        return
    if status == 429:
        retry_after = response.headers.get("Retry-After")
        raise TransientError(f"{path} rate limited", status,
                             int(float(retry_after) * 1000) if retry_after else None)
    if status >= 500:
        raise TransientError(f"{path} returned {status}: {response.text[:200]}", status)
    raise PermanentError(f"{path} returned {status}: {response.text[:200]}", status)


class SkierStatsTool(Tool):
    name = "get_skier_stats"
    description = (
        "The skier's own day: runs, vertical and favourite lift per resort and day, plus their "
        "totals. Reads the SkiTrak stats API, which is written by the write-behind consumer, so it "
        "trails the live leaderboard slightly; the asOf timestamp says how fresh it is."
    )
    parameters = {
        "type": "object",
        "properties": {
            "skierID": {"type": "integer", "description": "the skier to look up, 1-100000"},
            "resortID": {"type": "integer", "description": "optional: which resort-day to report on"},
            "dayID": {"type": "integer", "description": "optional: which day to report on"},
            "after": {"type": "string", "description": "optional eventId to wait for (read-your-own-writes)"},
        },
        "required": ["skierID"],
    }

    async def call(self, arguments: Dict[str, Any], key: str) -> ToolResult:
        skier_id = int(arguments["skierID"])
        params: Dict[str, Any] = {}
        if arguments.get("after"):
            params["after"] = arguments["after"]
        path = f"/skiers/{skier_id}/stats"
        response = await _get(path, params, key)
        _raise_for_status(response, path)

        if response.status_code == 404:
            # a real answer, not a failure: this skier has no stored swipes for the season yet
            return ToolResult(self.name, True, arguments, data={},
                              summary={"skierID": skier_id, "found": False})
        body = response.json()
        return ToolResult(self.name, True, arguments, data=body,
                          summary=self._summarise(body, arguments))

    @staticmethod
    def _summarise(body: Dict[str, Any], arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Totals, plus the one resort-day the question is about.

        Which day that is: the one the caller asked for, else the most recently active one. A skier
        in this dataset can have up to ten resort-days and the prompt has room for one.
        """
        days: List[Dict[str, Any]] = body.get("days") or []
        chosen = None
        resort_id, day_id = arguments.get("resortID"), arguments.get("dayID")
        if resort_id is not None:
            for day in days:
                if day["resortID"] == int(resort_id) and (day_id is None or day["dayID"] == int(day_id)):
                    chosen = day
                    break
        if chosen is None and days:
            chosen = max(days, key=lambda d: d.get("lastActivity") or "")
        summary: Dict[str, Any] = {
            "skierID": body.get("skierID"),
            "found": True,
            "totalRuns": body.get("totalRuns"),
            "totalVertical": body.get("totalVertical"),
            "asOf": body.get("asOf"),
            "resortDays": len(days),
            "resortsVisited": [r["resortID"] for r in (body.get("resortsVisited") or [])],
        }
        if chosen is not None:
            summary["day"] = {
                "resortID": chosen.get("resortID"),
                "dayID": chosen.get("dayID"),
                "runs": chosen.get("runs"),
                "vertical": chosen.get("vertical"),
                "favoriteLift": chosen.get("favoriteLift"),
                "favoriteLiftRuns": chosen.get("favoriteLiftRuns"),
            }
        return summary


class ResortLeaderboardTool(Tool):
    name = "get_resort_leaderboard"
    description = (
        "Standings for one resort on one day: the top skiers by vertical, and - for the skiers named "
        "in skierIDs - their rank, their vertical, and how much more vertical would put them past "
        "the skier directly above. Use it to answer 'where am I' and 'how do I beat my friend'."
    )
    parameters = {
        "type": "object",
        "properties": {
            "resortID": {"type": "integer", "description": "the resort, 1-10"},
            "dayID": {"type": "integer", "description": "the day, default 1"},
            "limit": {"type": "integer", "description": "how many of the top to return, default 10"},
            "skierIDs": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "up to 5 skiers to report placings for - the asker and any friends named",
            },
        },
        "required": ["resortID"],
    }

    async def call(self, arguments: Dict[str, Any], key: str) -> ToolResult:
        resort_id = int(arguments["resortID"])
        params: Dict[str, Any] = {
            "day": int(arguments.get("dayID") or 1),
            "limit": min(int(arguments.get("limit") or 10), 100),
        }
        skiers = [int(s) for s in (arguments.get("skierIDs") or [])][:5]
        if skiers:
            params["skier"] = ",".join(str(s) for s in skiers)
        path = f"/resorts/{resort_id}/leaderboard"
        response = await _get(path, params, key)
        _raise_for_status(response, path)
        body = response.json()

        top = body.get("top") or []
        return ToolResult(self.name, True, arguments, data=body, summary={
            "resortID": body.get("resortID"),
            "dayID": body.get("dayID"),
            "asOf": body.get("asOf"),
            # three is enough to say "the leader has X and second has Y"; the prompt budget cannot
            # take ten rows and the skier does not care about tenth place
            "top": [{"rank": e["rank"], "skierID": e["skierID"], "vertical": e["vertical"]} for e in top[:3]],
            "standings": body.get("standings") or [],
        })


class ResortInfoTool(Tool):
    name = "search_resort_info"
    description = (
        "Search the resort-information corpus - lift descriptions, what each lift serves, trail "
        "difficulty, opening hours, night skiing, snow and crowding. Returns the best-matching "
        "passages. Always pass resortID when it is known."
    )
    parameters = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "what to look up, in the skier's own words"},
            "resortID": {"type": "integer", "description": "confine the search to one resort"},
            "k": {"type": "integer", "description": f"passages to return, default {config.RETRIEVAL_K}"},
        },
        "required": ["query"],
    }

    async def call(self, arguments: Dict[str, Any], key: str) -> ToolResult:
        query = str(arguments.get("query") or "")
        resort_id = arguments.get("resortID")
        k = int(arguments.get("k") or config.RETRIEVAL_K)
        hits = index().search(
            query,
            k=min(k, 8),
            resort_id=int(resort_id) if resort_id is not None else None,
            candidates=config.RETRIEVAL_CANDIDATES,
        )
        # the chunks themselves are not put in `summary`: context.py decides how many of them fit
        # the retrieval share of the budget, and it needs the chunk objects to do that
        return ToolResult(self.name, True, arguments,
                          data={"hits": [{"id": h.chunk.id, "score": h.score} for h in hits]},
                          summary={"query": query, "resortID": resort_id, "chunks": [h.chunk.id for h in hits]})


STATS = SkierStatsTool()
LEADERBOARD = ResortLeaderboardTool()
RESORT_INFO = ResortInfoTool()

ALL = [STATS, LEADERBOARD, RESORT_INFO]
BY_NAME = {tool.name: tool for tool in ALL}


def schemas() -> List[Dict[str, Any]]:
    """The `tools` array for a chat-completions request."""
    return [tool.schema() for tool in ALL]
