"""Tenant-scoped live user presence and session activity tracking.

Tracks active SSE connections and a bounded ring buffer (last 25 events) of
connect/disconnect/login/logout events per tenant.

Storage policy (fail-closed, zero silent fallbacks):
- When ``settings.REDIS_URL`` is configured (non-empty): persists state in Redis
  under tenant-namespaced keys (``user_presence_active`` hash and
  ``user_presence_events`` list). If Redis is unreachable or raises an error,
  raises ``UserPresenceStorageError`` rather than falling back to local memory.
- When ``settings.REDIS_URL`` is unset/empty (local dev / isolated unit tests):
  uses a thread-safe in-process store partitioned by ``tenant_id``.
"""

from __future__ import annotations

from collections import defaultdict, deque
from datetime import datetime, timezone
import json
import logging
import threading
from typing import Any, Optional
import uuid

import redis
from redis.exceptions import RedisError

from ...core.config import settings
from ...core.redis import format_key

logger = logging.getLogger(__name__)

MAX_RECENT_EVENTS = 25
ACTIVE_HASH_TTL_SECONDS = 3600

_local_lock = threading.Lock()
_local_active: dict[int, dict[str, dict[str, Any]]] = defaultdict(dict)
_local_events: dict[int, deque[dict[str, Any]]] = defaultdict(
    lambda: deque(maxlen=MAX_RECENT_EVENTS)
)

_redis_pools_lock = threading.Lock()
_redis_pools: dict[str, redis.ConnectionPool] = {}


class UserPresenceStorageError(RuntimeError):
    """Raised when configured Redis presence storage is unreachable or fails."""


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _configured_redis_url() -> str:
    return (getattr(settings, "REDIS_URL", None) or "").strip()


def _get_presence_redis_client(redis_url: str) -> redis.Redis:
    with _redis_pools_lock:
        pool = _redis_pools.get(redis_url)
        if pool is None:
            pool = redis.ConnectionPool.from_url(
                redis_url,
                decode_responses=True,
                socket_timeout=2.0,
                socket_connect_timeout=2.0,
                max_connections=20,
            )
            _redis_pools[redis_url] = pool
    return redis.Redis(connection_pool=pool)


def _active_key(tenant_id: int) -> str:
    return format_key("user_presence_active", tenant_id=tenant_id)


def _events_key(tenant_id: int) -> str:
    return format_key("user_presence_events", tenant_id=tenant_id)


def record_session_event(
    tenant_id: int,
    event_type: str,
    *,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    client_type: Optional[str] = None,
    connection_id: Optional[str] = None,
) -> dict[str, Any]:
    """Record a tenant-scoped session activity event (connect/disconnect/login/logout)."""
    entry: dict[str, Any] = {
        "event_type": str(event_type or "activity").strip().lower(),
        "timestamp": _utcnow_iso(),
        "user_id": int(user_id) if user_id is not None else None,
        "username": str(username or "").strip()[:120] or None,
        "client_type": str(client_type or "").strip()[:40] or None,
        "connection_id": str(connection_id or "").strip()[:64] or None,
    }
    redis_url = _configured_redis_url()
    if redis_url:
        try:
            client = _get_presence_redis_client(redis_url)
            key = _events_key(tenant_id)
            pipe = client.pipeline()
            pipe.lpush(key, json.dumps(entry, separators=(",", ":")))
            pipe.ltrim(key, 0, MAX_RECENT_EVENTS - 1)
            pipe.execute()
        except (RedisError, OSError, RuntimeError) as exc:
            logger.error(
                "Failed to record user presence event in Redis for tenant %s: %s",
                tenant_id,
                exc,
            )
            raise UserPresenceStorageError(
                "User presence Redis store is unavailable."
            ) from exc
        return entry

    with _local_lock:
        _local_events[tenant_id].appendleft(entry)
    return entry


def register_connection(
    tenant_id: int,
    *,
    user_id: int,
    username: str,
    client_type: str = "web",
    connection_id: Optional[str] = None,
) -> str:
    """Register an active SSE connection for a tenant and emit a connect event."""
    conn_id = (connection_id or uuid.uuid4().hex).strip()[:64]
    clean_username = str(username or f"user-{user_id}").strip()[:120]
    clean_client_type = str(client_type or "web").strip()[:40]
    record: dict[str, Any] = {
        "connection_id": conn_id,
        "user_id": int(user_id),
        "username": clean_username,
        "client_type": clean_client_type,
        "connected_at": _utcnow_iso(),
    }
    event_entry: dict[str, Any] = {
        "event_type": "connect",
        "timestamp": record["connected_at"],
        "user_id": int(user_id),
        "username": clean_username,
        "client_type": clean_client_type,
        "connection_id": conn_id,
    }

    redis_url = _configured_redis_url()
    if redis_url:
        try:
            client = _get_presence_redis_client(redis_url)
            a_key = _active_key(tenant_id)
            e_key = _events_key(tenant_id)
            pipe = client.pipeline()
            pipe.hset(a_key, conn_id, json.dumps(record, separators=(",", ":")))
            pipe.expire(a_key, ACTIVE_HASH_TTL_SECONDS)
            pipe.lpush(e_key, json.dumps(event_entry, separators=(",", ":")))
            pipe.ltrim(e_key, 0, MAX_RECENT_EVENTS - 1)
            pipe.execute()
        except (RedisError, OSError, RuntimeError) as exc:
            logger.error(
                "Failed to register user presence connection in Redis for tenant %s: %s",
                tenant_id,
                exc,
            )
            raise UserPresenceStorageError(
                "User presence Redis store is unavailable."
            ) from exc
        return conn_id

    with _local_lock:
        _local_active[tenant_id][conn_id] = record
        _local_events[tenant_id].appendleft(event_entry)
    return conn_id


def unregister_connection(
    tenant_id: int,
    connection_id: str,
    *,
    user_id: Optional[int] = None,
    username: Optional[str] = None,
    client_type: Optional[str] = None,
) -> None:
    """Remove an active SSE connection for a tenant and emit a disconnect event."""
    conn_id = str(connection_id or "").strip()[:64]
    if not conn_id:
        return

    redis_url = _configured_redis_url()
    if redis_url:
        try:
            client = _get_presence_redis_client(redis_url)
            a_key = _active_key(tenant_id)
            e_key = _events_key(tenant_id)
            raw_existing = client.hget(a_key, conn_id)
            existing: dict[str, Any] = {}
            if raw_existing:
                try:
                    existing = json.loads(raw_existing)
                except (TypeError, ValueError):
                    existing = {}
            eff_user_id = (
                int(user_id)
                if user_id is not None
                else existing.get("user_id")
            )
            eff_username = (
                str(username).strip()[:120]
                if username
                else existing.get("username")
            )
            eff_client_type = (
                str(client_type).strip()[:40]
                if client_type
                else existing.get("client_type")
            )
            event_entry: dict[str, Any] = {
                "event_type": "disconnect",
                "timestamp": _utcnow_iso(),
                "user_id": eff_user_id,
                "username": eff_username,
                "client_type": eff_client_type,
                "connection_id": conn_id,
            }
            pipe = client.pipeline()
            pipe.hdel(a_key, conn_id)
            pipe.lpush(e_key, json.dumps(event_entry, separators=(",", ":")))
            pipe.ltrim(e_key, 0, MAX_RECENT_EVENTS - 1)
            pipe.execute()
        except (RedisError, OSError, RuntimeError) as exc:
            logger.error(
                "Failed to unregister user presence connection in Redis for tenant %s: %s",
                tenant_id,
                exc,
            )
            raise UserPresenceStorageError(
                "User presence Redis store is unavailable."
            ) from exc
        return

    with _local_lock:
        existing = _local_active[tenant_id].pop(conn_id, None) or {}
        if not _local_active[tenant_id]:
            _local_active.pop(tenant_id, None)
        event_entry = {
            "event_type": "disconnect",
            "timestamp": _utcnow_iso(),
            "user_id": int(user_id) if user_id is not None else existing.get("user_id"),
            "username": str(username).strip()[:120] if username else existing.get("username"),
            "client_type": str(client_type).strip()[:40] if client_type else existing.get("client_type"),
            "connection_id": conn_id,
        }
        _local_events[tenant_id].appendleft(event_entry)


def get_tenant_presence(tenant_id: int) -> dict[str, Any]:
    """Return live connection status, deduplicated active users, and recent session events."""
    connections: list[dict[str, Any]] = []
    recent_events: list[dict[str, Any]] = []

    redis_url = _configured_redis_url()
    if redis_url:
        try:
            client = _get_presence_redis_client(redis_url)
            raw_active = client.hgetall(_active_key(tenant_id)) or {}
            raw_events = client.lrange(_events_key(tenant_id), 0, MAX_RECENT_EVENTS - 1) or []
        except (RedisError, OSError, RuntimeError) as exc:
            logger.error(
                "Failed to read user presence from Redis for tenant %s: %s",
                tenant_id,
                exc,
            )
            raise UserPresenceStorageError(
                "User presence Redis store is unavailable."
            ) from exc

        for raw in raw_active.values():
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    connections.append(parsed)
            except (TypeError, ValueError):
                continue
        for raw in raw_events:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    recent_events.append(parsed)
            except (TypeError, ValueError):
                continue
    else:
        with _local_lock:
            connections = [dict(rec) for rec in _local_active.get(tenant_id, {}).values()]
            recent_events = [dict(ev) for ev in _local_events.get(tenant_id, ())]

    connections.sort(key=lambda c: str(c.get("connected_at") or ""), reverse=True)

    users_by_id: dict[Any, dict[str, Any]] = {}
    for conn in connections:
        uid = conn.get("user_id")
        if uid not in users_by_id:
            users_by_id[uid] = {
                "user_id": uid,
                "username": conn.get("username"),
                "client_type": conn.get("client_type"),
                "connected_at": conn.get("connected_at"),
                "connection_count": 1,
            }
        else:
            users_by_id[uid]["connection_count"] += 1

    active_users = list(users_by_id.values())
    return {
        "online": len(connections) > 0,
        "active_connections": len(connections),
        "active_users": active_users,
        "recent_events": recent_events[:MAX_RECENT_EVENTS],
    }


def reset_local_presence_state() -> None:
    """Clear in-process presence state (for isolated unit tests)."""
    with _local_lock:
        _local_active.clear()
        _local_events.clear()
