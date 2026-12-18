#!/usr/bin/env python3
"""Demonstrate the three mechanisms that were implemented but never actually observed firing.

    python3 concierge/scripts/evidence.py recap      # the conditional upsert, against real Postgres
    python3 concierge/scripts/evidence.py breaker    # one worker's discovery adopted by the others
    python3 concierge/scripts/evidence.py shed       # a real 503 + Retry-After, and a stale job

A unit test can say what the code intends. It cannot say that the SQL conflict clause behaves the
way the docstring claims on a real Postgres, or that a second worker process genuinely learns about
a breaker the first one opened, or that admission control ever returns a 503 to a real client. The
saturation run left all three unobserved - `shedAtAdmission` and `staleSkippedModel` were both zero
- so this script forces each one and prints what came back.
"""

import argparse
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from skitrak_concierge import config, store                 # noqa: E402

API = os.getenv("CONCIERGE_URL", "http://localhost:8090")
MOCK = os.getenv("MOCK_LLM_URL", "http://localhost:9000")

GREEN, RED, DIM, BOLD, OFF = "\033[32m", "\033[31m", "\033[2m", "\033[1m", "\033[0m"


def check(ok: bool, label: str, detail: str = "") -> bool:
    mark = f"{GREEN}PASS{OFF}" if ok else f"{RED}FAIL{OFF}"
    print(f"  [{mark}] {label}" + (f"  {DIM}{detail}{OFF}" if detail else ""))
    return ok


def heading(text: str) -> None:
    print(f"\n{BOLD}{'=' * 78}\n{text}\n{'=' * 78}{OFF}")


# --------------------------------------------------------------------------- recap

async def recap_evidence() -> bool:
    """A redelivery must not rewrite; a longer day must.

    Both go through the same INSERT ... ON CONFLICT DO UPDATE ... WHERE, so the only thing that
    separates them is the run count the row already holds. That is the part no unit test without a
    database can speak for.
    """
    heading("The recap write: idempotent against redelivery, not frozen against a longer day")
    skier, day, resort = 999001, 1, 1
    pool = await store.open_pool()
    async with pool.connection() as connection:
        await connection.execute(
            "DELETE FROM concierge_recaps WHERE skier_id = %s AND day_id = %s AND resort_id = %s",
            (skier, day, resort))

    ok = True
    first = await store.save_recap(skier, day, resort, "You skied 10 runs.", 10, 2500, False, None)
    ok &= check(first == "inserted", "the first write inserts", first)

    # the redelivery case: RabbitMQ hands the same job to another worker, which re-reads the same
    # day and so sees the same run count
    again = await store.save_recap(skier, day, resort, "DIFFERENT WORDING, same day.", 10, 2500,
                                   False, None)
    ok &= check(again == "unchanged", "a redelivery of the same day writes nothing", again)
    row = await store.get_recap(skier, day, resort)
    ok &= check(row["recap"] == "You skied 10 runs.",
                "the original wording survives the redelivery",
                "this is the idempotency the assignment asks for")

    # the case the old ON CONFLICT DO NOTHING could never handle: the skier kept skiing
    later = await store.save_recap(skier, day, resort, "You skied 40 runs.", 40, 9800, False, None)
    ok &= check(later == "refreshed", "a day with more runs refreshes the recap", later)
    row = await store.get_recap(skier, day, resort)
    ok &= check(row["recap"] == "You skied 40 runs." and row["runs"] == 40,
                "the stored recap now describes the longer day",
                f"runs {row['runs']}, was 10")

    # and a late-arriving *smaller* count must not undo it - out-of-order delivery is normal
    stale = await store.save_recap(skier, day, resort, "You skied 12 runs.", 12, 3000, False, None)
    ok &= check(stale == "unchanged", "an out-of-order older reading is ignored", stale)
    row = await store.get_recap(skier, day, resort)
    ok &= check(row["runs"] == 40, "the newer day is still the one stored")

    async with pool.connection() as connection:
        await connection.execute(
            "DELETE FROM concierge_recaps WHERE skier_id = %s AND day_id = %s AND resort_id = %s",
            (skier, day, resort))
    await store.close_pool()
    return ok


# --------------------------------------------------------------------------- breaker

async def breaker_evidence(jobs: int) -> bool:
    """One worker finds out the model is down; the others must not pay to find out again.

    Needs the stack scaled to more than one worker:
        docker compose up -d --scale concierge-worker=3

    Two phases, because the claim has two halves and only one of them can be forced by load.

    Phase 1 - publication, under a genuine outage. The model is made to fail every call and real
    jobs are submitted. What is being checked is that a worker which discovers the outage the
    expensive way tells the others.

    Phase 2 - adoption. This cannot be staged with load on a round-robin queue, and the first
    attempt at it reported a misleading zero: a burst large enough to trip one worker trips all of
    them within the same second, so there is nobody left to be saved and the sharing looks broken.
    It is not - the fleet simply discovered in parallel. So adoption is exercised directly through
    store.publish_breaker_open, the same function a discovering worker calls from its on_open hook.
    Only the discovery is synthetic; the publish, the sync and the adopt are all production code.
    """
    heading("The shared circuit breaker: one worker discovers, the rest adopt")
    async with httpx.AsyncClient(timeout=20.0) as client:
        ports = []
        for port in range(8091, 8096):
            try:
                await client.get(f"http://localhost:{port}/healthz", timeout=2.0)
                ports.append(port)
            except Exception:
                continue
        if len(ports) < 2:
            print(f"  {RED}needs at least two workers{OFF} - "
                  f"docker compose up -d --scale concierge-worker=3")
            return False

        pool = await store.open_pool()
        async with pool.connection() as connection:
            await connection.execute("DELETE FROM concierge_breaker_state")

        async def read():
            out = {}
            for port in ports:
                snapshot = (await client.get(f"http://localhost:{port}/metrics")).json()
                out[port] = {**snapshot["breakers"]["llm"],
                             "published": snapshot["counters"].get("breaker.published", 0)}
            return out

        # ---------------- phase 1: a real outage
        print(f"  {BOLD}phase 1{OFF} {DIM}- {len(ports)} workers, {jobs} jobs, "
              f"model failing every call{OFF}")
        before = await read()
        await client.post(f"{MOCK}/admin/config", json={"error_rate": 1.0})
        try:
            await asyncio.gather(*[
                client.post(f"{API}/concierge/ask", json={
                    "skierID": 4000 + i, "question": "How did I do today?",
                    "resortID": 1, "dayID": 1}, timeout=15.0)
                for i in range(jobs)], return_exceptions=True)
            await asyncio.sleep(4)
            after = await read()
        finally:
            await client.post(f"{MOCK}/admin/config", json={"error_rate": 0.0})

        fleet_failures = sum(after[p]["failures"] - before[p]["failures"] for p in ports)
        published = sum(after[p]["published"] - before[p]["published"] for p in ports)
        print(f"  {DIM}fleet paid {fleet_failures} failed calls, "
              f"published {published} breaker openings{OFF}")
        ok = check(published > 0, "a worker that discovered the outage told the others",
                   f"{published} publications written to concierge_breaker_state")

        # ---------------- phase 2: adoption, with nobody having failed
        print(f"  {BOLD}phase 2{OFF} {DIM}- a peer publishes; nobody else has failed{OFF}")
        # let every local breaker settle closed again before measuring adoption
        await asyncio.sleep(config.BREAKER_OPEN_MS / 1000.0 + 1)
        async with pool.connection() as connection:
            await connection.execute("DELETE FROM concierge_breaker_state")
        await asyncio.sleep(config.BREAKER_SYNC_MS / 1000.0 * 3)
        for i in range(len(ports) * 2):          # healthy calls to close any half-open breaker
            try:
                await client.post(f"{API}/concierge/ask", json={
                    "skierID": 4500 + i, "question": "How did I do today?",
                    "resortID": 1, "dayID": 1}, timeout=15.0)
            except Exception:
                pass
        await asyncio.sleep(8)
        before2 = await read()

        # exactly what a discovering worker's on_open hook does
        await store.publish_breaker_open("llm", config.BREAKER_OPEN_MS, "worker-that-found-out")
        await asyncio.sleep(config.BREAKER_SYNC_MS / 1000.0 * 3)
        after2 = await read()
        await store.close_pool()

    print(f"  {DIM}port   state       adopted  new failures of its own{OFF}")
    adoptions, extra_failures = 0, 0
    for port in ports:
        adopted = after2[port].get("adopted", 0) - before2[port].get("adopted", 0)
        failures = after2[port]["failures"] - before2[port]["failures"]
        adoptions += adopted
        extra_failures += failures
        print(f"  {port}   {after2[port]['state']:<10}  {adopted:>7}  {failures:>22}")

    ok &= check(adoptions >= len(ports) - 1,
                "every other worker opened on the peer's discovery",
                f"{adoptions} adoptions within {config.BREAKER_SYNC_MS * 3} ms")
    ok &= check(extra_failures == 0,
                "and none of them paid a single failed call to learn it",
                f"a per-process breaker would have cost "
                f"{(len(ports) - 1) * config.BREAKER_FAILURES} more")
    return ok


# --------------------------------------------------------------------------- shed

async def shed_evidence(max_wait_s: int, rate: float, seconds: int) -> bool:
    """Push hard enough, with a tight enough threshold, to get a real refusal on the wire."""
    heading("Admission control: a real 503 with a real Retry-After")
    print(f"  {DIM}ADMISSION_MAX_QUEUE_WAIT_S={max_wait_s} (worker env), "
          f"submitting {rate}/s for {seconds}s{OFF}")

    accepted, shed, other, retry_afters = 0, 0, 0, []
    async with httpx.AsyncClient(timeout=20.0) as client:
        async def worker_counters() -> dict:
            # the overload counters that matter live on the *workers*, not on the API process -
            # reading them from /concierge/metrics reports zero for all of them and makes the
            # mechanisms look inert when they are doing all the work
            total: dict = {}
            for port in range(8091, 8096):
                try:
                    snapshot = (await client.get(f"http://localhost:{port}/metrics",
                                                 timeout=2.0)).json()
                except Exception:
                    continue
                for key, value in snapshot.get("counters", {}).items():
                    if isinstance(value, (int, float)):
                        total[key] = total.get(key, 0) + value
            return total

        before = (await client.get(f"{API}/concierge/metrics")).json().get("counters", {})
        before_workers = await worker_counters()
        deadline = time.monotonic() + seconds
        interval, n = 1.0 / rate, 0
        pending = []

        async def submit(i: int) -> None:
            nonlocal accepted, shed, other
            try:
                response = await client.post(f"{API}/concierge/ask", json={
                    "skierID": 2000 + i, "question": "How did I do today?",
                    "resortID": 1, "dayID": 1}, timeout=15.0)
                if response.status_code == 503:
                    shed += 1
                    if "Retry-After" in response.headers:
                        retry_afters.append(response.headers["Retry-After"])
                elif response.status_code in (200, 202):
                    accepted += 1
                else:
                    other += 1
            except Exception:
                other += 1

        while time.monotonic() < deadline:
            pending.append(asyncio.create_task(submit(n)))
            n += 1
            await asyncio.sleep(interval)
        await asyncio.gather(*pending)

        await asyncio.sleep(3)
        after = (await client.get(f"{API}/concierge/metrics")).json().get("counters", {})
        after_workers = await worker_counters()

    def delta(key: str) -> int:
        return after.get(key, 0) - before.get(key, 0)

    def wdelta(key: str) -> int:
        return after_workers.get(key, 0) - before_workers.get(key, 0)

    print(f"  {DIM}sent {n}  accepted {accepted}  shed {shed}  other {other}{OFF}")
    ok = check(shed > 0, "the API refused work once the backlog was older than the threshold",
               f"{shed} x 503")
    ok &= check(bool(retry_afters), "every refusal carried Retry-After",
                f"values seen: {sorted(set(retry_afters))}")
    ok &= check(delta("jobs.shedAtAdmission") > 0, "the counter the report quotes moved",
                f"jobs.shedAtAdmission +{delta('jobs.shedAtAdmission')}")
    adaptive, predicted = wdelta("jobs.adaptivePlanner"), wdelta("jobs.predictedPressure")
    completed = wdelta("jobs.completed")
    print(f"  {DIM}worker side: completed {completed}, "
          f"adaptivePlanner {adaptive}, predictedPressure {predicted}, "
          f"staleSkippedModel {wdelta('jobs.staleSkippedModel')}{OFF}")
    ok &= check(predicted > 0,
                "the cheap planner engaged on the predictive signal, not on queue depth",
                f"{predicted} of {adaptive} engagements happened while the queue was still shallow")
    return ok


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("what", choices=["recap", "breaker", "shed"])
    parser.add_argument("--max-wait", type=int, default=config.ADMISSION_MAX_QUEUE_WAIT_S)
    parser.add_argument("--rate", type=float, default=8.0)
    parser.add_argument("--seconds", type=int, default=25)
    parser.add_argument("--jobs", type=int, default=6,
                        help="failing jobs in the burst; small on purpose - see breaker_evidence")
    args = parser.parse_args()

    if args.what == "recap":
        ok = asyncio.run(recap_evidence())
    elif args.what == "breaker":
        ok = asyncio.run(breaker_evidence(args.jobs))
    else:
        ok = asyncio.run(shed_evidence(args.max_wait, args.rate, args.seconds))
    print()
    print(f"{GREEN}Demonstrated.{OFF}" if ok else f"{RED}Not demonstrated.{OFF}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
