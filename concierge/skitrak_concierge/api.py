"""The concierge's HTTP front end: accept a question, hand back a job handle.

The sync/async boundary is this file. Everything here is milliseconds - validate, look in the
cache, insert a row, publish to RabbitMQ, return 202 - and nothing here ever waits for the model.
That is deliberate and it is the whole reason the service can be put in front of the assignment-3
pipeline without endangering it: a concierge request under a degraded model costs a queue slot and
a row, not a held connection.

    POST /concierge/ask          ask a question        -> 202 {jobId, statusUrl}, or 200 from cache
    POST /concierge/recap        end-of-day recap      -> 202, or 200 if already written
    GET  /concierge/jobs/{id}    poll                  -> status, and the answer once it is done
    GET  /concierge/jobs/{id}/stream   the same, as server-sent events
    GET  /concierge/metrics      latency percentiles, queue depth, breakers, token cost
    GET  /concierge/search       what retrieval returns for a query (for the report's screenshots)
    GET  /healthz                liveness

The one place a request is answered synchronously is a cache hit, which costs a dictionary lookup
and no model call at all. It is worth the special case: it turns the most common repeated question
into a sub-millisecond answer and takes it out of the cost model entirely.
"""

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import cache, config, jobqueue, llm, metrics, store
from .agent.loop import AgentRequest
from .agent.recap import _still_current as recap_still_current
from .retrieval.corpus import index
from .tools import skitrak as tools

app = FastAPI(title="SkiTrak concierge", version="1.0")

# the admission signal, re-read at most once a second and shared by every request in between.
# checking the database on every submit would put the busiest path behind a query, and the age of
# the oldest queued job does not change meaningfully inside a second
_admission = {"age_ms": 0.0, "checked": 0.0}


async def _open_breakers_safe() -> dict:
    """Which breakers any worker currently has open. Advisory, for the report and /metrics."""
    try:
        return await store.open_breakers()
    except Exception:
        return {}


async def _queue_too_far_behind() -> float:
    """0 if we should accept, otherwise how long the oldest queued job has been waiting.

    Shedding on *waiting time* rather than on queue depth is what makes this self-calibrating: a
    depth of 40 is fine with twenty workers and hopeless with one, but "the oldest job has been
    waiting 20 seconds" means the same thing in both cases.
    """
    if config.ADMISSION_MAX_QUEUE_WAIT_S <= 0:
        return 0.0
    now = time.monotonic()
    if now - _admission["checked"] > config.ADMISSION_SAMPLE_MS / 1000.0:
        try:
            _admission["age_ms"] = await store.oldest_queued_age_ms()
        except Exception:
            _admission["age_ms"] = 0.0      # never refuse traffic because the check itself failed
        _admission["checked"] = now
    age = _admission["age_ms"]
    return age if age > config.ADMISSION_MAX_QUEUE_WAIT_S * 1000 else 0.0


class Friend(BaseModel):
    skierID: int = Field(ge=1, le=100000)
    name: Optional[str] = Field(default=None, max_length=40)


class AskRequest(BaseModel):
    skierID: int = Field(ge=1, le=100000)
    question: str = Field(min_length=1, max_length=500)
    resortID: Optional[int] = Field(default=None, ge=1, le=10)
    dayID: Optional[int] = Field(default=None, ge=1, le=366)
    friend: Optional[Friend] = None


class RecapRequest(BaseModel):
    skierID: int = Field(ge=1, le=100000)
    resortID: Optional[int] = Field(default=None, ge=1, le=10)
    dayID: Optional[int] = Field(default=None, ge=1, le=366)
    # force a regeneration even if the stored copy still looks current. the freshness check below
    # makes this unnecessary in normal use; it exists for the case where the *wording* should change
    refresh: bool = False


@app.on_event("startup")
async def startup() -> None:
    index()                      # build the BM25 index now, not on the first request
    await store.open_pool()
    await jobqueue.connect()


@app.on_event("shutdown")
async def shutdown() -> None:
    await jobqueue.close()
    await store.close_pool()
    await tools.close_http_client()
    await llm.close()


async def _submit(payload: Dict[str, Any], idempotency_key: Optional[str],
                  request: Request) -> JSONResponse:
    """The common path: cache, row, publish, 202."""
    # admission control, before anything else costs us: if the backlog is already longer than a
    # skier would wait, say so now. A 503 in three milliseconds is a better answer than a correct
    # one in ninety seconds, and it is the only response that does not also spend five model calls
    # on something nobody will read
    behind_ms = await _queue_too_far_behind()
    if behind_ms:
        metrics.counters.add("jobs.shedAtAdmission")
        raise HTTPException(
            status_code=503,
            detail=f"concierge is behind by {behind_ms / 1000:.0f}s, try again shortly",
            headers={"Retry-After": str(max(1, int(behind_ms / 1000)))},
        )

    cached = cache.answers.get(_cache_key(payload))
    if cached is not None:
        metrics.counters.add("jobs.servedFromCache")
        return JSONResponse(status_code=200, content={
            "status": "done", "cached": True, "answer": cached["answer"],
            "degraded": cached.get("degraded", False), "cacheAgeS": cached.get("cacheAgeS"),
        })

    job_id, created = await store.create_job(payload, idempotency_key)
    if not created:
        # this idempotency key has been seen; hand back the original job rather than queueing a
        # second agent run for the same question. its real status goes back too - by the time a
        # client retries a submission the first one has often already finished, and telling it
        # "queued" would send it round the polling loop for an answer it could have had now
        metrics.counters.add("jobs.duplicateSubmission")
        existing = await store.get_job(job_id)
        body = {"jobId": job_id, "duplicate": True,
                "status": existing["status"] if existing else "queued",
                "statusUrl": str(request.url_for("get_job", job_id=job_id))}
        if existing and existing["status"] == "done":
            body["answer"] = existing["answer"]
            body["degraded"] = existing["degraded"]
            _remember_answer(existing)
        return JSONResponse(status_code=200, content=body)

    try:
        await jobqueue.publish(job_id, payload)
    except Exception as e:
        # ANY publish error means the job is NOT in the queue, so no worker will ever take it.
        # The row must not stay 'queued': admission control reads the oldest 'queued' row, and one
        # orphan row would make it refuse every request forever (found in test 6).
        #   QueueFull      -> the queue is at its cap, the workers are behind
        #   anything else  -> the broker is down or the connection broke
        queue_full = isinstance(e, jobqueue.QueueFull)
        reason = str(e) if queue_full else f"broker unavailable: {type(e).__name__}"
        try:
            await store.fail_job(job_id, reason)
        except Exception:
            # the database is failing too. The row stays 'queued'; the sweeper cleans it up later
            metrics.counters.add("jobs.failMarkFailed")
        metrics.counters.add("jobs.rejectedQueueFull" if queue_full else "jobs.rejectedBrokerDown")
        raise HTTPException(
            status_code=503,
            detail="concierge is busy, try again shortly" if queue_full
                   else "concierge queue is unavailable, try again shortly",
            headers={"Retry-After": "2"},
        ) from e
    metrics.counters.add("jobs.submitted")
    return JSONResponse(status_code=202, content={
        "jobId": job_id, "status": "queued",
        "statusUrl": str(request.url_for("get_job", job_id=job_id)),
        "streamUrl": str(request.url_for("stream_job", job_id=job_id)),
    })


def _cache_key(payload: Dict[str, Any]) -> str:
    return AgentRequest(
        skier_id=payload["skierID"],
        question=payload["question"],
        resort_id=payload.get("resortID"),
        day_id=payload.get("dayID"),
        friend=payload.get("friend"),
        agent=payload["agent"],
    ).cache_key()

def _remember_answer(job: Optional[Dict[str, Any]]) -> None:
    """Put a finished answer into THIS process's cache.

    The worker caches answers too, but in the worker's own memory, which the API can never read
    (problem 5: the 'answer from cache' path in _submit never fired). Every answer reaches the
    skier through the API - a poll, the stream, or a retried submit - so the API caches it here.

    Only real answers (not degraded), and only while the answer is younger than the cache TTL, so
    polling an old job again can't make an old answer look fresh.
    """
    if not job or job["status"] != "done" or job["degraded"] or not job.get("request"):
        return
    finished = job.get("finished_at")
    if finished is None:
        return
    age_s = (datetime.now(timezone.utc) - finished).total_seconds()
    if age_s > config.ANSWER_CACHE_TTL_S:
        return
    try:
        cache.answers.put(_cache_key(job["request"]), {"answer": job["answer"], "degraded": False})
    except Exception:
        metrics.counters.add("cache.rememberFailed")   # a cache problem must never fail a poll


@app.post("/concierge/ask")
async def ask(body: AskRequest, request: Request,
              idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")):
    payload = {
        "agent": "concierge",
        "skierID": body.skierID,
        "question": body.question,
        "resortID": body.resortID,
        "dayID": body.dayID,
        "friend": body.friend.model_dump() if body.friend else None,
    }
    return await _submit(payload, idempotency_key, request)


@app.post("/concierge/recap")
async def recap(body: RecapRequest, request: Request,
                idempotency_key: Optional[str] = Header(default=None, alias="Idempotency-Key")):
    from .agent.recap import QUESTION

    if body.resortID is not None and body.dayID is not None and not body.refresh:
        # already written: answer now - but only while it is still true. A day is not over because
        # a recap was written about it, so this path checks the skier's run count against the one
        # the stored recap describes before serving it. That check is a single tool call: no model,
        # no tokens, a few milliseconds, against the ~4 s and five model calls that regenerating
        # costs. It is the same function the worker uses, so both paths cannot disagree
        existing = await store.get_recap(body.skierID, body.dayID, body.resortID)
        if existing:
            fresh, runs_now = await recap_still_current(
                existing, body.skierID, body.resortID, body.dayID, None, None)
            if fresh:
                metrics.counters.add("jobs.recapAlreadyWritten")
                return JSONResponse(status_code=200, content={
                    "status": "done", "cached": True, "answer": existing["recap"],
                    "degraded": existing["degraded"],
                    "writtenAt": existing["created_at"].isoformat(),
                })
            metrics.counters.add("jobs.recapStale")

    payload = {
        "agent": "recap",
        "skierID": body.skierID,
        "question": QUESTION,
        "resortID": body.resortID,
        "dayID": body.dayID,
        "friend": None,
    }
    return await _submit(payload, idempotency_key, request)


@app.get("/concierge/jobs/{job_id}", name="get_job")
async def get_job(job_id: str):
    job = await store.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="no such job")
    _remember_answer(job)
    return _job_view(job)


def _job_view(job: Dict[str, Any]) -> Dict[str, Any]:
    view: Dict[str, Any] = {
        "jobId": str(job["job_id"]),
        "agent": job["agent"],
        "status": job["status"],
        "skierID": job["skier_id"],
        "submittedAt": job["submitted_at"].isoformat(),
        "elapsedMs": round(float(job["elapsed_ms"] or 0), 1),
        "attempts": job["attempts"],
    }
    if job["status"] in ("done", "failed"):
        view.update({
            "answer": job["answer"],
            "degraded": job["degraded"],
            "degradedReason": job["degraded_reason"],
            "worker": job["worker"],
            "result": job["result"],
        })
    return view


@app.get("/concierge/jobs/{job_id}/stream", name="stream_job")
async def stream_job(job_id: str, request: Request):
    """The same handle as server-sent events, for a caller that would rather be pushed to.

    It polls the job row rather than subscribing to anything: the result arrives from another
    process, the poll is one indexed primary-key read, and a push path would mean a second fanout
    exchange and a second subscription to keep alive for a job that lasts a few seconds. The
    tradeoff is up to one poll interval (at most 1 s) of extra latency at the end, which is small
    next to the model call the caller is waiting for.
    """
    # polling backoff (problem 9): start fast so a quick job still feels instant, then slow down -
    # 0.25 s, 0.35, 0.49, 0.69, 0.96, then every 1 s. A ~5 s job now costs ~8 database reads instead
    # of ~20, so many open streams can't use up the API's 8 database connections and starve /ask
    poll_s = 0.25
    poll_max_s = 1.0
    deadline_s = 120

    async def events():
        nonlocal poll_s
        waited = 0.0
        last_status = None
        while waited < deadline_s:
            if await request.is_disconnected():
                return
            metrics.counters.add("stream.polls")
            try:
                job = await store.get_job(job_id)
            except Exception:
                # the database hiccupped: keep the stream open and try again on the next tick,
                # instead of breaking the caller's connection with an error
                metrics.counters.add("stream.pollFailed")
                job = {"status": last_status} if last_status else None
                if job is None:
                    await asyncio.sleep(poll_s)
                    waited += poll_s
                    poll_s = min(poll_max_s, poll_s * 1.4)
                    continue
            if job is None:
                yield f"event: error\ndata: {json.dumps({'error': 'no such job'})}\n\n"
                return
            if job["status"] != last_status:
                last_status = job["status"]
                yield f"event: status\ndata: {json.dumps({'status': last_status})}\n\n"
            if job["status"] in ("done", "failed"):
                _remember_answer(job)
                yield f"event: result\ndata: {json.dumps(_job_view(job), default=str)}\n\n"
                return
            await asyncio.sleep(poll_s)
            waited += poll_s
            poll_s = min(poll_max_s, poll_s * 1.4)       # the next check waits a bit longer
        yield f"event: timeout\ndata: {json.dumps({'waitedSeconds': deadline_s})}\n\n"

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/concierge/metrics")
async def concierge_metrics():
    """Per process, like assignment 3's /metrics: the latency histograms and counters are this
    instance's. The queue section is not - it is read live from the broker and the job table, so it
    is the same number whichever instance is asked."""
    depth = await jobqueue.depth()
    counts = await store.job_counts()
    if depth is not None:
        metrics.queue_depth.record(depth, counts.get("running", 0))
    return metrics.snapshot(
        breakers={"llm": llm.breaker.snapshot()},
        extra={
            "process": "api",
            "queueNow": {"brokerDepth": depth, **counts,
                     "admissionWaitMs": round(_admission["age_ms"]),
                     "openBreakersFleetWide": await _open_breakers_safe(),
                     "sheddingAbove": config.ADMISSION_MAX_QUEUE_WAIT_S},
            "cache": cache.answers.stats(),
            "corpus": index().stats(),
            "config": {
                "planner": config.AGENT_PLANNER,
                "maxSteps": config.AGENT_MAX_STEPS,
                "llmTimeoutMs": config.LLM_TIMEOUT_MS,
                "toolTimeoutMs": config.TOOL_TIMEOUT_MS,
                "breakerFailures": config.BREAKER_FAILURES,
                "breakerOpenMs": config.BREAKER_OPEN_MS,
                "promptTokenBudget": config.PROMPT_TOKEN_BUDGET,
            },
        },
    )


@app.get("/concierge/search")
async def search(q: str, resort: Optional[int] = None, k: int = config.RETRIEVAL_K):
    """What retrieval returns for a query, with the scores. Not used by the agent - it is here so
    the retrieval step can be shown in the report without reading a job trace."""
    hits = index().search(q, k=min(k, 10), resort_id=resort, candidates=config.RETRIEVAL_CANDIDATES)
    return {
        "query": q, "resortID": resort, "corpus": index().stats(),
        "hits": [{"id": h.chunk.id, "score": h.score, "tokens": h.chunk.tokens,
                  "title": h.chunk.title, "text": h.chunk.text} for h in hits],
    }


@app.get("/healthz")
async def healthz(response: Response):
    depth = await jobqueue.depth()
    healthy = depth is not None
    response.status_code = 200 if healthy else 503
    return {"ok": healthy, "queueDepth": depth, "llmBreaker": llm.breaker.state}
