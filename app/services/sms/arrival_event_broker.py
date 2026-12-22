"""Tenant-scoped and session-scoped async SSE event broker for Arrival v2.

Provides loop-safe in-process pub/sub queues bridged across containers and
Uvicorn workers via Redis Pub/Sub (``REDIS_URL``) for:
- Staff tenant streams (``GET /api/admin/sms/arrivals/events``)
- Mobile / Android user streams (``GET /api/mobile/events``, ``GET /api/user/events``)
- Public customer session streams (``GET /api/public/arrival/events``)

All SSE frames are formatted without tokens or customer PII.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict, OrderedDict
from contextlib import asynccontextmanager
import json
import logging
import os
import threading
from typing import Any, AsyncIterator, Optional
import uuid

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from ...core.config import settings
from ...core.redis import format_key, get_redis_client

logger = logging.getLogger(__name__)

ARRIVAL_EVENTS_REDIS_CHANNEL = format_key("arrival_events")


def format_sse_event(
    event_type: str,
    data: dict[str, Any],
    *,
    event_id: Optional[str] = None,
) -> str:
    """Serialize one Server-Sent Event frame."""

    lines: list[str] = []
    if event_id:
        lines.append(f"id: {event_id}")
    lines.append(f"event: {event_type}")
    serialized = json.dumps(data, separators=(",", ":"), default=str)
    lines.append(f"data: {serialized}")
    return "\n".join(lines) + "\n\n"


def format_sse_keepalive() -> str:
    """Return an SSE comment frame that keeps proxies/connections alive."""

    return ": keepalive\n\n"


class _SubscriberSlot:
    __slots__ = ("queue", "loop")

    def __init__(
        self,
        queue: asyncio.Queue[tuple[str, dict[str, Any]]],
        loop: asyncio.AbstractEventLoop,
    ):
        self.queue = queue
        self.loop = loop


class ArrivalEventBroker:
    """Thread-safe async pub/sub broker partitioned by tenant_id and arrival_session_id,
    with cross-worker / cross-container fan-out over Redis Pub/Sub.
    """

    def __init__(
        self,
        max_queue_size: int = 100,
        *,
        channel: str = ARRIVAL_EVENTS_REDIS_CHANNEL,
        redis_url: Optional[str] = None,
    ) -> None:
        self._max_queue_size = max_queue_size
        self._channel = channel
        self._redis_url = redis_url
        self._instance_id = uuid.uuid4().hex
        self._lock = threading.Lock()
        self._seen_delivery_ids: OrderedDict[int, None] = OrderedDict()
        self._tenant_subscribers: dict[int, set[_SubscriberSlot]] = defaultdict(set)
        self._session_subscribers: dict[int, set[_SubscriberSlot]] = defaultdict(set)
        self._subscriber_stop_event: Optional[asyncio.Event] = None
        self._subscriber_task: Optional[asyncio.Task[None]] = None

    @property
    def instance_id(self) -> str:
        return self._instance_id

    @property
    def channel(self) -> str:
        return self._channel

    @asynccontextmanager
    async def subscribe_tenant(
        self, tenant_id: int
    ) -> AsyncIterator[asyncio.Queue[tuple[str, dict[str, Any]]]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(
            maxsize=self._max_queue_size
        )
        slot = _SubscriberSlot(queue=queue, loop=loop)
        with self._lock:
            self._tenant_subscribers[tenant_id].add(slot)
        try:
            yield queue
        finally:
            with self._lock:
                slots = self._tenant_subscribers.get(tenant_id)
                if slots is not None:
                    slots.discard(slot)
                    if not slots:
                        self._tenant_subscribers.pop(tenant_id, None)

    @asynccontextmanager
    async def subscribe_session(
        self, arrival_session_id: int
    ) -> AsyncIterator[asyncio.Queue[tuple[str, dict[str, Any]]]]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[tuple[str, dict[str, Any]]] = asyncio.Queue(
            maxsize=self._max_queue_size
        )
        slot = _SubscriberSlot(queue=queue, loop=loop)
        with self._lock:
            self._session_subscribers[arrival_session_id].add(slot)
        try:
            yield queue
        finally:
            with self._lock:
                slots = self._session_subscribers.get(arrival_session_id)
                if slots is not None:
                    slots.discard(slot)
                    if not slots:
                        self._session_subscribers.pop(arrival_session_id, None)

    @staticmethod
    def _enqueue_nowait(
        queue: asyncio.Queue[tuple[str, dict[str, Any]]],
        item: tuple[str, dict[str, Any]],
    ) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(item)
        except asyncio.QueueFull:
            pass

    def _publish_slots(
        self,
        slots: list[_SubscriberSlot],
        event_type: str,
        data: dict[str, Any],
    ) -> int:
        delivered = 0
        item = (event_type, dict(data))
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        for slot in slots:
            if slot.loop.is_closed():
                continue
            if current_loop is slot.loop:
                self._enqueue_nowait(slot.queue, item)
            else:
                slot.loop.call_soon_threadsafe(self._enqueue_nowait, slot.queue, item)
            delivered += 1
        return delivered

    def _publish_local_tenant(
        self, tenant_id: int, event_type: str, data: dict[str, Any]
    ) -> int:
        with self._lock:
            slots = list(self._tenant_subscribers.get(tenant_id, ()))
        if not slots:
            return 0
        return self._publish_slots(slots, event_type, data)

    def _publish_local_session(
        self, arrival_session_id: int, event_type: str, data: dict[str, Any]
    ) -> int:
        with self._lock:
            slots = list(self._session_subscribers.get(arrival_session_id, ()))
        if not slots:
            return 0
        return self._publish_slots(slots, event_type, data)

    def encode_redis_envelope(
        self,
        scope: str,
        target_id: int,
        event_type: str,
        data: dict[str, Any],
        delivery_id: int | None = None,
    ) -> str:
        return json.dumps(
            {
                "origin": self._instance_id,
                "scope": scope,
                "target_id": int(target_id),
                "event_type": str(event_type),
                "data": dict(data),
                "delivery_id": delivery_id,
            },
            separators=(",", ":"),
            default=str,
        )

    def _mark_delivery_seen(self, delivery_id: int | None) -> bool:
        """Return True for a recent duplicate; no durable replay guarantee."""
        if delivery_id is None:
            return False
        if type(delivery_id) is not int or delivery_id <= 0:
            raise ValueError("INVALID_DELIVERY_ID")
        with self._lock:
            if delivery_id in self._seen_delivery_ids:
                self._seen_delivery_ids.move_to_end(delivery_id)
                return True
            self._seen_delivery_ids[delivery_id] = None
            if len(self._seen_delivery_ids) > 10000:
                self._seen_delivery_ids.popitem(last=False)
            return False

    def handle_redis_message(self, raw_payload: Any) -> int:
        """Decode a Redis Pub/Sub payload and fan out to local queues if from another origin."""
        if isinstance(raw_payload, bytes):
            raw_text = raw_payload.decode("utf-8", errors="replace")
        elif isinstance(raw_payload, str):
            raw_text = raw_payload
        else:
            return 0

        try:
            envelope = json.loads(raw_text)
        except (TypeError, ValueError):
            logger.error("ArrivalEventBroker received malformed Redis JSON payload")
            return 0

        if not isinstance(envelope, dict):
            return 0
        if envelope.get("origin") == self._instance_id:
            return 0

        scope = envelope.get("scope")
        target_id = envelope.get("target_id")
        event_type = envelope.get("event_type")
        data = envelope.get("data")
        if (
            not isinstance(target_id, int)
            or not isinstance(event_type, str)
            or not isinstance(data, dict)
        ):
            return 0

        if scope not in ("tenant", "session"):
            return 0
        try:
            if self._mark_delivery_seen(envelope.get("delivery_id")):
                return 0
        except ValueError:
            return 0
        if scope == "tenant":
            return self._publish_local_tenant(target_id, event_type, data)
        if scope == "session":
            return self._publish_local_session(target_id, event_type, data)
        return 0

    def _publish_to_redis(
        self,
        scope: str,
        target_id: int,
        event_type: str,
        data: dict[str, Any],
        delivery_id: int | None = None,
    ) -> bool:
        if os.getenv("PYTEST_CURRENT_TEST") and not self._redis_url:
            return False

        redis_url = (self._redis_url or settings.REDIS_URL or "").strip()
        if not redis_url:
            if os.getenv("PYTEST_CURRENT_TEST"):
                return False
            logger.error(
                "ArrivalEventBroker REDIS_URL is not configured; cannot bridge %s event '%s'",
                scope,
                event_type,
            )
            return False

        payload = self.encode_redis_envelope(scope, target_id, event_type, data, delivery_id)
        try:
            client = get_redis_client()
            client.publish(self._channel, payload)
            return True
        except (RedisError, OSError, RuntimeError) as exc:
            if os.getenv("PYTEST_CURRENT_TEST"):
                logger.debug(
                    "ArrivalEventBroker Redis publish skipped under pytest (%s): %s",
                    event_type,
                    type(exc).__name__,
                )
            else:
                logger.error(
                    "ArrivalEventBroker failed to publish %s event '%s' to Redis channel '%s': %s",
                    scope,
                    event_type,
                    self._channel,
                    type(exc).__name__,
                )
            return False

    def publish_tenant_event(
        self,
        tenant_id: int,
        event_type: str,
        data: dict[str, Any],
    ) -> int:
        from .transactional_stream import capture_event
        if capture_event("tenant", tenant_id, event_type, data):
            return 0
        delivered = self._publish_local_tenant(tenant_id, event_type, data)
        self._publish_to_redis("tenant", tenant_id, event_type, data)
        return delivered

    def publish_session_event(
        self,
        arrival_session_id: int,
        event_type: str,
        data: dict[str, Any],
    ) -> int:
        from .transactional_stream import capture_event
        if capture_event("session", arrival_session_id, event_type, data):
            return 0
        delivered = self._publish_local_session(arrival_session_id, event_type, data)
        self._publish_to_redis("session", arrival_session_id, event_type, data)
        return delivered

    async def _redis_subscriber_loop(self, stop_event: asyncio.Event) -> None:
        redis_url = (self._redis_url or settings.REDIS_URL or "").strip()
        if not redis_url:
            if not os.getenv("PYTEST_CURRENT_TEST"):
                logger.error(
                    "ArrivalEventBroker Redis subscriber not started: REDIS_URL is empty"
                )
            return

        backoff = 1.0
        while not stop_event.is_set():
            client: Optional[aioredis.Redis] = None
            pubsub = None
            try:
                client = aioredis.from_url(
                    redis_url,
                    decode_responses=True,
                    socket_connect_timeout=3.0,
                    socket_timeout=None,
                )
                pubsub = client.pubsub()
                await pubsub.subscribe(self._channel)
                logger.info(
                    "ArrivalEventBroker subscribed to Redis channel '%s' (origin=%s)",
                    self._channel,
                    self._instance_id[:8],
                )
                backoff = 1.0

                while not stop_event.is_set():
                    message = await pubsub.get_message(
                        ignore_subscribe_messages=True,
                        timeout=1.0,
                    )
                    if message is None:
                        continue
                    if message.get("type") == "message":
                        self.handle_redis_message(message.get("data"))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if stop_event.is_set():
                    break
                logger.error(
                    "ArrivalEventBroker Redis subscriber error on '%s' (reconnecting in %.1fs): %s",
                    self._channel,
                    backoff,
                    exc,
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(5.0, backoff * 2.0)
            finally:
                if pubsub is not None:
                    try:
                        await pubsub.unsubscribe(self._channel)
                        await pubsub.aclose()
                    except Exception:
                        pass
                if client is not None:
                    try:
                        await client.aclose()
                    except Exception:
                        pass

    async def start_redis_subscriber(self) -> None:
        """Start the background Redis Pub/Sub listener task for this worker process."""
        if self._subscriber_task is not None and not self._subscriber_task.done():
            return
        self._subscriber_stop_event = asyncio.Event()
        self._subscriber_task = asyncio.create_task(
            self._redis_subscriber_loop(self._subscriber_stop_event),
            name="arrival_event_broker_redis_sub",
        )

    async def stop_redis_subscriber(self) -> None:
        """Gracefully stop the background Redis Pub/Sub listener task."""
        if self._subscriber_stop_event is not None:
            self._subscriber_stop_event.set()
        if self._subscriber_task is not None:
            try:
                await asyncio.wait_for(self._subscriber_task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._subscriber_task.cancel()
            except Exception as exc:
                logger.warning("ArrivalEventBroker subscriber shutdown error: %s", exc)
        self._subscriber_task = None
        self._subscriber_stop_event = None

    async def stream_queue(
        self,
        queue: asyncio.Queue[tuple[str, dict[str, Any]]],
        *,
        keepalive_seconds: float = 20.0,
    ) -> AsyncIterator[str]:
        """Yield formatted SSE frames with periodic keepalive comments."""

        yield format_sse_event("connected", {"ok": True})
        while True:
            try:
                event_type, data = await asyncio.wait_for(
                    queue.get(), timeout=keepalive_seconds
                )
                yield format_sse_event(event_type, data)
            except asyncio.TimeoutError:
                yield format_sse_keepalive()


arrival_event_broker = ArrivalEventBroker()
