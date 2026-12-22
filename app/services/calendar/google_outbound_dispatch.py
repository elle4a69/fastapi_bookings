"""Bounded staged Google booking dispatcher; the worker is paused by default."""
from __future__ import annotations

import sqlalchemy as sa

from .google_outbound_worker import reconcile_one


def dispatch_due(session_factory, *, client, api_base, limit=25):
    """Process a bounded due page. Durable queue rows survive worker restart."""
    if not isinstance(limit, int) or not 1 <= limit <= 250:
        raise ValueError('invalid batch size')
    with session_factory() as scan:
        rows = scan.execute(sa.text('''SELECT tenant_id,booking_id,generation
          FROM google_calendar_sync_queue
          WHERE (completed_generation < generation OR recheck_requested) AND next_attempt_at <= clock_timestamp()
          ORDER BY next_attempt_at, updated_at, tenant_id, booking_id LIMIT :limit'''),
          {'limit': limit}).all()
    succeeded = busy = failed = 0
    for tenant_id, booking_id, generation in rows:
        with session_factory() as db:
            try:
                done = reconcile_one(db,tenant_id=tenant_id,booking_id=booking_id,
                                     client=client,api_base=api_base)
                if done:
                    succeeded += 1
                else:
                    busy += 1
                    # Avoid a locked early page starving later keys; don't delay
                    # a newer generation or an already acknowledged item.
                    db.execute(sa.text('''UPDATE google_calendar_sync_queue
                      SET next_attempt_at=clock_timestamp()+interval '5 seconds'
                      WHERE tenant_id=:t AND booking_id=:b AND generation=:g
                        AND (completed_generation < generation OR recheck_requested)'''),
                      {'t':tenant_id,'b':booking_id,'g':generation})
                    db.commit()
            except Exception:
                db.rollback()
                failed += 1
    return {'scanned':len(rows),'succeeded':succeeded,'busy':busy,'failed':failed}


def sweep_if_due(session_factory, *, interval_seconds=3600):
    """Schedule one durable recovery sweep per interval across all workers.

    The timestamp and sweep commit atomically, so process death rolls both
    back. This prototype sweep is unbounded and can make many provider calls;
    it is not suitable for deployment without a reviewed backfill policy.
    """
    if not isinstance(interval_seconds, int) or interval_seconds < 60:
        raise ValueError('sweep interval must be at least 60 seconds')
    with session_factory() as db:
        db.execute(sa.text('''INSERT INTO google_calendar_sync_maintenance(name)
          VALUES ('anti_entropy') ON CONFLICT (name) DO NOTHING'''))
        claimed = db.execute(sa.text('''UPDATE google_calendar_sync_maintenance
          SET next_sweep_at=clock_timestamp()+(:seconds * interval '1 second')
          WHERE name='anti_entropy' AND next_sweep_at <= clock_timestamp()
          RETURNING name'''), {'seconds': interval_seconds}).scalar_one_or_none()
        if claimed is None:
            db.commit()
            return False
        db.execute(sa.text('SELECT experimental_gcal_requeue_sweep()'))
        db.commit()
        return True


import logging as _logging
import threading as _threading

_worker_log_context = _threading.local()

class _HideWorkerHttpxUrls(_logging.Filter):
    def filter(self, record):
        return not getattr(_worker_log_context, "hide_urls", False)

_logging.getLogger("httpx").addFilter(_HideWorkerHttpxUrls())

async def start_google_outbound_worker(stop_event):
    """Run bounded delivery off the event loop while the explicit flag is enabled."""
    import asyncio
    import httpx
    from app.core.config import settings
    from app.db.database import SessionLocal, engine
    from .google_calendar_service import GOOGLE_CALENDAR_API_BASE, GCAL_HTTP_TIMEOUT, is_google_calendar_configured

    log = _logging.getLogger(__name__)
    if not settings.GOOGLE_CALENDAR_OUTBOUND_DURABLE_ENABLED or engine.dialect.name != "postgresql":
        return
    def tick():
        if not is_google_calendar_configured():
            return
        # Google calendar IDs can contain email addresses. Suppress HTTPX URL
        # logs only in this worker thread without muting other application logs.
        _worker_log_context.hide_urls = True
        try:
            with SessionLocal() as db:
                db.execute(sa.text("""INSERT INTO google_calendar_sync_maintenance(name,last_heartbeat_at)
                    VALUES ('worker_heartbeat',clock_timestamp()) ON CONFLICT(name) DO UPDATE
                    SET last_heartbeat_at=clock_timestamp()"""))
                db.commit()
            with httpx.Client(timeout=GCAL_HTTP_TIMEOUT) as client:
                sweep_if_due(SessionLocal, interval_seconds=3600)
                dispatch_due(SessionLocal, client=client, api_base=GOOGLE_CALENDAR_API_BASE, limit=25)
        finally:
            _worker_log_context.hide_urls = False
    while not stop_event.is_set():
        try:
            await asyncio.to_thread(tick)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.warning("google_outbound_worker_tick_failed")
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=10.0)
        except asyncio.TimeoutError:
            pass
