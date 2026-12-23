"""Tenant-scoped virtual clock for sandbox simulation isolation.

Real (non-sandbox) tenants always observe wall-clock UTC with zero database I/O
on the hot path. Sandbox tenants observe the virtual clock bound via ContextVar
(for both the simulation runner and HTTP request lifecycle) or cached/queried
from ``SimulationSession.virtual_now``.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import time
from typing import Iterator, Optional

from sqlalchemy.orm import Session

_active_virtual_now: ContextVar[Optional[datetime]] = ContextVar(
    "_active_virtual_now", default=None
)
_active_tenant_id: ContextVar[Optional[int]] = ContextVar(
    "_active_tenant_id", default=None
)

# Process-local short-lived caches used only when ContextVar is not already bound.
# Real tenants are cached as non-sandbox for 30s to guarantee zero DB overhead.
_NON_SANDBOX_CACHE: dict[int, float] = {}
_SANDBOX_CLOCK_CACHE: dict[int, tuple[datetime, float]] = {}

_NON_SANDBOX_TTL_SECONDS = 30.0
_SANDBOX_CLOCK_TTL_SECONDS = 2.0


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@contextmanager
def virtual_clock_context(
    virtual_now: datetime,
    tenant_id: Optional[int] = None,
) -> Iterator[None]:
    """Bind a virtual UTC timestamp for the duration of a runner tick or test block."""
    normalized = _ensure_utc(virtual_now)
    tok_now = _active_virtual_now.set(normalized)
    tok_tid = _active_tenant_id.set(tenant_id)
    try:
        yield
    finally:
        _active_virtual_now.reset(tok_now)
        _active_tenant_id.reset(tok_tid)


def bind_request_sandbox_clock(db: Session, tenant_id: int) -> Optional[datetime]:
    """Bind a sandbox tenant's current ``SimulationSession.virtual_now`` to ContextVar.

    Performs a single indexed lookup against ``simulation_sessions.tenant_id``
    using the request's database session so multi-worker HTTP requests never
    read stale process-local clocks. Call ``reset_request_sandbox_clock()`` on
    request teardown.
    """
    from app.models.simulation import SimulationSession

    row = (
        db.query(SimulationSession.virtual_now)
        .filter(SimulationSession.tenant_id == tenant_id)
        .first()
    )
    if row is None or row[0] is None:
        return None

    vnow = _ensure_utc(row[0])
    _active_virtual_now.set(vnow)
    _active_tenant_id.set(tenant_id)
    set_cached_sandbox_clock(tenant_id, vnow)
    return vnow


def reset_request_sandbox_clock() -> None:
    """Clear any request-scoped virtual clock binding on HTTP middleware teardown."""
    _active_virtual_now.set(None)
    _active_tenant_id.set(None)


def set_cached_sandbox_clock(tenant_id: int, virtual_now: Optional[datetime]) -> None:
    """Update or clear the process-local sandbox clock cache for ``tenant_id``."""
    _NON_SANDBOX_CACHE.pop(tenant_id, None)
    if virtual_now is None:
        _SANDBOX_CLOCK_CACHE.pop(tenant_id, None)
        return
    _SANDBOX_CLOCK_CACHE[tenant_id] = (
        _ensure_utc(virtual_now),
        time.monotonic() + _SANDBOX_CLOCK_TTL_SECONDS,
    )


def clear_sandbox_clock_cache(tenant_id: Optional[int] = None) -> None:
    """Clear process-local clock caches (for a specific tenant or all tenants)."""
    if tenant_id is None:
        _NON_SANDBOX_CACHE.clear()
        _SANDBOX_CLOCK_CACHE.clear()
        return
    _NON_SANDBOX_CACHE.pop(tenant_id, None)
    _SANDBOX_CLOCK_CACHE.pop(tenant_id, None)


def tenant_now(
    tenant_id: Optional[int] = None,
    db: Optional[Session] = None,
) -> datetime:
    """Return the authoritative UTC timestamp for ``tenant_id``.

    Resolution order:
    1. Active ``ContextVar`` (bound by ``virtual_clock_context`` or request
       dependency for sandbox tenants).
    2. Process-local caches (zero DB I/O for known non-sandbox tenants).
    3. Indexed DB lookup when ``db`` is supplied on cache miss.
    4. Real wall-clock ``datetime.now(timezone.utc)``.
    """
    ctx_now = _active_virtual_now.get()
    if ctx_now is not None:
        ctx_tid = _active_tenant_id.get()
        if tenant_id is None or ctx_tid is None or ctx_tid == tenant_id:
            return ctx_now

    if tenant_id is not None:
        mono = time.monotonic()

        non_sandbox_exp = _NON_SANDBOX_CACHE.get(tenant_id)
        if non_sandbox_exp is not None and mono < non_sandbox_exp:
            return datetime.now(timezone.utc)

        cached = _SANDBOX_CLOCK_CACHE.get(tenant_id)
        if cached is not None and mono < cached[1]:
            return cached[0]

        if db is not None:
            from app.models.simulation import SimulationSession
            from app.models.tenant import Tenant

            is_sandbox_row = (
                db.query(Tenant.is_sandbox)
                .filter(Tenant.id == tenant_id)
                .first()
            )
            if is_sandbox_row is None or not bool(is_sandbox_row[0]):
                _NON_SANDBOX_CACHE[tenant_id] = mono + _NON_SANDBOX_TTL_SECONDS
                _SANDBOX_CLOCK_CACHE.pop(tenant_id, None)
                return datetime.now(timezone.utc)

            sess_row = (
                db.query(SimulationSession.virtual_now)
                .filter(SimulationSession.tenant_id == tenant_id)
                .first()
            )
            if sess_row is not None and sess_row[0] is not None:
                vnow = _ensure_utc(sess_row[0])
                set_cached_sandbox_clock(tenant_id, vnow)
                return vnow

    return datetime.now(timezone.utc)
