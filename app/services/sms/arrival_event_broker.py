"""Tenant-scoped and session-scoped async SSE event broker for Arrival v2.

Provides lightweight, loop-safe in-process pub/sub queues for:
- Staff tenant streams (``GET /api/admin/sms/arrivals/events``)
- Public customer session streams (``GET /api/public/arrival/events``)

All SSE frames are formatted without tokens or customer PII.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from contextlib import asynccontextmanager
import json
import threading
from typing import Any, AsyncIterator, Optional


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

    def __init__(self, queue: asyncio.Queue[tuple[str, dict[str, Any]]], loop: asyncio.AbstractEventLoop):
        self.queue = queue
        self.loop = loop


class ArrivalEventBroker:
    """Thread-safe async pub/sub broker partitioned by tenant_id and arrival_session_id."""

    def __init__(self, max_queue_size: int = 100) -> None:
        self._max_queue_size = max_queue_size
        self._lock = threading.Lock()
        self._tenant_subscribers: dict[int, set[_SubscriberSlot]] = defaultdict(set)
        self._session_subscribers: dict[int, set[_SubscriberSlot]] = defaultdict(set)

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

    def publish_tenant_event(
        self,
        tenant_id: int,
        event_type: str,
        data: dict[str, Any],
    ) -> int:
        with self._lock:
            slots = list(self._tenant_subscribers.get(tenant_id, ()))
        if not slots:
            return 0
        return self._publish_slots(slots, event_type, data)

    def publish_session_event(
        self,
        arrival_session_id: int,
        event_type: str,
        data: dict[str, Any],
    ) -> int:
        with self._lock:
            slots = list(self._session_subscribers.get(arrival_session_id, ()))
        if not slots:
            return 0
        return self._publish_slots(slots, event_type, data)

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
