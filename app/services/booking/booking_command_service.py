"""Canonical Booking Command Service (Phase 1A).

Centralizes all booking mutations (create, reschedule, status transition, detail update)
behind a single, strictly FLUSH-ONLY transactional boundary:

- Consistent lock ordering:
  unlocked initial read -> Provider (sorted ascending id, FOR UPDATE)
  -> Resource(s) (sorted ascending id, FOR UPDATE)
  -> Booking (FOR UPDATE) -> post-lock re-verification.
- Optimistic concurrency control via ``Booking.version`` (raises
  ``BookingVersionConflictError`` / HTTP 409 on ``expected_version`` mismatch).
- Strict finite state machine enforcement with audited admin force-reopen
  (PD-01) from ``CANCELLED`` / ``NO_SHOW``.
- PD-03 slot/resource policy: ``CANCELLED`` and ``NO_SHOW`` release both
  ``BookingSlotAllocation`` and ``BookingResourceAllocation``; ``COMPLETED``
  retains ``BookingSlotAllocation`` and releases only ``BookingResourceAllocation``.
- Atomic reconciliation of ``AppointmentWorkflowCase``, ``SmsArrivalSession``
  (plus ``ShortLink`` revocation), ``BookingEvent``, ``OutboxEvent``, and
  ``recalculate_provider_itinerary``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from enum import Enum
import json
import logging
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple, Union

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...core.clock import tenant_now
from ...core.state_machine import BookingStatus, is_valid_transition
from ...models.appointment_workflow import AppointmentWorkflowCase
from ...models.booking import Booking, ServiceMode
from ...models.outbox import BookingEvent, BookingEventType
from ...models.provider import Provider
from ...models.schedule import BlockedTime
from ...models.service import Service
from ...models.sms_arrival import SmsArrivalSession
from ...models.tenant import Tenant
from ...schemas.itinerary import ItineraryConflict
from .. import resource_service
from ..outbox_service import create_outbox_event
from ..scheduling_utils import resolve_effective_buffers, resolve_tenant_timezone
from . import itinerary_service, slot_allocation_service
from .itinerary_service import resolve_tenant_local_date
from .operational_window import normalize_to_utc

logger = logging.getLogger(__name__)

TERMINAL_BOOKING_STATUSES = frozenset(
    {
        BookingStatus.CANCELLED,
        BookingStatus.COMPLETED,
        BookingStatus.NO_SHOW,
    }
)

REOPENABLE_TERMINAL_STATUSES = frozenset(
    {
        BookingStatus.CANCELLED,
        BookingStatus.NO_SHOW,
    }
)

TERMINAL_WORKFLOW_STATES = frozenset(
    {
        "resolved",
        "resolved_arrived",
        "resolved_no_show",
    }
)

_STATUS_TO_OUTBOX_EVENT: Dict[BookingStatus, str] = {
    BookingStatus.CONFIRMED: "booking.confirmed",
    BookingStatus.IN_PROGRESS: "booking.in_progress",
    BookingStatus.CANCELLED: "booking.cancelled",
    BookingStatus.COMPLETED: "booking.completed",
    BookingStatus.NO_SHOW: "booking.no_show",
    BookingStatus.RESCHEDULED: "booking.rescheduled",
    BookingStatus.PENDING: "booking.updated",
}

_STATUS_TO_BOOKING_EVENT: Dict[BookingStatus, BookingEventType] = {
    BookingStatus.CANCELLED: BookingEventType.CANCELLED,
    BookingStatus.COMPLETED: BookingEventType.COMPLETED,
    BookingStatus.NO_SHOW: BookingEventType.NOSHOW,
    BookingStatus.CONFIRMED: BookingEventType.STATUS_CHANGED,
    BookingStatus.IN_PROGRESS: BookingEventType.STATUS_CHANGED,
    BookingStatus.RESCHEDULED: BookingEventType.STATUS_CHANGED,
    BookingStatus.PENDING: BookingEventType.STATUS_CHANGED,
}


class BookingCommandError(Exception):
    """Base domain error for BookingCommandService."""

    status_code: int = 400


class BookingNotFoundError(BookingCommandError):
    status_code: int = 404


class BookingPermissionError(BookingCommandError):
    status_code: int = 403


class BookingValidationError(BookingCommandError):
    status_code: int = 400


class BookingStateTransitionError(BookingCommandError):
    status_code: int = 400


class BookingConflictError(BookingCommandError):
    status_code: int = 409


class BookingVersionConflictError(BookingCommandError):
    status_code: int = 409


@dataclass
class BookingMutationResult:
    """Result returned by BookingCommandService when return_result=True."""

    booking: Booking
    itinerary_conflicts: List[ItineraryConflict] = field(default_factory=list)

    @property
    def has_itinerary_conflicts(self) -> bool:
        return bool(self.itinerary_conflicts)


def _lock_providers(
    db: Session,
    *,
    tenant_id: int,
    provider_ids: Iterable[Optional[int]],
) -> Dict[int, Provider]:
    """Lock target providers in ascending ID order to prevent deadlocks."""
    ids = sorted({int(pid) for pid in provider_ids if pid is not None})
    if not ids:
        return {}
    rows = (
        db.query(Provider)
        .filter(
            Provider.tenant_id == tenant_id,
            Provider.id.in_(ids),
            Provider.deleted_at.is_(None),
        )
        .order_by(Provider.id.asc())
        .with_for_update()
        .all()
    )
    return {p.id: p for p in rows}


def _assert_provider_scope(
    provider_id: Optional[int],
    scoped_provider_id: Optional[int],
) -> None:
    if scoped_provider_id is not None and provider_id != scoped_provider_id:
        raise BookingPermissionError(
            "Booking does not belong to the scoped provider."
        )


def _check_blocked_time(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    start_utc: datetime,
    end_utc: datetime,
) -> None:
    blocked = (
        db.query(BlockedTime)
        .filter(
            BlockedTime.tenant_id == tenant_id,
            BlockedTime.active.is_(True),
            (BlockedTime.provider_id == provider_id) | (BlockedTime.provider_id.is_(None)),
            BlockedTime.start_time < end_utc,
            BlockedTime.end_time > start_utc,
        )
        .first()
    )
    if blocked is not None:
        raise BookingConflictError(
            "The requested time slot is blocked by provider schedule."
        )


def _allocate_resources_or_conflict(db: Session, *, booking: Booking) -> None:
    try:
        resource_service.allocate_resources(db, booking=booking, commit=False)
    except HTTPException as exc:
        if exc.status_code == 409:
            raise BookingConflictError(str(exc.detail)) from None
        raise


def _record_booking_event(
    db: Session,
    *,
    booking_id: int,
    event_type: BookingEventType,
    data: Dict[str, Any],
) -> BookingEvent:
    event = BookingEvent(
        booking_id=booking_id,
        type=event_type,
        data=json.dumps(data, default=str),
    )
    db.add(event)
    return event


def _build_outbox_payload(
    booking: Booking,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "id": booking.id,
        "client_id": booking.client_id,
        "provider_id": booking.provider_id,
        "service_id": booking.service_id,
        "start_time": booking.start_time.isoformat() if booking.start_time else None,
        "end_time": booking.end_time.isoformat() if booking.end_time else None,
        "status": booking.status.value if isinstance(booking.status, BookingStatus) else str(booking.status),
        "version": booking.version,
    }
    if extra:
        payload.update(extra)
    return payload


def _apply_lifecycle_timestamps(
    booking: Booking,
    target_status: BookingStatus,
    now_utc: datetime,
) -> None:
    if target_status == BookingStatus.IN_PROGRESS:
        if booking.actual_start_time is None:
            booking.actual_start_time = now_utc
    elif target_status == BookingStatus.COMPLETED:
        if booking.completed_at is None:
            booking.completed_at = now_utc
        if booking.actual_end_time is None:
            booking.actual_end_time = now_utc
    elif target_status == BookingStatus.CANCELLED:
        if booking.cancelled_at is None:
            booking.cancelled_at = now_utc
    elif target_status == BookingStatus.NO_SHOW:
        if booking.no_show_at is None:
            booking.no_show_at = now_utc


def _reconcile_terminal_side_effects(
    db: Session,
    *,
    tenant_id: int,
    booking: Booking,
    target_status: BookingStatus,
    now_utc: datetime,
    actor_user_id: Optional[int],
) -> None:
    """Close active workflow cases and arrival sessions (revoking ShortLinks) on terminal states."""
    open_cases = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == tenant_id,
            AppointmentWorkflowCase.booking_id == booking.id,
            AppointmentWorkflowCase.state.notin_(TERMINAL_WORKFLOW_STATES),
            AppointmentWorkflowCase.resolved_at.is_(None),
        )
        .all()
    )
    resolved_state = (
        "resolved_no_show" if target_status == BookingStatus.NO_SHOW else "resolved"
    )
    for case in open_cases:
        case.state = resolved_state
        case.resolved_at = now_utc
        case.resolution_reason = f"booking_{target_status.value}"
        case.requires_user_attention = False
        case.user_alert_acked_at = now_utc
        case.next_check_at = None
        case.lease_until = None
        case.updated_at = now_utc

    open_arrivals = (
        db.query(SmsArrivalSession)
        .filter(
            SmsArrivalSession.booking_id == booking.id,
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
        )
        .all()
    )
    if open_arrivals:
        from ..sms.arrival_service import close_arrival_session

        for sess in open_arrivals:
            close_arrival_session(
                db,
                tenant_id=tenant_id,
                arrival_id=sess.id,
                actor_user_id=actor_user_id,
                now=now_utc,
            )


def _reconcile_reschedule_side_effects(
    db: Session,
    *,
    tenant_id: int,
    booking: Booking,
    new_start_utc: datetime,
    new_end_utc: datetime,
    now_utc: datetime,
) -> None:
    """Reset active arrival timers and workflow case state on reschedule."""
    open_cases = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == tenant_id,
            AppointmentWorkflowCase.booking_id == booking.id,
            AppointmentWorkflowCase.state.notin_(TERMINAL_WORKFLOW_STATES),
            AppointmentWorkflowCase.resolved_at.is_(None),
        )
        .all()
    )
    for case in open_cases:
        case.state = "monitoring"
        case.requires_user_attention = False
        case.reported_eta_minutes = None
        case.reported_eta_at = None
        case.expected_arrival_at = None
        case.next_check_at = new_start_utc
        case.lease_until = None
        case.updated_at = now_utc

    open_arrivals = (
        db.query(SmsArrivalSession)
        .filter(
            SmsArrivalSession.booking_id == booking.id,
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
        )
        .all()
    )
    if open_arrivals:
        from ..sms.arrival_service import ARRIVAL_POST_BOOKING_GRACE, ARRIVAL_TOKEN_MAX_AGE

        for sess in open_arrivals:
            sess.expires_at = min(
                now_utc + ARRIVAL_TOKEN_MAX_AGE,
                new_end_utc + ARRIVAL_POST_BOOKING_GRACE,
            )
            sess.booking_end_alarm_at = None
            sess.booking_end_alarm_active = False
            sess.booking_end_alarm_acked_at = None
            sess.followup_alert_at = None
            sess.followup_alert_active = False
            if sess.arrived_at is None:
                sess.next_alert_at = None
                sess.deferred_loud_alert_at = None
                sess.deferred_wait_msg_due_at = None
            sess.last_activity_at = now_utc


def _recalculate_affected_itineraries(
    db: Session,
    *,
    tenant_id: int,
    pairs: Iterable[Tuple[Optional[int], Optional[datetime]]],
    recalculate_fn: Optional[Callable[..., Any]] = None,
) -> List[ItineraryConflict]:
    recalc = recalculate_fn or itinerary_service.recalculate_provider_itinerary
    seen: Set[Tuple[int, date]] = set()
    conflicts: List[ItineraryConflict] = []
    for pid, dt in pairs:
        if pid is None or dt is None:
            continue
        target_d = resolve_tenant_local_date(db, tenant_id, dt)
        key = (int(pid), target_d)
        if key in seen:
            continue
        seen.add(key)
        res = recalc(db, provider_id=int(pid), target_date=target_d)
        if res and res.conflicts:
            conflicts.extend(res.conflicts)
    return conflicts


class BookingCommandService:
    """Canonical flush-only command service for all booking mutations."""

    @staticmethod
    def create_booking(
        db: Session,
        *,
        tenant_id: int,
        client_id: int,
        provider_id: int,
        service_id: int,
        start_time: datetime,
        end_time: datetime,
        location_id: Optional[int] = None,
        client_name: Optional[str] = None,
        notes: Optional[str] = None,
        idempotency_key: Optional[str] = None,
        status: BookingStatus = BookingStatus.PENDING,
        service_mode: str = ServiceMode.IN_CALL.value,
        client_suburb: Optional[str] = None,
        client_postcode: Optional[str] = None,
        service_address: Optional[str] = None,
        chargeable_travel_distance_km: Optional[float] = None,
        chargeable_travel_fee: Any = None,
        series_id: Optional[int] = None,
        scoped_provider_id: Optional[int] = None,
        check_blocked_time: bool = True,
        ignore_buffers: bool = False,
        source: str = "api",
        return_result: bool = False,
    ) -> Union[Booking, BookingMutationResult]:
        """Create a booking with provider/resource locks, slot/resource allocation, and events (flush-only)."""
        _assert_provider_scope(provider_id, scoped_provider_id)

        start_utc = normalize_to_utc(start_time)
        end_utc = normalize_to_utc(end_time)
        if end_utc <= start_utc:
            raise BookingValidationError("End time must be after start time.")

        if idempotency_key:
            existing = (
                db.query(Booking)
                .filter(
                    Booking.tenant_id == tenant_id,
                    Booking.idempotency_key == idempotency_key,
                )
                .first()
            )
            if existing is not None:
                _assert_provider_scope(existing.provider_id, scoped_provider_id)
                return BookingMutationResult(booking=existing) if return_result else existing

        providers = _lock_providers(db, tenant_id=tenant_id, provider_ids=[provider_id])
        if provider_id not in providers:
            raise BookingNotFoundError("Provider not found in tenant.")

        service_obj = (
            db.query(Service)
            .filter(Service.id == service_id, Service.tenant_id == tenant_id)
            .first()
        )
        if service_obj is None:
            raise BookingNotFoundError("Service not found in tenant.")

        resource_service.lock_resources_for_service(
            db,
            tenant_id=tenant_id,
            service_id=service_id,
            location_id=location_id,
        )

        if check_blocked_time:
            _check_blocked_time(
                db,
                tenant_id=tenant_id,
                provider_id=provider_id,
                start_utc=start_utc,
                end_utc=end_utc,
            )

        mode_str = service_mode.value if isinstance(service_mode, Enum) else str(service_mode)
        is_outcall = mode_str == ServiceMode.OUT_CALL.value
        apply_ignore_buffers = bool(ignore_buffers) and not is_outcall
        if apply_ignore_buffers:
            buf_before, buf_after = 0, 0
        else:
            buf_before, buf_after = resolve_effective_buffers(service_obj, mode_str)

        booking = Booking(
            tenant_id=tenant_id,
            client_id=client_id,
            client_name=client_name,
            provider_id=provider_id,
            service_id=service_id,
            location_id=location_id,
            series_id=series_id,
            start_time=start_utc,
            end_time=end_utc,
            status=status,
            notes=notes,
            idempotency_key=idempotency_key,
            service_mode=mode_str,
            client_suburb=client_suburb,
            client_postcode=client_postcode,
            service_address=service_address,
            chargeable_travel_distance_km=chargeable_travel_distance_km,
            chargeable_travel_fee=chargeable_travel_fee,
            ignore_buffers=apply_ignore_buffers,
            version=1,
        )
        db.add(booking)
        try:
            db.flush()
            slot_allocation_service.create_allocations_for_booking(
                db,
                booking=booking,
                buffer_before=buf_before,
                buffer_after=buf_after,
            )
            _allocate_resources_or_conflict(db, booking=booking)
            db.flush()
        except IntegrityError as exc:
            if slot_allocation_service.is_slot_allocation_conflict(exc):
                raise BookingConflictError(
                    "The requested time slot is no longer available."
                ) from None
            raise

        _record_booking_event(
            db,
            booking_id=booking.id,
            event_type=BookingEventType.CREATED,
            data={
                "source": source,
                "status": booking.status.value,
                "provider_id": booking.provider_id,
                "service_id": booking.service_id,
                "start_time": start_utc.isoformat(),
                "end_time": end_utc.isoformat(),
                "version": booking.version,
            },
        )
        create_outbox_event(
            db,
            "booking.created",
            _build_outbox_payload(booking),
            tenant_id=tenant_id,
        )
        conflicts = _recalculate_affected_itineraries(
            db,
            tenant_id=tenant_id,
            pairs=[(booking.provider_id, booking.start_time)],
        )
        db.flush()
        if return_result:
            return BookingMutationResult(booking=booking, itinerary_conflicts=conflicts)
        return booking

    @staticmethod
    def transition_status(
        db: Session,
        *,
        tenant_id: int,
        booking_id: int,
        target_status: BookingStatus,
        expected_version: Optional[int] = None,
        scoped_provider_id: Optional[int] = None,
        allow_admin_reopen: bool = False,
        reason: Optional[str] = None,
        actor_user_id: Optional[int] = None,
        source: str = "api",
        return_result: bool = False,
    ) -> Union[Booking, BookingMutationResult]:
        """Transition a booking's status under locks, enforcing state machine & PD-01/PD-03 (flush-only)."""
        initial = (
            db.query(Booking)
            .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .first()
        )
        if initial is None:
            raise BookingNotFoundError("Booking not found.")
        _assert_provider_scope(initial.provider_id, scoped_provider_id)

        _lock_providers(db, tenant_id=tenant_id, provider_ids=[initial.provider_id])
        resource_service.lock_resources_for_service(
            db,
            tenant_id=tenant_id,
            service_id=initial.service_id,
            location_id=initial.location_id,
        )

        booking = (
            db.query(Booking)
            .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .with_for_update()
            .first()
        )
        if booking is None:
            raise BookingNotFoundError("Booking not found.")
        _assert_provider_scope(booking.provider_id, scoped_provider_id)
        if booking.provider_id != initial.provider_id:
            raise BookingConflictError("Booking provider changed concurrently.")

        if expected_version is not None and booking.version != expected_version:
            raise BookingVersionConflictError(
                f"Booking version conflict: expected {expected_version}, found {booking.version}."
            )

        orig_status = booking.status
        is_reopen = (
            allow_admin_reopen
            and orig_status in REOPENABLE_TERMINAL_STATUSES
            and target_status not in TERMINAL_BOOKING_STATUSES
        )
        if orig_status != target_status and not is_reopen:
            if not is_valid_transition(orig_status, target_status):
                raise BookingStateTransitionError(
                    f"Cannot transition booking from '{orig_status.value}' to '{target_status.value}'."
                )

        now_utc = tenant_now(tenant_id, db)
        booking.status = target_status
        _apply_lifecycle_timestamps(booking, target_status, now_utc)
        booking.version = (booking.version or 1) + 1

        try:
            db.flush()
            if target_status in (BookingStatus.CANCELLED, BookingStatus.NO_SHOW):
                # PD-03: CANCELLED and NO_SHOW release both slot and resource allocations
                slot_allocation_service.release_allocations_for_booking(db, booking.id)
                resource_service.release_resources(db, booking=booking, commit=False)
                _reconcile_terminal_side_effects(
                    db,
                    tenant_id=tenant_id,
                    booking=booking,
                    target_status=target_status,
                    now_utc=now_utc,
                    actor_user_id=actor_user_id,
                )
            elif target_status == BookingStatus.COMPLETED:
                # PD-03: COMPLETED retains BookingSlotAllocation; releases only BookingResourceAllocation
                resource_service.release_resources(db, booking=booking, commit=False)
                _reconcile_terminal_side_effects(
                    db,
                    tenant_id=tenant_id,
                    booking=booking,
                    target_status=target_status,
                    now_utc=now_utc,
                    actor_user_id=actor_user_id,
                )
            elif is_reopen and booking.start_time and booking.end_time:
                _check_blocked_time(
                    db,
                    tenant_id=tenant_id,
                    provider_id=booking.provider_id,
                    start_utc=normalize_to_utc(booking.start_time),
                    end_utc=normalize_to_utc(booking.end_time),
                )
                service_obj = (
                    db.query(Service)
                    .filter(Service.id == booking.service_id, Service.tenant_id == tenant_id)
                    .first()
                )
                mode_str = getattr(booking, "service_mode", ServiceMode.IN_CALL.value)
                if getattr(booking, "ignore_buffers", False) and mode_str != ServiceMode.OUT_CALL.value:
                    buf_before, buf_after = 0, 0
                else:
                    buf_before, buf_after = resolve_effective_buffers(service_obj, mode_str)
                slot_allocation_service.create_allocations_for_booking(
                    db,
                    booking=booking,
                    buffer_before=buf_before,
                    buffer_after=buf_after,
                )
                _allocate_resources_or_conflict(db, booking=booking)
                db.flush()
        except IntegrityError as exc:
            if slot_allocation_service.is_slot_allocation_conflict(exc):
                raise BookingConflictError(
                    "The requested time slot is no longer available."
                ) from None
            raise

        event_type = _STATUS_TO_BOOKING_EVENT.get(
            target_status, BookingEventType.STATUS_CHANGED
        )
        event_data: Dict[str, Any] = {
            "source": source,
            "action": "admin_reopen" if is_reopen else "status_transition",
            "from_status": orig_status.value,
            "to_status": target_status.value,
            "version": booking.version,
        }
        if is_reopen:
            event_data["admin_reopen"] = True
        if reason:
            event_data["reason"] = reason
        if actor_user_id is not None:
            event_data["actor_user_id"] = actor_user_id

        _record_booking_event(
            db,
            booking_id=booking.id,
            event_type=event_type,
            data=event_data,
        )

        outbox_type = _STATUS_TO_OUTBOX_EVENT.get(target_status, "booking.updated")
        extra_outbox: Dict[str, Any] = {"from_status": orig_status.value}
        if is_reopen:
            extra_outbox["admin_reopen"] = True
        create_outbox_event(
            db,
            outbox_type,
            _build_outbox_payload(booking, extra=extra_outbox),
            tenant_id=tenant_id,
        )

        conflicts = _recalculate_affected_itineraries(
            db,
            tenant_id=tenant_id,
            pairs=[(booking.provider_id, booking.start_time)],
        )
        if target_status in (BookingStatus.CANCELLED, BookingStatus.NO_SHOW):
            slot_allocation_service.release_allocations_for_booking(db, booking.id)
        db.flush()
        if return_result:
            return BookingMutationResult(booking=booking, itinerary_conflicts=conflicts)
        return booking

    @staticmethod
    def reschedule_booking(
        db: Session,
        *,
        tenant_id: int,
        booking_id: int,
        new_start: datetime,
        new_end: datetime,
        expected_version: Optional[int] = None,
        scoped_provider_id: Optional[int] = None,
        preserve_confirmed_or_pending: bool = True,
        target_status: Optional[BookingStatus] = None,
        check_blocked_time: bool = True,
        ignore_buffers: bool = False,
        actor_user_id: Optional[int] = None,
        source: str = "api",
        return_result: bool = False,
        recalculate_itinerary_fn: Optional[Callable[..., Any]] = None,
    ) -> Union[Booking, BookingMutationResult]:
        """Reschedule a non-terminal booking under locks and reconcile slots/resources/timers (flush-only)."""
        new_start_utc = normalize_to_utc(new_start)
        new_end_utc = normalize_to_utc(new_end)
        if new_end_utc <= new_start_utc:
            raise BookingValidationError("End time must be after start time.")

        initial = (
            db.query(Booking)
            .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .first()
        )
        if initial is None:
            raise BookingNotFoundError("Booking not found.")
        _assert_provider_scope(initial.provider_id, scoped_provider_id)

        _lock_providers(db, tenant_id=tenant_id, provider_ids=[initial.provider_id])
        resource_service.lock_resources_for_service(
            db,
            tenant_id=tenant_id,
            service_id=initial.service_id,
            location_id=initial.location_id,
        )

        booking = (
            db.query(Booking)
            .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .with_for_update()
            .first()
        )
        if booking is None:
            raise BookingNotFoundError("Booking not found.")
        _assert_provider_scope(booking.provider_id, scoped_provider_id)
        if booking.provider_id != initial.provider_id:
            raise BookingConflictError("Booking provider changed concurrently.")

        if expected_version is not None and booking.version != expected_version:
            raise BookingVersionConflictError(
                f"Booking version conflict: expected {expected_version}, found {booking.version}."
            )

        if booking.status in TERMINAL_BOOKING_STATUSES:
            raise BookingStateTransitionError(
                f"Cannot reschedule booking in terminal status '{booking.status.value}'."
            )

        if check_blocked_time:
            _check_blocked_time(
                db,
                tenant_id=tenant_id,
                provider_id=booking.provider_id,
                start_utc=new_start_utc,
                end_utc=new_end_utc,
            )

        orig_start = booking.start_time
        orig_end = booking.end_time
        orig_status = booking.status

        if target_status is not None:
            booking.status = target_status
        elif preserve_confirmed_or_pending:
            booking.status = (
                BookingStatus.PENDING
                if orig_status == BookingStatus.PENDING
                else BookingStatus.CONFIRMED
            )

        service_obj = (
            db.query(Service)
            .filter(Service.id == booking.service_id, Service.tenant_id == tenant_id)
            .first()
        )
        raw_mode = getattr(booking, "service_mode", ServiceMode.IN_CALL.value)
        mode_str = getattr(raw_mode, "value", raw_mode) or ServiceMode.IN_CALL.value
        is_outcall = mode_str == ServiceMode.OUT_CALL.value
        apply_ignore_buffers = bool(ignore_buffers) and not is_outcall
        booking.ignore_buffers = apply_ignore_buffers

        if apply_ignore_buffers:
            buf_before, buf_after = 0, 0
        else:
            buf_before, buf_after = resolve_effective_buffers(service_obj, mode_str)

        reschedule_kwargs: Dict[str, Any] = {
            "booking": booking,
            "new_start": new_start_utc,
            "new_end": new_end_utc,
            "buffer_before": buf_before,
            "buffer_after": buf_after,
        }
        if apply_ignore_buffers:
            reschedule_kwargs["operational_window_start"] = new_start_utc
            reschedule_kwargs["operational_window_end"] = new_end_utc

        try:
            resource_service.release_resources(db, booking=booking, commit=False)
            slot_allocation_service.reschedule_allocations_for_booking(
                db, **reschedule_kwargs
            )
            _allocate_resources_or_conflict(db, booking=booking)
            db.flush()
        except IntegrityError as exc:
            if slot_allocation_service.is_slot_allocation_conflict(exc):
                raise BookingConflictError(
                    "The requested new time slot is no longer available."
                ) from None
            raise

        now_utc = tenant_now(tenant_id, db)
        booking.version = (booking.version or 1) + 1

        _reconcile_reschedule_side_effects(
            db,
            tenant_id=tenant_id,
            booking=booking,
            new_start_utc=new_start_utc,
            new_end_utc=new_end_utc,
            now_utc=now_utc,
        )

        _record_booking_event(
            db,
            booking_id=booking.id,
            event_type=BookingEventType.UPDATED,
            data={
                "source": source,
                "action": "rescheduled",
                "from_status": orig_status.value,
                "to_status": booking.status.value,
                "old_start_time": orig_start.isoformat() if orig_start else None,
                "old_end_time": orig_end.isoformat() if orig_end else None,
                "new_start_time": new_start_utc.isoformat(),
                "new_end_time": new_end_utc.isoformat(),
                "version": booking.version,
                **({"actor_user_id": actor_user_id} if actor_user_id is not None else {}),
            },
        )
        create_outbox_event(
            db,
            "booking.rescheduled",
            _build_outbox_payload(booking),
            tenant_id=tenant_id,
        )

        conflicts = _recalculate_affected_itineraries(
            db,
            tenant_id=tenant_id,
            pairs=[
                (booking.provider_id, new_start_utc),
                (booking.provider_id, orig_start),
            ],
            recalculate_fn=recalculate_itinerary_fn,
        )
        db.flush()
        if return_result:
            return BookingMutationResult(booking=booking, itinerary_conflicts=conflicts)
        return booking

    @staticmethod
    def update_booking_details(
        db: Session,
        *,
        tenant_id: int,
        booking_id: int,
        updates: Dict[str, Any],
        expected_version: Optional[int] = None,
        scoped_provider_id: Optional[int] = None,
        actor_user_id: Optional[int] = None,
        source: str = "api",
        return_result: bool = False,
    ) -> Union[Booking, BookingMutationResult]:
        """Update booking attributes (and optionally reschedule/reallocate/transition) under locks (flush-only)."""
        clean_updates = {k: v for k, v in updates.items() if k != "expected_version"}

        initial = (
            db.query(Booking)
            .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .first()
        )
        if initial is None:
            raise BookingNotFoundError("Booking not found.")
        _assert_provider_scope(initial.provider_id, scoped_provider_id)

        target_provider_id = clean_updates.get("provider_id", initial.provider_id)
        _assert_provider_scope(target_provider_id, scoped_provider_id)

        target_service_id = clean_updates.get("service_id", initial.service_id)
        target_location_id = clean_updates.get("location_id", initial.location_id)

        providers = _lock_providers(
            db,
            tenant_id=tenant_id,
            provider_ids=[initial.provider_id, target_provider_id],
        )
        if target_provider_id not in providers:
            raise BookingNotFoundError("Target provider not found in tenant.")

        resource_service.lock_resources_for_service(
            db,
            tenant_id=tenant_id,
            service_id=target_service_id,
            location_id=target_location_id,
        )

        booking = (
            db.query(Booking)
            .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .with_for_update()
            .first()
        )
        if booking is None:
            raise BookingNotFoundError("Booking not found.")
        _assert_provider_scope(booking.provider_id, scoped_provider_id)
        if booking.provider_id != initial.provider_id:
            raise BookingConflictError("Booking provider changed concurrently.")

        if expected_version is not None and booking.version != expected_version:
            raise BookingVersionConflictError(
                f"Booking version conflict: expected {expected_version}, found {booking.version}."
            )

        orig_provider_id = booking.provider_id
        orig_start = booking.start_time
        orig_status = booking.status

        new_status: Optional[BookingStatus] = clean_updates.get("status")
        if new_status is not None and new_status != orig_status:
            if not is_valid_transition(orig_status, new_status):
                raise BookingStateTransitionError(
                    f"Cannot transition booking from '{orig_status.value}' to '{new_status.value}'."
                )

        reallocation_needed = any(
            k in clean_updates
            for k in ("start_time", "end_time", "provider_id", "service_id", "service_mode")
        )

        for field, value in clean_updates.items():
            if field in ("start_time", "end_time") and value is not None:
                value = normalize_to_utc(value)
            elif field == "service_mode" and isinstance(value, Enum):
                value = value.value
            setattr(booking, field, value)

        if getattr(booking, "service_mode", ServiceMode.IN_CALL.value) == ServiceMode.OUT_CALL.value:
            booking.ignore_buffers = False

        now_utc = tenant_now(tenant_id, db)
        if new_status is not None and new_status != orig_status:
            _apply_lifecycle_timestamps(booking, new_status, now_utc)

        booking.version = (booking.version or 1) + 1

        try:
            if booking.status in (BookingStatus.CANCELLED, BookingStatus.NO_SHOW):
                slot_allocation_service.release_allocations_for_booking(db, booking.id)
                resource_service.release_resources(db, booking=booking, commit=False)
                _reconcile_terminal_side_effects(
                    db,
                    tenant_id=tenant_id,
                    booking=booking,
                    target_status=booking.status,
                    now_utc=now_utc,
                    actor_user_id=actor_user_id,
                )
            elif booking.status == BookingStatus.COMPLETED:
                resource_service.release_resources(db, booking=booking, commit=False)
                _reconcile_terminal_side_effects(
                    db,
                    tenant_id=tenant_id,
                    booking=booking,
                    target_status=BookingStatus.COMPLETED,
                    now_utc=now_utc,
                    actor_user_id=actor_user_id,
                )
            elif reallocation_needed and booking.start_time and booking.end_time:
                start_utc = normalize_to_utc(booking.start_time)
                end_utc = normalize_to_utc(booking.end_time)
                if end_utc <= start_utc:
                    raise BookingValidationError("End time must be after start time.")
                service_obj = (
                    db.query(Service)
                    .filter(Service.id == booking.service_id, Service.tenant_id == tenant_id)
                    .first()
                )
                if service_obj is None:
                    raise BookingNotFoundError("Service not found in tenant.")
                mode_str = getattr(booking, "service_mode", ServiceMode.IN_CALL.value)
                if getattr(booking, "ignore_buffers", False) and mode_str != ServiceMode.OUT_CALL.value:
                    buf_before, buf_after = 0, 0
                else:
                    buf_before, buf_after = resolve_effective_buffers(service_obj, mode_str)
                resource_service.release_resources(db, booking=booking, commit=False)
                slot_allocation_service.reschedule_allocations_for_booking(
                    db,
                    booking=booking,
                    new_start=start_utc,
                    new_end=end_utc,
                    buffer_before=buf_before,
                    buffer_after=buf_after,
                )
                _allocate_resources_or_conflict(db, booking=booking)
                if orig_start != start_utc:
                    _reconcile_reschedule_side_effects(
                        db,
                        tenant_id=tenant_id,
                        booking=booking,
                        new_start_utc=start_utc,
                        new_end_utc=end_utc,
                        now_utc=now_utc,
                    )
            db.flush()
        except IntegrityError as exc:
            if slot_allocation_service.is_slot_allocation_conflict(exc):
                raise BookingConflictError(
                    "The requested time slot is no longer available."
                ) from None
            raise

        _record_booking_event(
            db,
            booking_id=booking.id,
            event_type=BookingEventType.UPDATED,
            data={
                "source": source,
                "action": "updated",
                "fields": sorted(clean_updates.keys()),
                "from_status": orig_status.value,
                "to_status": booking.status.value,
                "version": booking.version,
                **({"actor_user_id": actor_user_id} if actor_user_id is not None else {}),
            },
        )
        outbox_type = (
            _STATUS_TO_OUTBOX_EVENT.get(booking.status, "booking.updated")
            if new_status is not None and new_status != orig_status
            else "booking.updated"
        )
        create_outbox_event(
            db,
            outbox_type,
            _build_outbox_payload(booking),
            tenant_id=tenant_id,
        )

        conflicts = _recalculate_affected_itineraries(
            db,
            tenant_id=tenant_id,
            pairs=[
                (booking.provider_id, booking.start_time),
                (orig_provider_id, orig_start),
            ],
        )
        if booking.status in (BookingStatus.CANCELLED, BookingStatus.NO_SHOW):
            slot_allocation_service.release_allocations_for_booking(db, booking.id)
        db.flush()
        if return_result:
            return BookingMutationResult(booking=booking, itinerary_conflicts=conflicts)
        return booking
