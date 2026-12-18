"""A stand-in for the assignment-3 HTTP services, for tests and for working without the fleet.

It answers the two endpoints the tools call - GET /skiers/{id}/stats and
GET /resorts/{id}/leaderboard - with the same JSON shapes, the same status codes and the same
failure vocabulary as the real ones (503 "database busy" for the bulkhead, 404 for a skier with no
stored swipes). It can also be told to fail, so the tool-level timeout, retry and breaker can be
tested without taking Postgres down.

    uvicorn tests.fake_skitrak:app --port 8080

The real thing runs in deployment/local/docker-compose.yml; this is for the fast loop.
"""

import asyncio
import random
from typing import Dict, List, Optional

from fastapi import FastAPI, Query, Response

app = FastAPI(title="fake SkiTrak")

# deterministic made-up data: skier -> resort-day rows, the shape SkierStats.of() returns
SKIERS: Dict[int, dict] = {}
RESORT_BOARD: Dict[tuple, List[dict]] = {}

faults = {"failRate": 0.0, "latencyMs": 0, "status": 503, "down": False}


def seed(skiers: int = 200, resort_id: int = 3, day_id: int = 1) -> None:
    rng = random.Random(6650)
    board = []
    for skier_id in range(1, skiers + 1):
        runs = rng.randint(4, 40)
        vertical = runs * rng.randint(150, 390)
        favorite = rng.randint(1, 40)
        SKIERS[skier_id] = {
            "skierID": skier_id,
            "totalRuns": runs,
            "totalVertical": vertical,
            "asOf": "2026-12-04T19:44:03.120Z",
            "days": [{
                "resortID": resort_id, "dayID": day_id, "runs": runs, "vertical": vertical,
                "lastActivity": "2026-12-04T19:44:03.120Z",
                "favoriteLift": favorite, "favoriteLiftRuns": max(2, runs // 4),
            }],
            "resortsVisited": [{"resortID": resort_id, "lastActivity": "2026-12-04T19:44:03.120Z"}],
        }
        board.append({"skierID": skier_id, "vertical": vertical, "runs": runs})
    board.sort(key=lambda row: (-row["vertical"], row["skierID"]))
    RESORT_BOARD[(resort_id, day_id)] = board


seed()


async def _maybe_fail() -> Optional[Response]:
    if faults["down"]:
        return Response(status_code=503, content='{"message":"database unavailable, try again"}',
                        media_type="application/json")
    if faults["latencyMs"]:
        await asyncio.sleep(faults["latencyMs"] / 1000.0)
    if faults["failRate"] and random.random() < faults["failRate"]:
        return Response(status_code=faults["status"], content='{"message":"database busy, try again"}',
                        media_type="application/json")
    return None


@app.post("/_faults")
async def set_faults(patch: dict):
    faults.update({k: v for k, v in patch.items() if k in faults})
    return faults


@app.get("/skiers/{skier_id}/stats")
async def stats(skier_id: int):
    failure = await _maybe_fail()
    if failure is not None:
        return failure
    skier = SKIERS.get(skier_id)
    if skier is None:
        return Response(status_code=404, content='{"message":"no swipes stored"}',
                        media_type="application/json")
    return skier


@app.get("/resorts/{resort_id}/leaderboard")
async def leaderboard(resort_id: int, day: int = 1, limit: int = 10, skier: str = Query(default="")):
    failure = await _maybe_fail()
    if failure is not None:
        return failure
    board = RESORT_BOARD.get((resort_id, day), [])
    top = [{"rank": i + 1, "skierID": row["skierID"], "vertical": row["vertical"], "runs": row["runs"]}
           for i, row in enumerate(board[:limit])]
    out = {"resortID": resort_id, "dayID": day, "limit": limit,
           "asOf": "2026-12-04T19:44:03.120Z", "top": top}
    if skier:
        standings = []
        for raw in skier.split(",")[:5]:
            skier_id = int(raw)
            position = next((i for i, row in enumerate(board) if row["skierID"] == skier_id), None)
            if position is None:
                standings.append({"skierID": skier_id, "found": False})
                continue
            row = board[position]
            above = board[position - 1]["vertical"] if position > 0 else None
            standings.append({
                "skierID": skier_id, "found": True, "rank": position + 1, "skiers": len(board),
                "runs": row["runs"], "vertical": row["vertical"],
                "lastActivity": "2026-12-04T19:44:03.120Z",
                "verticalToPassNext": None if above is None else above - row["vertical"] + 1,
            })
        out["standings"] = standings
    return out


@app.get("/healthz")
async def healthz():
    return {"ok": True, "skiers": len(SKIERS)}
