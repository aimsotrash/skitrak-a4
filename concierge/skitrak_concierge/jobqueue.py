"""The async boundary: RabbitMQ between the API and the agent workers.

This is the piece requirement 1 is about. A concierge request is a multi-second agent run - up to
four model calls, each of which can take seconds and sometimes fifteen - and holding an HTTP
request thread open for it is how one slow dependency becomes an outage of everything else on the
server. So POST /concierge/ask writes a row, publishes a message and returns 202 with a job handle
in single-digit milliseconds; a worker does the run; the caller polls or streams the result.

The queue is RabbitMQ and not an in-process asyncio queue because the fleet already runs three
brokers, because depth is then a broker statistic the existing monitoring scripts can sample, and
because a job that a worker takes and dies with is redelivered rather than lost. It is declared
with the same settings as the swipe queues in server-v3 Topology.java:

    durable                 it survives a broker restart
    x-max-length            bounded, with x-overflow=reject-publish, so when the workers cannot
                            keep up the *publisher* is told (the API returns 503) instead of the
                            broker silently dropping the oldest job. A skier who is told "busy,
                            try again" has been served better than one whose job vanished.
    publisher confirms      the API only returns a job handle once the broker has the message

Redelivery is where the idempotency work pays off: a redelivered job re-runs the agent, and the
recap's ON CONFLICT DO NOTHING (store.save_recap) is what keeps the second run from writing a
second recap.
"""

import asyncio
import json
import random
import time
from typing import Any, Awaitable, Callable, Dict, Optional

import aio_pika

from . import config, metrics

_connection: Optional[aio_pika.abc.AbstractRobustConnection] = None
_channel: Optional[aio_pika.abc.AbstractChannel] = None
# the queue our consumer lives on. aio-pika's robust channel remembers queues only through WEAK
# references, so if nothing else keeps this object alive Python deletes it, and after a broker
# restart the channel has no queue to restore the consumer on (found in test 7: the channel came
# back with prefetch 8 but 0 consumers). Holding it here is what lets the consumer come back.
_consumer_queue: Optional[aio_pika.abc.AbstractQueue] = None
# two callers at start-up must not open two connections at the same time
_connect_lock = asyncio.Lock()
# backoff before a failed job is given back to the queue (problem 3: 920 instant redeliveries for
# 10 jobs while the database was down). It doubles with every failure in a row - 0.5, 1, 2, 4, 8 s
# up to 10 s - and drops back to fast as soon as one job succeeds.
REQUEUE_BASE_S = 0.5
REQUEUE_MAX_S = 10.0
_failures = 0          # failures in a row, in this worker process
_consumer_tag: Optional[str] = None     # our consumer's id at RabbitMQ, needed to cancel it
_in_flight = 0                          # jobs this worker is holding right now


def _backoff_s(failures: int) -> float:
    """How long to wait before giving a failed job back: doubling, capped, with a little randomness."""
    delay = min(REQUEUE_MAX_S, REQUEUE_BASE_S * (2 ** min(failures - 1, 10)))
    # "jitter": a random 50-100% of the delay, so 8 jobs that failed together don't all come back
    # at the same instant and hit the database together the moment it returns
    return delay * random.uniform(0.5, 1.0)

QUEUE_ARGUMENTS = {
    "x-max-length": config.CONCIERGE_QUEUE_MAX,
    "x-overflow": "reject-publish",
}


def url() -> str:
    return (f"amqp://{config.RABBIT_USER}:{config.RABBIT_PASS}"
            f"@{config.RABBIT_HOST}:{config.RABBIT_PORT}/")


async def connect() -> aio_pika.abc.AbstractChannel:
    """Open the robust connection and the channel ONCE, and keep them.

    aio-pika reconnects a robust connection by itself and then restores the channel, its prefetch,
    the queue and the consumer. The old version opened a brand-new connection whenever the channel
    looked closed - which is exactly how it looks WHILE aio-pika is reconnecting - so every caller
    during an outage replaced the connection the consumer lived on (problem 4). Now a connection is
    only made if there has never been one (or the very first attempt failed).
    """
    global _connection, _channel
    async with _connect_lock:
        if _connection is None:
            _connection = await aio_pika.connect_robust(url(), timeout=5)
        # a new channel only if there is none, or if this one was closed by a channel-level error
        # while the connection itself is fine (aio-pika usually reopens it, this is a safety net).
        # While the connection is down we still leave everything alone, so aio-pika can restore
        # the consumer when it reconnects (problem 4)
        if _channel is None or (_channel.is_closed and not _connection.is_closed):
            # publisher confirms on, so publish() does not return until the broker has the message
            _channel = await _connection.channel(publisher_confirms=True)
            await _channel.declare_queue(config.CONCIERGE_QUEUE, durable=True, arguments=QUEUE_ARGUMENTS)
    return _channel


async def close() -> None:
    global _connection, _channel, _consumer_queue
    if _connection is not None:
        await _connection.close()
        _connection, _channel, _consumer_queue = None, None, None

class QueueFull(Exception):
    """The broker rejected the publish: the queue is at x-max-length. The API answers 503."""


class BrokerUnavailable(Exception):
    """The connection to RabbitMQ is down and aio-pika is reconnecting. The API answers 503."""


async def publish(job_id: str, payload: Dict[str, Any]) -> None:
    channel = await connect()
    if channel.is_closed:
        # fail fast: while aio-pika is reconnecting, a publish would sit and wait for the broker
        metrics.counters.add("queue.brokerDown")
        raise BrokerUnavailable("broker connection is down, reconnecting")
    message = aio_pika.Message(
        body=json.dumps({"jobId": job_id, **payload}).encode(),
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        message_id=job_id,
        content_type="application/json",
    )
    try:
        # the outer wait_for limits the WHOLE publish (including any wait for the connection),
        # so an API request can never hang on the broker for more than 3 s
        await asyncio.wait_for(
            channel.default_exchange.publish(message, routing_key=config.CONCIERGE_QUEUE, timeout=2),
            timeout=3,
        )
    except aio_pika.exceptions.DeliveryError as e:
        metrics.counters.add("queue.rejected")
        raise QueueFull(f"concierge queue is full: {e}") from e
    except asyncio.TimeoutError as e:
        # a full queue answers at once with a nack (DeliveryError above); no confirm in 3 s means
        # the broker itself is struggling, so this counts as "broker unavailable", not "queue full"
        metrics.counters.add("queue.publishTimeout")
        raise BrokerUnavailable("broker did not confirm the publish in time") from e
    metrics.counters.add("queue.published")


async def depth() -> Optional[int]:
    """How many jobs are waiting, straight from the broker.

    A passive declare, so it reports the queue without changing it. This is the number the
    queue-depth graph in the report is made of, sampled once a second by the worker.
    """
    try:
        channel = await connect()
        if channel.is_closed:
            return None                  # reconnecting: report "unknown" instead of waiting
        queue = await asyncio.wait_for(
            channel.declare_queue(config.CONCIERGE_QUEUE, durable=True,
                                  arguments=QUEUE_ARGUMENTS, passive=True),
            timeout=2,
        )
        return queue.declaration_result.message_count
    except Exception:
        return None


async def consume(handler: Callable[[Dict[str, Any], int], Awaitable[bool]],
                  prefetch: int = None) -> aio_pika.abc.AbstractQueue:
    """Start consuming. `handler(payload, redelivery_count) -> keep` decides the ack.

    Returning True acks the job - it is finished, however it finished, including when it finished
    by falling back. Returning False nacks it without requeueing; the worker only does that once a
    job has used up its attempts. A message that cannot be read is dropped (problem 7), and a job
    whose handler crashes is given back only after a backoff (problem 3).
    """
    global _consumer_queue, _consumer_tag
    channel = await connect()
    await channel.set_qos(prefetch_count=prefetch or config.WORKER_PREFETCH)
    queue = await channel.declare_queue(config.CONCIERGE_QUEUE, durable=True, arguments=QUEUE_ARGUMENTS)

    async def on_message(message: aio_pika.abc.AbstractIncomingMessage) -> None:
        global _failures, _in_flight

        # 1. read the message. One we cannot read is a "poison" message: it will never work, so it
        #    is dropped instead of blocking a prefetch slot or looping forever (problem 7)
        try:
            payload = json.loads(message.body)
            if not isinstance(payload, dict) or not payload.get("jobId"):
                raise ValueError("message has no jobId")
        except Exception as e:
            metrics.counters.add("queue.poisonDropped")
            print(f"[jobqueue] dropped unreadable message: {type(e).__name__}: {e}", flush=True)
            await message.nack(requeue=False)
            return

        # NEW: count the job as "in flight" until we have acked or nacked it, so a graceful
        # shutdown knows how many jobs it still has to wait for (problem 8)
        _in_flight += 1
        try:
            redelivered = 1 if message.redelivered else 0
            if redelivered:
                metrics.counters.add("queue.redelivered")

            # 2. run the job
            try:
                keep = await handler(payload, redelivered)
            except Exception as e:
                # an error the handler could not deal with - almost always the database being down.
                # Give the job back, but WAIT first (problem 3). While we wait the message stays
                # with us, so with prefetch 8 at most 8 jobs are waiting here
                _failures += 1
                delay = _backoff_s(_failures)
                metrics.counters.add("queue.requeued")
                print(f"[jobqueue] job {payload['jobId']} failed ({type(e).__name__}); "
                      f"giving it back in {delay:.1f}s (failure {_failures} in a row)", flush=True)
                await asyncio.sleep(delay)
                await message.nack(requeue=True)
                return

            _failures = 0                # a job got through: the next failure starts fast again
            if keep:
                await message.ack()
            else:
                await message.nack(requeue=False)
        finally:
            _in_flight -= 1              # NEW: done with this one, whatever happened

    _consumer_queue = queue          # keep a strong reference - see the note at the top of the file
    _consumer_tag = await queue.consume(on_message)      # NEW: remember the tag to cancel it later
    return queue


def is_consuming() -> bool:
    """For the worker's /healthz: do we have a consumer, and is its channel open right now?"""
    return _consumer_queue is not None and _channel is not None and not _channel.is_closed


def in_flight() -> int:
    """How many jobs this worker is holding right now."""
    return _in_flight


async def stop_consuming() -> None:
    """Graceful shutdown, step 1: tell RabbitMQ to send us no more jobs.

    The jobs we already hold carry on and can still be acked - cancelling a consumer does not close
    the channel. After this, is_consuming() is False, so /healthz says 503.
    """
    global _consumer_queue, _consumer_tag
    if _consumer_queue is not None and _consumer_tag is not None:
        try:
            await asyncio.wait_for(_consumer_queue.cancel(_consumer_tag), timeout=3)
        except Exception:
            pass        # the broker may already be gone; drain() below still waits for our jobs
    _consumer_queue, _consumer_tag = None, None


async def drain(timeout_s: float) -> bool:
    """Graceful shutdown, step 2: wait until the jobs we hold are finished, or the time is up.

    Returns True if everything finished. A job still running when we give up is simply never acked,
    so RabbitMQ hands it to another worker: nothing is lost, it only runs again.
    """
    deadline = time.monotonic() + timeout_s
    while _in_flight > 0 and time.monotonic() < deadline:
        await asyncio.sleep(0.2)
    return _in_flight == 0
