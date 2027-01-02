"""Durable lifecycle timestamp correction service with active-only timer sync."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...models.booking import Booking
from ...models.disruption import BookingLifecycleCorrection
from ...models.outbox import BookingEvent, BookingEventType
from ...models.service import Service
from ...models.sms_arrival import SmsArrivalSession
from ..outbox_service import create_outbox_event
from .booking_command_service import TERMINAL_BOOKING_STATUSES, _lock_providers
from .disruption_engine import (
    DisruptionConflictError,
    DisruptionNotFoundError,
    DisruptionValidationError,
)
from .operational_window import normalize_to_utc

ALLOWED_LIFECYCLE_CORRECTION_FIELDS = frozenset(
    {"actual_arrival_time", "actual_start_time", "actual_end_time"}
)
BOOKING_END_WARNING_MINUTES = 5


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return normalize_to_utc(dt)


def _booking_duration_minutes(db: Session, booking: Booking) -> int:
    if booking.service_id is not None:
        svc = db.query(Service.duration).filter(Service.id == booking.service_id).first()
        if svc is not None and svc[0]:
            return max(1, int(svc[0]))
    if booking.start_time is not None and booking.end_time is not None:
        diff = int((normalize_to_utc(booking.end_time) - normalize_to_utc(booking.start_time)).total_seconds() // 60)
        if diff > 0:
            return diff
    return 60


def record_lifecycle_correction(
    db: Session,
    *,
    tenant_id: int,
    booking_id: int,
    field_name: Literal["actual_arrival_time", "actual_start_time", "actual_end_time"],
    corrected_value: datetime,
    reason: str,
    idempotency_key: str,
    effective_at: Optional[datetime] = None,
    actor_user_id: Optional[int] = None,
    expected_version: Optional[int] = None,
    now: Optional[datetime] = None,
) -> BookingLifecycleCorrection:
    """Record a chronological, idempotent lifecycle timestamp correction (flush-only)."""
    if field_name not in ALLOWED_LIFECYCLE_CORRECTION_FIELDS:
        raise DisruptionValidationError(
            f"Unsupported lifecycle correction field '{field_name}'."
        )
    cleaned_reason = (reason or "").strip()
    if not cleaned_reason:
        raise DisruptionValidationError("reason must not be empty.")
    cleaned_key = (idempotency_key or "").strip()
    if not cleaned_key:
        raise DisruptionValidationError("idempotency_key must not be empty.")

    corrected_value_utc = normalize_to_utc(corrected_value)
    effective_at_utc = (
        normalize_to_utc(effective_at)
        if effective_at is not None
        else corrected_value_utc
    )
    now_utc = normalize_to_utc(now) if now is not None else datetime.now(timezone.utc)

    existing = (
        db.query(BookingLifecycleCorrection)
        .filter(
            BookingLifecycleCorrection.tenant_id == tenant_id,
            BookingLifecycleCorrection.idempotency_key == cleaned_key,
        )
        .first()
    )
    if existing is not None:
        if existing.booking_id != booking_id or existing.field_name != field_name:
            raise DisruptionConflictError(
                "idempotency_key was already used for a different booking or field."
            )
        return existing

    initial = (
        db.query(Booking.id, Booking.provider_id)
        .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
        .first()
    )
    if initial is None:
        raise DisruptionNotFoundError("Booking not found for tenant.")

    if initial.provider_id is not None:
        _lock_providers(db, tenant_id=tenant_id, provider_ids=[int(initial.provider_id)])

    # Re-check idempotency after acquiring provider lock to prevent double-mutation on race
    existing = (
        db.query(BookingLifecycleCorrection)
        .filter(
            BookingLifecycleCorrection.tenant_id == tenant_id,
            BookingLifecycleCorrection.idempotency_key == cleaned_key,
        )
        .first()
    )
    if existing is not None:
        if existing.booking_id != booking_id or existing.field_name != field_name:
            raise DisruptionConflictError(
                "idempotency_key was already used for a different booking or field."
            )
        return existing

    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if booking is None:
        raise DisruptionNotFoundError("Booking not found for tenant.")

    if expected_version is not None and booking.version != expected_version:
        raise DisruptionConflictError(
            f"Booking version conflict: expected {expected_version}, found {booking.version}."
        )

    cand_arrival = _as_utc(booking.actual_arrival_time)
    cand_start = _as_utc(booking.actual_start_time)
    cand_end = _as_utc(booking.actual_end_time)

    if field_name == "actual_arrival_time":
        cand_arrival = corrected_value_utc
    elif field_name == "actual_start_time":
        cand_start = corrected_value_utc
    elif field_name == "actual_end_time":
        cand_end = corrected_value_utc

    if cand_arrival is not None and cand_start is not None and cand_arrival > cand_start:
        raise DisruptionValidationError(
            "Chronological violation: actual_arrival_time cannot be after actual_start_time."
        )
    if cand_start is not None and cand_end is not None and cand_start > cand_end:
        raise DisruptionValidationError(
            "Chronological violation: actual_start_time cannot be after actual_end_time."
        )
    if cand_arrival is not None and cand_end is not None and cand_arrival > cand_end:
        raise DisruptionValidationError(
            "Chronological violation: actual_arrival_time cannot be after actual_end_time."
        )

    previous_value = _as_utc(getattr(booking, field_name))
    setattr(booking, field_name, corrected_value_utc)
    booking.version = (booking.version or 1) + 1

    # Reconcile active-only SmsArrivalSession timers; never auto-reopen terminal bookings
    if booking.status not in TERMINAL_BOOKING_STATUSES:
        open_sessions = (
            db.query(SmsArrivalSession)
            .filter(
                SmsArrivalSession.booking_id == booking.id,
                SmsArrivalSession.status.notin_(["closed", "expired"]),
                SmsArrivalSession.closed_at.is_(None),
            )
            .with_for_update()
            .all()
        )
        for sess in open_sessions:
            if field_name == "actual_arrival_time":
                if sess.arrived_at is not None:
                    sess.arrived_at = corrected_value_utc
            elif field_name == "actual_start_time":
                sess.deferred_wait_msg_due_at = None
                sess.deferred_ai_reply_due_at = None
                sess.deferred_loud_alert_at = None
                sess.followup_alert_at = None
                sess.followup_alert_active = False
                if booking.actual_end_time is None and sess.booking_end_alarm_acked_at is None:
                    duration_min = _booking_duration_minutes(db, booking)
                    guard_until = max(
                        normalize_to_utc(booking.end_time),
                        corrected_value_utc + timedelta(minutes=duration_min),
                    )
                    sess.voice_guard_until = guard_until
                    alarm_at = guard_until - timedelta(
                        minutes=BOOKING_END_WARNING_MINUTES
                    )
                    if alarm_at > now_utc:
                        sess.booking_end_alarm_at = alarm_at
                    else:
                        sess.booking_end_alarm_at = None
                        sess.booking_end_alarm_active = False
            elif field_name == "actual_end_time":
                sess.deferred_wait_msg_due_at = None
                sess.deferred_loud_alert_at = None
                sess.followup_alert_at = None
                sess.followup_alert_active = False
                sess.booking_end_alarm_at = None
                sess.booking_end_alarm_active = False
                sess.next_alert_at = None

    correction = BookingLifecycleCorrection(
        tenant_id=tenant_id,
        booking_id=booking.id,
        field_name=field_name,
        previous_value=previous_value,
        corrected_value=corrected_value_utc,
        effective_at=effective_at_utc,
        recorded_at=now_utc,
        actor_user_id=actor_user_id,
        reason=cleaned_reason,
        idempotency_key=cleaned_key,
    )
    try:
        with db.begin_nested():
            db.add(correction)
            db.flush()
    except IntegrityError:
        existing = (
            db.query(BookingLifecycleCorrection)
            .filter(
                BookingLifecycleCorrection.tenant_id == tenant_id,
                BookingLifecycleCorrection.idempotency_key == cleaned_key,
            )
            .first()
        )
        if existing is not None:
            if existing.booking_id != booking_id or existing.field_name != field_name:
                raise DisruptionConflictError(
                    "idempotency_key was already used for a different booking or field."
                )
            return existing
        raise

    event_payload = {
        "correction_id": correction.id,
        "booking_id": booking.id,
        "field_name": field_name,
        "previous_value": previous_value.isoformat() if previous_value else None,
        "corrected_value": corrected_value_utc.isoformat(),
        "effective_at": effective_at_utc.isoformat(),
        "recorded_at": now_utc.isoformat(),
        "booking_version": booking.version,
        "actor_user_id": actor_user_id,
        "reason": cleaned_reason,
    }
    db.add(
        BookingEvent(
            booking_id=booking.id,
            type=BookingEventType.UPDATED,
            data=json.dumps(event_payload, sort_keys=True),
        )
    )
    create_outbox_event(
        db,
        event_type="booking.lifecycle_corrected",
        payload={
            "tenant_id": tenant_id,
            **event_payload,
        },
        tenant_id=tenant_id,
    )
    db.flush()
    return correction
