"""Staged PostgreSQL booking reconciliation; paused by default pending release verification."""
from __future__ import annotations
from datetime import datetime, timedelta, timezone
import uuid

import httpx
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.models.booking import Booking
from app.models.google_calendar import GoogleCalendarConnection, GoogleCalendarEventLink
from app.services.calendar.google_calendar_service import ensure_valid_access_token
from .google_event_delivery import create_reserved_event, delete_owned_event

_NAMESPACE = 739523


def _upsert_tombstone(db, *, tenant, booking, connection, calendar, event):
    db.execute(sa.text('''INSERT INTO google_calendar_sync_tombstones
        (tenant_id,booking_id,connection_id,google_calendar_id,google_event_id)
        VALUES (:t,:b,:c,:cal,:e) ON CONFLICT DO NOTHING'''),
        dict(t=tenant,b=booking,c=connection,cal=calendar,e=event))


def _reserve(db, *, tenant, booking, connection, calendar, existing_event_id=None):
    # Lock only while persisting a reservation. A concurrent delete either
    # precedes this check (no event is sent) or sees the committed reservation
    # in its delete trigger; never hold this lock across provider I/O.
    present=db.execute(sa.text('SELECT id FROM bookings WHERE tenant_id=:t AND id=:b FOR UPDATE'),
        {'t':tenant,'b':booking}).scalar_one_or_none()
    if present is None:
        db.rollback()
        return None
    args=dict(t=tenant,b=booking,c=connection,cal=calendar,e=existing_event_id or uuid.uuid4().hex)
    db.execute(sa.text('''INSERT INTO google_calendar_sync_reservations
        (tenant_id,booking_id,connection_id,google_calendar_id,google_event_id)
        VALUES (:t,:b,:c,:cal,:e) ON CONFLICT DO NOTHING'''),args)
    event=db.execute(sa.text('''SELECT google_event_id FROM google_calendar_sync_reservations
        WHERE tenant_id=:t AND booking_id=:b AND connection_id=:c AND google_calendar_id=:cal
          AND retired_at IS NULL'''),args).scalar_one()
    db.commit()  # Reservation must survive a lost provider response.
    return event


def _state(value):
    return getattr(value,'value',value)


def reconcile_one(db: Session, *, tenant_id: int, booking_id: int,
                  client: httpx.Client, api_base: str) -> bool:
    """Reconcile one captured key. Returns False when another worker owns it.

    Uses a dedicated PostgreSQL connection for the session lock. Never hold a
    booking-row lock over network I/O. Requires direct/session-pool PostgreSQL;
    transaction-pooling proxies and connection loss require further handling.
    """
    engine=db.get_bind()
    if engine.dialect.name!='postgresql':
        raise RuntimeError('experimental sync requires PostgreSQL')
    with engine.connect() as lock_conn:
        got=lock_conn.execute(sa.text('SELECT pg_try_advisory_lock(:n,:b)'),
                              {'n':_NAMESPACE,'b':booking_id}).scalar_one()
        lock_conn.commit()
        if not got: return False
        generation = None
        try:
            row=db.execute(sa.text('''SELECT generation FROM google_calendar_sync_queue
                WHERE tenant_id=:t AND booking_id=:b AND (completed_generation < generation OR recheck_requested)'''),
                {'t':tenant_id,'b':booking_id}).first()
            if not row: return True
            generation=row[0]
            booking=db.query(Booking).filter_by(tenant_id=tenant_id,id=booking_id).first()
            active=booking is not None and _state(booking.status) not in ('cancelled','no_show')
            conns=db.query(GoogleCalendarConnection).filter_by(tenant_id=tenant_id).all()
            eligible={c.id:c for c in conns if c.sync_enabled and active and
                      (c.provider_id is None or c.provider_id==booking.provider_id)}
            links=db.query(GoogleCalendarEventLink).filter_by(tenant_id=tenant_id,booking_id=booking_id).all()
            for link in links:
                conn=eligible.get(link.connection_id)
                if conn is None or conn.calendar_id!=link.google_calendar_id:
                    _upsert_tombstone(db,tenant=tenant_id,booking=booking_id,connection=link.connection_id,
                        calendar=link.google_calendar_id,event=link.google_event_id)
                    db.delete(link)
            db.commit()  # Persist cleanup identities before any remote effect.

            # Deletions are independent, idempotent and run before local ack.
            tombstones=db.execute(sa.text('''SELECT connection_id,google_calendar_id,google_event_id
              FROM google_calendar_sync_tombstones WHERE tenant_id=:t AND booking_id=:b'''),
              {'t':tenant_id,'b':booking_id}).all()
            unresolved_cleanup = False
            for connection_id,calendar,event_id in tombstones:
                conn=db.query(GoogleCalendarConnection).filter_by(tenant_id=tenant_id,id=connection_id).first()
                if conn is None or not conn.sync_enabled:
                    # Preserve cleanup for retry, while allowing other active calendars to progress.
                    unresolved_cleanup = True
                    continue
                try:
                    token=ensure_valid_access_token(db,conn,http_client=client)
                    delete_owned_event(client,api_base=api_base,calendar_id=calendar,access_token=token,
                        event_id=event_id,booking_id=booking_id,tenant_id=tenant_id,generation=generation)
                except Exception:
                    # Keep the identity for retry and let unrelated calendars progress.
                    db.rollback()
                    unresolved_cleanup = True
                    continue
                # A confirmed deletion retires this remote ID; Google may keep
                # deleted IDs, so a future active booking must reserve another.
                db.execute(sa.text('''UPDATE google_calendar_sync_reservations SET retired_at=clock_timestamp()
                  WHERE tenant_id=:t AND booking_id=:b AND connection_id=:c
                    AND google_calendar_id=:cal AND google_event_id=:e AND retired_at IS NULL'''),
                  {'t':tenant_id,'b':booking_id,'c':connection_id,'cal':calendar,'e':event_id})
                db.execute(sa.text('''DELETE FROM google_calendar_sync_tombstones WHERE
                  tenant_id=:t AND booking_id=:b AND connection_id=:c AND google_calendar_id=:cal AND google_event_id=:e'''),
                  {'t':tenant_id,'b':booking_id,'c':connection_id,'cal':calendar,'e':event_id})
                db.commit()

            active_error = None
            if active:
                # Preserve the existing service-labelled event without adding a
                # customer name or phone number to the Google event.
                service_obj = getattr(booking, 'service', None)
                service_name = (getattr(service_obj, 'name', None) if service_obj is not None else None) or 'Appointment'
                start=booking.start_time.astimezone(timezone.utc).isoformat()
                end=booking.end_time.astimezone(timezone.utc).isoformat()
                fields={'summary':f'{service_name} — Booking #{booking_id}',
                        'start':{'dateTime':start},'end':{'dateTime':end}}
                for conn_id in eligible:
                    try:
                        conn=db.query(GoogleCalendarConnection).filter_by(tenant_id=tenant_id,id=conn_id).one()
                        link=db.query(GoogleCalendarEventLink).filter_by(connection_id=conn.id,booking_id=booking_id).first()
                        existing_event_id=link.google_event_id if link is not None else None
                        event_id=_reserve(db,tenant=tenant_id,booking=booking_id,connection=conn.id,
                                          calendar=conn.calendar_id,existing_event_id=existing_event_id)
                        if event_id is None:
                            raise RuntimeError('booking was deleted before reservation')
                        if existing_event_id is not None and existing_event_id != event_id:
                            raise RuntimeError('existing event conflicts with reservation')
                        token=ensure_valid_access_token(db,conn,http_client=client)
                        payload=create_reserved_event(client,api_base=api_base,calendar_id=conn.calendar_id,
                            access_token=token,reserved_id=event_id,booking_id=booking_id,tenant_id=tenant_id,fields=fields,
                            generation=generation)
                        link=db.query(GoogleCalendarEventLink).filter_by(connection_id=conn.id,booking_id=booking_id).first()
                        if link is None:
                            link=GoogleCalendarEventLink(tenant_id=tenant_id,connection_id=conn.id,booking_id=booking_id,
                               google_calendar_id=conn.calendar_id,google_event_id=event_id)
                            db.add(link)
                        link.etag=payload.get('etag'); link.last_pushed_at=datetime.now(timezone.utc)
                        db.commit()
                    except Exception as exc:
                        # A provider/account failure must not starve unrelated calendars.
                        # Reservations and successfully committed deliveries remain intact.
                        db.rollback()
                        if active_error is None:
                            active_error = exc
            if unresolved_cleanup:
                # Link deletion may advance the generation while this worker is
                # running. Mark only a still-unresolved cleanup, never ack it.
                db.execute(sa.text('''UPDATE google_calendar_sync_queue q
                  SET error_code='CLEANUP_FAILED', next_attempt_at=clock_timestamp()+interval '60 seconds'
                  WHERE q.tenant_id=:t AND q.booking_id=:b
                    AND (q.completed_generation < q.generation OR q.recheck_requested)
                    AND EXISTS (SELECT 1 FROM google_calendar_sync_tombstones x
                      WHERE x.tenant_id=q.tenant_id AND x.booking_id=q.booking_id)'''), {'t':tenant_id,'b':booking_id})
                db.commit()
                raise RuntimeError('connection unavailable for cleanup or cleanup failed')
            if active_error is not None:
                # Do not acknowledge partially delivered work. Another pass can
                # retry the reserved event without duplicating successful writes.
                db.execute(sa.text('''UPDATE google_calendar_sync_queue
                  SET error_code='DELIVERY_FAILED', next_attempt_at=clock_timestamp()+interval '60 seconds'
                  WHERE tenant_id=:t AND booking_id=:b
                    AND (completed_generation < generation OR recheck_requested)'''),
                  {'t':tenant_id,'b':booking_id})
                db.commit()
                raise active_error
            updated=db.execute(sa.text('''UPDATE google_calendar_sync_queue SET completed_generation=:g, recheck_requested=false,
                 attempt_count=0,error_code=NULL WHERE tenant_id=:t AND booking_id=:b AND generation=:g'''),
                 {'t':tenant_id,'b':booking_id,'g':generation}).rowcount
            db.commit()
            return bool(updated)
        except Exception:
            db.rollback()
            if generation is not None:
                db.execute(sa.text('''UPDATE google_calendar_sync_queue SET attempt_count=attempt_count+1,
                     next_attempt_at=clock_timestamp()+interval '60 seconds',error_code='DELIVERY_FAILED'
                     WHERE tenant_id=:t AND booking_id=:b AND generation=:g
                       AND (completed_generation < generation OR recheck_requested)'''),
                     {'t':tenant_id,'b':booking_id,'g':generation})
                db.commit()
            raise
        finally:
            lock_conn.execute(sa.text('SELECT pg_advisory_unlock(:n,:b)'),{'n':_NAMESPACE,'b':booking_id})
            lock_conn.commit()
