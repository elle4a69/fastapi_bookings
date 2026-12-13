"""Native Autonomous Appointment Monitoring, Late-Client, ETA & Atomic Reschedule Service.

Provides:
- ``reschedule_booking_atomically``: savepoint-guarded operational reschedule preserving
  ``BookingStatus.CONFIRMED`` (required for Arrival v2 compatibility), provider locking,
  ``BlockedTime`` validation, slot allocation & resource re-allocation, itinerary
  recalculation, and ``OutboxEvent("booking.rescheduled")`` emission.
- ``process_appointment_workflow_checks``: deterministic, idempotent state progression for
  confirmed bookings in ``[now - 60m, now + 30m]`` with Arrival v2 cross-suppression and
  fail-closed SMS outreach escalation.
- ``handle_inbound_sms_for_workflow``: non-blocking inbound SMS parser for explicit ETA,
  late-arrival, and reschedule-request phrases.
- ``start_appointment_workflow_worker_loop``: opt-in async lifespan worker using
  ``asyncio.to_thread`` and a dedicated ``SessionLocal()`` per tick.

Privacy & safety invariants:
- NEVER auto-cancel or auto-reschedule a booking without explicit staff/customer action.
- Fail closed on opted-out clients, missing SMS consent, blocked conversations, disabled
  SMS accounts, or missing SMS entitlements/quotas (record explicit failure event and
  escalate — never fake success).
- ZERO PII in ``appointment_workflow_events.meta`` or ``logger.*`` calls.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from fastapi import HTTPException
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from ...core.state_machine import BookingStatus
from ...models.appointment_workflow import (
    AppointmentWorkflowCase,
    AppointmentWorkflowEvent,
)
from ...models.booking import Booking
from ...models.client import Client
from ...models.provider import Provider
from ...models.schedule import BlockedTime
from ...models.sms_account import SmsAccount
from ...models.sms_arrival import SmsArrivalSession
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from .. import scheduling_service
from ..outbox_service import create_outbox_event
from ..sms.outbound_service import enqueue_outbound_message_transactional
from . import slot_allocation_service
from .itinerary_service import recalculate_provider_itinerary
from .operational_window import normalize_to_utc

logger = logging.getLogger(__name__)

# Monitoring discovery window around booking start_time
DISCOVERY_LOOKBACK_MINUTES = 60
DISCOVERY_LOOKAHEAD_MINUTES = 30

# Deterministic operational thresholds
CHECK_IN_LEAD_MINUTES = 15
LATE_NUDGE_THRESHOLD_MINUTES = 5
ESCALATION_THRESHOLD_MINUTES = 15
ETA_OVERDUE_GRACE_MINUTES = 10

TERMINAL_BOOKING_STATUSES = {
    BookingStatus.CANCELLED,
    BookingStatus.COMPLETED,
    BookingStatus.NO_SHOW,
}

# Inbound SMS parsing patterns
_ETA_MINUTES_RE = re.compile(
    r"\b(\d{1,3})\s*(?:min|mins|minute|minutes)\b", re.IGNORECASE
)
_RESCHEDULE_RE = re.compile(
    r"\b(?:reschedule|rebook|move\s+my\s+appointment|push\s+(?:it\s+)?back|change\s+(?:my\s+)?(?:time|appointment))\b",
    re.IGNORECASE,
)
_LATE_OR_OMW_RE = re.compile(
    r"\b(?:on\s+my\s+way|omw|running\s+late|be\s+right\s+there|stuck\s+in\s+traffic|delayed)\b",
    re.IGNORECASE,
)


class AppointmentWorkflowError(Exception):
    """Base error for appointment workflow operations."""


class AppointmentWorkflowNotFoundError(AppointmentWorkflowError):
    """Raised when a target booking or workflow case cannot be found in tenant/provider scope."""


class AppointmentWorkflowConflictError(AppointmentWorkflowError):
    """Raised on slot conflict, blocked time overlap, or invalid booking/case state."""


class AppointmentWorkflowValidationError(AppointmentWorkflowError):
    """Raised on invalid input parameters."""


class AppointmentWorkflowDeliveryError(AppointmentWorkflowError):
    """Raised when a manual SMS nudge cannot be delivered (fail-closed)."""

    def __init__(self, message: str, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


@dataclass
class WorkflowCheckSummary:
    checked_bookings: int = 0
    cases_created: int = 0
    check_ins_sent: int = 0
    late_nudges_sent: int = 0
    escalated: int = 0
    auto_resolved: int = 0


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _record_event_idempotent(
    db: Session,
    *,
    case: AppointmentWorkflowCase,
    event_type: str,
    actor_type: str,
    idempotency_key: str,
    actor_user_id: Optional[int] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Optional[AppointmentWorkflowEvent]:
    """Insert a PII-free audit event idempotently using a savepoint."""
    existing = (
        db.query(AppointmentWorkflowEvent)
        .filter(
            AppointmentWorkflowEvent.case_id == case.id,
            AppointmentWorkflowEvent.idempotency_key == idempotency_key,
        )
        .first()
    )
    if existing is not None:
        return None

    try:
        with db.begin_nested():
            ev = AppointmentWorkflowEvent(
                case_id=case.id,
                tenant_id=case.tenant_id,
                event_type=event_type,
                actor_type=actor_type,
                actor_user_id=actor_user_id,
                idempotency_key=idempotency_key,
                meta=meta or {},
                created_at=_utcnow(),
            )
            db.add(ev)
            db.flush()
            return ev
    except IntegrityError:
        return None


def _resolve_sms_target(
    db: Session,
    case: AppointmentWorkflowCase,
    booking: Booking,
) -> Tuple[Optional[Client], Optional[SmsConversation], Optional[SmsAccount], Optional[str]]:
    """Resolve client, conversation, and SMS account for outreach.

    Returns ``(client, conversation, account, failure_reason_code)``.
    Any failure returns a non-null ``failure_reason_code`` so callers fail closed.
    """
    client = booking.client or (
        db.query(Client)
        .filter(Client.id == case.client_id, Client.tenant_id == case.tenant_id)
        .first()
    )
    if client is None:
        return None, None, None, "client_not_found"

    if bool(getattr(client, "opted_out", False)):
        return client, None, None, "client_opted_out"

    if not bool(getattr(client, "sms_consent", False)):
        return client, None, None, "client_no_sms_consent"

    conversation: Optional[SmsConversation] = None
    if case.conversation_id is not None:
        conversation = (
            db.query(SmsConversation)
            .filter(
                SmsConversation.id == case.conversation_id,
                SmsConversation.tenant_id == case.tenant_id,
            )
            .first()
        )

    if conversation is None:
        conversation = (
            db.query(SmsConversation)
            .filter(
                SmsConversation.tenant_id == case.tenant_id,
                SmsConversation.provider_id == case.provider_id,
                SmsConversation.client_id == case.client_id,
            )
            .order_by(SmsConversation.last_activity_at.desc(), SmsConversation.id.desc())
            .first()
        )
        if conversation is not None:
            case.conversation_id = conversation.id

    if conversation is None:
        return client, None, None, "no_sms_conversation"

    if bool(getattr(conversation, "is_blocked", False)):
        return client, conversation, None, "conversation_blocked"

    account: Optional[SmsAccount] = None
    if conversation.sms_account_id is not None:
        account = (
            db.query(SmsAccount)
            .filter(
                SmsAccount.id == conversation.sms_account_id,
                SmsAccount.tenant_id == case.tenant_id,
            )
            .first()
        )

    if account is None or not bool(getattr(account, "is_enabled", False)):
        return client, conversation, account, "sms_account_disabled"

    return client, conversation, account, None


def _send_workflow_sms_fail_closed(
    db: Session,
    *,
    case: AppointmentWorkflowCase,
    booking: Booking,
    body: str,
    stage_key: str,
    author_type: str = "system",
    actor_user_id: Optional[int] = None,
) -> Tuple[Optional[SmsMessage], Optional[str]]:
    """Send an operational workflow SMS via the transactional outbox, failing closed on any block.

    Returns ``(sms_message, failure_reason_code)``.
    """
    client, conversation, account, reason_code = _resolve_sms_target(db, case, booking)
    if reason_code is not None or conversation is None or account is None:
        return None, reason_code or "sms_delivery_unavailable"

    client_request_id = f"appt-wf:{case.id}:{stage_key}"
    try:
        msg = enqueue_outbound_message_transactional(
            db=db,
            account=account,
            conversation=conversation,
            body=body,
            author_type=author_type,
            author_id=actor_user_id,
            status="queued",
            client_request_id=client_request_id,
        )
        return msg, None
    except ValueError:
        return None, "sms_entitlement_or_delivery_blocked"
    except HTTPException as exc:
        if exc.status_code == 402:
            return None, "sms_quota_exceeded"
        return None, f"sms_http_error_{exc.status_code}"


def _escalate_case(
    db: Session,
    *,
    case: AppointmentWorkflowCase,
    reason_code: str,
    now_utc: datetime,
    idempotency_key: str,
    actor_type: str = "system",
    actor_user_id: Optional[int] = None,
    extra_meta: Optional[Dict[str, Any]] = None,
) -> bool:
    """Transition a case to ``escalated`` and record a PII-free audit event."""
    already_escalated = case.state == "escalated" and case.escalation_reason == reason_code
    case.state = "escalated"
    if case.escalated_at is None:
        case.escalated_at = now_utc
    case.escalation_reason = reason_code
    case.updated_at = now_utc

    meta: Dict[str, Any] = {"reason": reason_code}
    if extra_meta:
        meta.update(extra_meta)

    ev = _record_event_idempotent(
        db,
        case=case,
        event_type="escalated",
        actor_type=actor_type,
        actor_user_id=actor_user_id,
        idempotency_key=idempotency_key,
        meta=meta,
    )
    return (not already_escalated) or (ev is not None)


def _get_or_create_case_for_booking(
    db: Session,
    booking: Booking,
    now_utc: datetime,
) -> Tuple[AppointmentWorkflowCase, bool]:
    """Idempotently retrieve or create a workflow case for a booking."""
    existing = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == booking.tenant_id,
            AppointmentWorkflowCase.booking_id == booking.id,
        )
        .first()
    )
    if existing is not None:
        return existing, False

    conversation = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.tenant_id == booking.tenant_id,
            SmsConversation.provider_id == booking.provider_id,
            SmsConversation.client_id == booking.client_id,
        )
        .order_by(SmsConversation.last_activity_at.desc(), SmsConversation.id.desc())
        .first()
    )

    try:
        with db.begin_nested():
            case = AppointmentWorkflowCase(
                tenant_id=booking.tenant_id,
                booking_id=booking.id,
                provider_id=booking.provider_id,
                client_id=booking.client_id,
                conversation_id=conversation.id if conversation else None,
                state="monitoring",
                automation_paused=False,
                late_nudge_count=0,
                next_check_at=now_utc,
                created_at=now_utc,
                updated_at=now_utc,
            )
            db.add(case)
            db.flush()
            _record_event_idempotent(
                db,
                case=case,
                event_type="case_opened",
                actor_type="system",
                idempotency_key="case_opened",
                meta={"booking_id": booking.id, "provider_id": booking.provider_id},
            )
            return case, True
    except IntegrityError:
        existing = (
            db.query(AppointmentWorkflowCase)
            .filter(
                AppointmentWorkflowCase.tenant_id == booking.tenant_id,
                AppointmentWorkflowCase.booking_id == booking.id,
            )
            .first()
        )
        if existing is None:
            raise
        return existing, False


def _compute_next_check_at(
    case: AppointmentWorkflowCase,
    booking_start_utc: datetime,
    now_utc: datetime,
) -> Optional[datetime]:
    if case.state in ("resolved", "escalated"):
        return None
    if case.state == "eta_received" and case.expected_arrival_at is not None:
        return normalize_to_utc(case.expected_arrival_at) + timedelta(
            minutes=ETA_OVERDUE_GRACE_MINUTES
        )
    if case.state == "monitoring":
        return booking_start_utc - timedelta(minutes=CHECK_IN_LEAD_MINUTES)
    if case.state == "check_in_sent":
        return booking_start_utc + timedelta(minutes=LATE_NUDGE_THRESHOLD_MINUTES)
    if case.state == "running_late":
        return booking_start_utc + timedelta(minutes=ESCALATION_THRESHOLD_MINUTES)
    return now_utc + timedelta(minutes=5)


def process_appointment_workflow_checks(
    db: Session,
    now: Optional[datetime] = None,
    tenant_id: Optional[int] = None,
    provider_id: Optional[int] = None,
) -> WorkflowCheckSummary:
    """Discover upcoming/in-window confirmed bookings and advance workflow states deterministically.

    Guarantees:
    - Arrival v2 cross-suppression: skips or auto-resolves if ``SmsArrivalSession.arrived_at`` is set.
    - Auto-resolves active cases whose booking transitioned to a terminal status.
    - NEVER auto-cancels or auto-reschedules a booking.
    - Fails closed to ``escalated`` if SMS outreach is blocked, opted-out, disabled, or unentitled.
    """
    now_utc = normalize_to_utc(now or _utcnow())
    summary = WorkflowCheckSummary()

    # 1. Reconcile existing active cases against terminal booking status or Arrival v2 check-in
    active_cases_query = db.query(AppointmentWorkflowCase).filter(
        AppointmentWorkflowCase.state != "resolved"
    )
    if tenant_id is not None:
        active_cases_query = active_cases_query.filter(
            AppointmentWorkflowCase.tenant_id == tenant_id
        )
    if provider_id is not None:
        active_cases_query = active_cases_query.filter(
            AppointmentWorkflowCase.provider_id == provider_id
        )
    active_cases = active_cases_query.all()

    for case in active_cases:
        booking = (
            db.query(Booking)
            .filter(Booking.id == case.booking_id, Booking.tenant_id == case.tenant_id)
            .first()
        )
        if booking is None or booking.status in TERMINAL_BOOKING_STATUSES:
            reason = (
                f"booking_{booking.status.value}"
                if booking is not None
                else "booking_deleted"
            )
            case.state = "resolved"
            case.resolved_at = now_utc
            case.resolution_reason = reason
            case.next_check_at = None
            case.updated_at = now_utc
            _record_event_idempotent(
                db,
                case=case,
                event_type="auto_resolved_booking_terminal",
                actor_type="system",
                idempotency_key=f"auto_resolved:{reason}",
                meta={"booking_id": case.booking_id, "reason": reason},
            )
            summary.auto_resolved += 1
            continue

        arrival = (
            db.query(SmsArrivalSession)
            .filter(
                SmsArrivalSession.booking_id == booking.id,
                SmsArrivalSession.status.notin_(["closed", "expired"]),
                SmsArrivalSession.closed_at.is_(None),
            )
            .order_by(SmsArrivalSession.id.desc())
            .first()
        )
        if arrival is not None and arrival.arrived_at is not None:
            case.state = "resolved"
            case.resolved_at = now_utc
            case.resolution_reason = "client_arrived"
            case.next_check_at = None
            case.updated_at = now_utc
            _record_event_idempotent(
                db,
                case=case,
                event_type="auto_resolved_arrived",
                actor_type="system",
                idempotency_key="auto_resolved:client_arrived",
                meta={
                    "booking_id": booking.id,
                    "arrival_session_id": arrival.id,
                },
            )
            summary.auto_resolved += 1

    # 2. Discover CONFIRMED bookings in [now - 60m, now + 30m]
    window_start = now_utc - timedelta(minutes=DISCOVERY_LOOKBACK_MINUTES)
    window_end = now_utc + timedelta(minutes=DISCOVERY_LOOKAHEAD_MINUTES)

    bookings_query = db.query(Booking).filter(
        Booking.status == BookingStatus.CONFIRMED,
        Booking.start_time >= window_start,
        Booking.start_time <= window_end,
    )
    if tenant_id is not None:
        bookings_query = bookings_query.filter(Booking.tenant_id == tenant_id)
    if provider_id is not None:
        bookings_query = bookings_query.filter(Booking.provider_id == provider_id)

    candidate_bookings = bookings_query.order_by(Booking.start_time.asc()).all()

    for booking in candidate_bookings:
        summary.checked_bookings += 1

        # Arrival v2 cross-suppression: do not open or nudge if customer has already arrived
        arrival = (
            db.query(SmsArrivalSession)
            .filter(
                SmsArrivalSession.booking_id == booking.id,
                SmsArrivalSession.status.notin_(["closed", "expired"]),
                SmsArrivalSession.closed_at.is_(None),
            )
            .order_by(SmsArrivalSession.id.desc())
            .first()
        )
        if arrival is not None and arrival.arrived_at is not None:
            continue

        case, created = _get_or_create_case_for_booking(db, booking, now_utc)
        if created:
            summary.cases_created += 1

        if case.state == "resolved" or case.automation_paused:
            continue

        booking_start_utc = normalize_to_utc(booking.start_time)
        minutes_since_start = (now_utc - booking_start_utc).total_seconds() / 60.0

        # Stage 3a: ETA overdue escalation (expected_arrival_at + 10m)
        if case.state == "eta_received":
            if case.expected_arrival_at is not None:
                overdue_at = normalize_to_utc(case.expected_arrival_at) + timedelta(
                    minutes=ETA_OVERDUE_GRACE_MINUTES
                )
                if now_utc >= overdue_at:
                    if _escalate_case(
                        db,
                        case=case,
                        reason_code="eta_overdue",
                        now_utc=now_utc,
                        idempotency_key="escalated:eta_overdue",
                        extra_meta={"booking_id": booking.id},
                    ):
                        summary.escalated += 1
            case.next_check_at = _compute_next_check_at(case, booking_start_utc, now_utc)
            continue

        # Stage 3b: Escalation threshold (+15m past start without arrival or ETA)
        if minutes_since_start >= ESCALATION_THRESHOLD_MINUTES:
            if case.state != "escalated":
                if _escalate_case(
                    db,
                    case=case,
                    reason_code="late_threshold_exceeded",
                    now_utc=now_utc,
                    idempotency_key="escalated:late_threshold",
                    extra_meta={"booking_id": booking.id},
                ):
                    summary.escalated += 1
            case.next_check_at = _compute_next_check_at(case, booking_start_utc, now_utc)
            continue

        # Stage 2: Running late nudge (+5m to <+15m)
        if minutes_since_start >= LATE_NUDGE_THRESHOLD_MINUTES and case.state in (
            "monitoring",
            "check_in_sent",
        ):
            msg, failure_code = _send_workflow_sms_fail_closed(
                db,
                case=case,
                booking=booking,
                body=(
                    "Hi, we noticed your appointment start time has passed. "
                    "Please reply with your ETA in minutes or let us know if you need to reschedule."
                ),
                stage_key="late_nudge_1",
                author_type="system",
            )
            if failure_code is not None or msg is None:
                _record_event_idempotent(
                    db,
                    case=case,
                    event_type="outreach_failed",
                    actor_type="system",
                    idempotency_key=f"outreach_failed:late_nudge_1:{failure_code}",
                    meta={
                        "stage": "late_nudge_1",
                        "reason": failure_code or "unknown",
                    },
                )
                if _escalate_case(
                    db,
                    case=case,
                    reason_code=failure_code or "sms_delivery_unavailable",
                    now_utc=now_utc,
                    idempotency_key=f"escalated:outreach_failed:late_nudge_1",
                    extra_meta={"stage": "late_nudge_1"},
                ):
                    summary.escalated += 1
            else:
                case.state = "running_late"
                case.late_nudge_count = (case.late_nudge_count or 0) + 1
                case.last_nudge_at = now_utc
                case.updated_at = now_utc
                _record_event_idempotent(
                    db,
                    case=case,
                    event_type="late_nudge_sent",
                    actor_type="system",
                    idempotency_key="late_nudge_1",
                    meta={"sms_message_id": msg.id, "nudge_number": case.late_nudge_count},
                )
                summary.late_nudges_sent += 1

            case.next_check_at = _compute_next_check_at(case, booking_start_utc, now_utc)
            continue

        # Stage 1: Pre-appointment check-in (-15m to <+5m)
        if (
            minutes_since_start >= -CHECK_IN_LEAD_MINUTES
            and minutes_since_start < LATE_NUDGE_THRESHOLD_MINUTES
            and case.state == "monitoring"
        ):
            msg, failure_code = _send_workflow_sms_fail_closed(
                db,
                case=case,
                booking=booking,
                body=(
                    "Hi, friendly reminder that your appointment is coming up shortly. "
                    "Reply with your ETA if you are running a few minutes behind."
                ),
                stage_key="check_in",
                author_type="system",
            )
            if failure_code is not None or msg is None:
                _record_event_idempotent(
                    db,
                    case=case,
                    event_type="outreach_failed",
                    actor_type="system",
                    idempotency_key=f"outreach_failed:check_in:{failure_code}",
                    meta={
                        "stage": "check_in",
                        "reason": failure_code or "unknown",
                    },
                )
                if _escalate_case(
                    db,
                    case=case,
                    reason_code=failure_code or "sms_delivery_unavailable",
                    now_utc=now_utc,
                    idempotency_key="escalated:outreach_failed:check_in",
                    extra_meta={"stage": "check_in"},
                ):
                    summary.escalated += 1
            else:
                case.state = "check_in_sent"
                case.check_in_prompt_sent_at = now_utc
                case.updated_at = now_utc
                _record_event_idempotent(
                    db,
                    case=case,
                    event_type="check_in_sent",
                    actor_type="system",
                    idempotency_key="check_in",
                    meta={"sms_message_id": msg.id},
                )
                summary.check_ins_sent += 1

        case.next_check_at = _compute_next_check_at(case, booking_start_utc, now_utc)

    db.flush()
    return summary


def handle_inbound_sms_for_workflow(
    db: Session,
    conversation: SmsConversation,
    inbound_message: SmsMessage,
) -> Optional[AppointmentWorkflowCase]:
    """Inspect an inbound customer SMS for ETA/late/reschedule signals and update active case.

    Strictly non-blocking for normal AI/staff SMS handling and NEVER auto-reschedules or
    auto-cancels a booking.
    """
    raw_body = (getattr(inbound_message, "body", None) or "").strip()
    if not raw_body:
        return None

    wants_reschedule = bool(_RESCHEDULE_RE.search(raw_body))
    eta_match = _ETA_MINUTES_RE.search(raw_body)
    eta_minutes: Optional[int] = None
    if eta_match:
        try:
            parsed = int(eta_match.group(1))
            if 1 <= parsed <= 240:
                eta_minutes = parsed
        except ValueError:
            eta_minutes = None
    is_late_or_omw = bool(_LATE_OR_OMW_RE.search(raw_body))

    if not wants_reschedule and eta_minutes is None and not is_late_or_omw:
        return None

    # Locate active workflow case for this conversation or client+provider
    filters = [AppointmentWorkflowCase.conversation_id == conversation.id]
    if conversation.client_id is not None:
        filters.append(
            (AppointmentWorkflowCase.client_id == conversation.client_id)
            & (AppointmentWorkflowCase.provider_id == conversation.provider_id)
        )

    case = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == conversation.tenant_id,
            AppointmentWorkflowCase.state != "resolved",
            or_(*filters),
        )
        .order_by(AppointmentWorkflowCase.updated_at.desc(), AppointmentWorkflowCase.id.desc())
        .first()
    )
    if case is None:
        return None

    if case.conversation_id is None:
        case.conversation_id = conversation.id

    now_utc = _utcnow()
    msg_id = inbound_message.id

    if wants_reschedule:
        _escalate_case(
            db,
            case=case,
            reason_code="client_requested_reschedule",
            now_utc=now_utc,
            idempotency_key=f"inbound:{msg_id}:reschedule_request",
            actor_type="customer",
            extra_meta={"sms_message_id": msg_id},
        )
        _record_event_idempotent(
            db,
            case=case,
            event_type="reschedule_requested",
            actor_type="customer",
            idempotency_key=f"inbound:{msg_id}:reschedule_event",
            meta={"sms_message_id": msg_id},
        )
        db.flush()
        return case

    if eta_minutes is not None:
        case.reported_eta_minutes = eta_minutes
        case.reported_eta_at = now_utc
        case.expected_arrival_at = now_utc + timedelta(minutes=eta_minutes)
        case.state = "eta_received"
        case.next_check_at = case.expected_arrival_at + timedelta(
            minutes=ETA_OVERDUE_GRACE_MINUTES
        )
        case.updated_at = now_utc
        _record_event_idempotent(
            db,
            case=case,
            event_type="eta_reported",
            actor_type="customer",
            idempotency_key=f"inbound:{msg_id}:eta",
            meta={"sms_message_id": msg_id, "eta_minutes": eta_minutes},
        )
        db.flush()
        return case

    if is_late_or_omw:
        if case.state in ("monitoring", "check_in_sent"):
            case.state = "running_late"
        case.updated_at = now_utc
        _record_event_idempotent(
            db,
            case=case,
            event_type="client_late_update",
            actor_type="customer",
            idempotency_key=f"inbound:{msg_id}:late_update",
            meta={"sms_message_id": msg_id},
        )
        db.flush()
        return case

    return None


def reschedule_booking_atomically(
    db: Session,
    *,
    tenant_id: int,
    booking_id: int,
    new_start: datetime,
    new_end: datetime,
    actor_user_id: Optional[int] = None,
    actor_type: str = "staff",
    notify_client: bool = False,
    provider_id: Optional[int] = None,
) -> Booking:
    """Atomically reschedule a confirmed booking while preserving ``BookingStatus.CONFIRMED``.

    Protections:
    - Locks the ``Provider`` row via ``with_for_update()``.
    - Rejects overlaps against active ``BlockedTime`` intervals.
    - Wraps slot allocation replacement, resource release/re-allocation, itinerary
      recalculation (old & new dates), and ``OutboxEvent("booking.rescheduled")`` inside a
      ``db.begin_nested()`` savepoint so any slot collision rolls back cleanly with zero loss
      of original ``BookingSlotAllocation`` rows.
    - Keeps ``BookingStatus.CONFIRMED`` so Arrival v2 links and check-ins remain valid.
    """
    new_start_utc = normalize_to_utc(new_start)
    new_end_utc = normalize_to_utc(new_end)
    if new_end_utc <= new_start_utc:
        raise AppointmentWorkflowValidationError("new_end must be strictly after new_start.")

    booking_query = db.query(Booking).filter(
        Booking.id == booking_id,
        Booking.tenant_id == tenant_id,
    )
    if provider_id is not None:
        booking_query = booking_query.filter(Booking.provider_id == provider_id)
    booking = booking_query.first()
    if booking is None:
        raise AppointmentWorkflowNotFoundError("Booking not found in active scope.")

    if booking.status in TERMINAL_BOOKING_STATUSES:
        raise AppointmentWorkflowConflictError(
            f"Cannot reschedule a booking in terminal status '{booking.status.value}'."
        )

    # Lock provider row to serialize concurrent operational mutations
    provider = (
        db.query(Provider)
        .filter(Provider.id == booking.provider_id, Provider.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if provider is None:
        raise AppointmentWorkflowNotFoundError("Provider not found in active tenant.")

    # Reject overlaps against active BlockedTime intervals (provider-specific or company-wide)
    blocking_interval = (
        db.query(BlockedTime)
        .filter(
            BlockedTime.tenant_id == tenant_id,
            BlockedTime.active.is_(True),
            or_(
                BlockedTime.provider_id == booking.provider_id,
                BlockedTime.provider_id.is_(None),
            ),
            BlockedTime.start_time < new_end_utc,
            BlockedTime.end_time > new_start_utc,
        )
        .first()
    )
    if blocking_interval is not None:
        raise AppointmentWorkflowConflictError(
            "Requested new time overlaps a provider blocked period."
        )

    orig_start_utc = normalize_to_utc(booking.start_time)
    orig_end_utc = normalize_to_utc(booking.end_time)
    orig_date = orig_start_utc.date()
    orig_status = booking.status

    buf_before = max(15, booking.service.buffer_before if booking.service else 15)
    buf_after = max(15, booking.service.buffer_after if booking.service else 15)

    try:
        with db.begin_nested():
            # Keep CONFIRMED status for Arrival v2 compatibility
            booking.status = BookingStatus.CONFIRMED

            slot_allocation_service.reschedule_allocations_for_booking(
                db,
                booking=booking,
                new_start=new_start_utc,
                new_end=new_end_utc,
                buffer_before=buf_before,
                buffer_after=buf_after,
            )
            scheduling_service.release_resources(db, booking=booking, commit=False)
            scheduling_service.allocate_resources(db, booking=booking, commit=False)

            new_date = new_start_utc.date()
            recalculate_provider_itinerary(
                db, provider_id=booking.provider_id, target_date=new_date
            )
            if orig_date != new_date:
                recalculate_provider_itinerary(
                    db, provider_id=booking.provider_id, target_date=orig_date
                )

            payload = {
                "id": booking.id,
                "client_id": booking.client_id,
                "provider_id": booking.provider_id,
                "service_id": booking.service_id,
                "start_time": booking.start_time.isoformat() if booking.start_time else None,
                "end_time": booking.end_time.isoformat() if booking.end_time else None,
                "status": booking.status.value,
                "operational_reschedule": True,
            }
            create_outbox_event(
                db, "booking.rescheduled", payload, tenant_id=tenant_id
            )
            db.flush()
    except IntegrityError as exc:
        # Savepoint rolled back cleanly; restore in-memory ORM attributes to persisted state
        booking.start_time = orig_start_utc
        booking.end_time = orig_end_utc
        booking.status = orig_status
        db.expire(booking, ["slot_allocations", "resource_allocations"])
        err_lower = str(exc).lower()
        if slot_allocation_service.is_slot_allocation_conflict(exc) or (
            "bookings.provider_id" in err_lower and "bookings.start_time" in err_lower
        ):
            raise AppointmentWorkflowConflictError(
                "The requested new time slot conflicts with an existing allocation."
            ) from None
        raise
    except HTTPException as exc:
        booking.start_time = orig_start_utc
        booking.end_time = orig_end_utc
        booking.status = orig_status
        db.expire(booking, ["slot_allocations", "resource_allocations"])
        if exc.status_code == 409:
            raise AppointmentWorkflowConflictError(str(exc.detail)) from None
        raise

    # Update associated workflow case (if present)
    now_utc = _utcnow()
    case = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == tenant_id,
            AppointmentWorkflowCase.booking_id == booking.id,
        )
        .first()
    )
    if case is not None:
        case.state = "resolved"
        case.resolved_at = now_utc
        case.resolution_reason = "rescheduled"
        case.next_check_at = None
        case.updated_at = now_utc
        _record_event_idempotent(
            db,
            case=case,
            event_type="rescheduled",
            actor_type=actor_type,
            actor_user_id=actor_user_id,
            idempotency_key=f"reschedule:{uuid.uuid4()}",
            meta={
                "booking_id": booking.id,
                "old_start": orig_start_utc.isoformat(),
                "new_start": new_start_utc.isoformat(),
                "notify_client": bool(notify_client),
            },
        )
        if notify_client:
            formatted_time = new_start_utc.strftime("%Y-%m-%d %H:%M UTC")
            msg, failure_code = _send_workflow_sms_fail_closed(
                db,
                case=case,
                booking=booking,
                body=f"Your appointment has been updated to {formatted_time}.",
                stage_key=f"reschedule_notify:{int(now_utc.timestamp())}",
                author_type="system" if actor_user_id is None else "staff",
                actor_user_id=actor_user_id,
            )
            if failure_code is not None or msg is None:
                _record_event_idempotent(
                    db,
                    case=case,
                    event_type="reschedule_notification_failed",
                    actor_type=actor_type,
                    actor_user_id=actor_user_id,
                    idempotency_key=f"reschedule_notify_fail:{uuid.uuid4()}",
                    meta={"reason": failure_code or "sms_delivery_unavailable"},
                )
            else:
                _record_event_idempotent(
                    db,
                    case=case,
                    event_type="reschedule_notification_sent",
                    actor_type=actor_type,
                    actor_user_id=actor_user_id,
                    idempotency_key=f"reschedule_notify_sent:{msg.id}",
                    meta={"sms_message_id": msg.id},
                )

    db.flush()
    return booking


def _get_scoped_case(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    provider_id: Optional[int] = None,
) -> AppointmentWorkflowCase:
    query = db.query(AppointmentWorkflowCase).filter(
        AppointmentWorkflowCase.id == case_id,
        AppointmentWorkflowCase.tenant_id == tenant_id,
    )
    if provider_id is not None:
        query = query.filter(AppointmentWorkflowCase.provider_id == provider_id)
    case = query.first()
    if case is None:
        raise AppointmentWorkflowNotFoundError("Appointment workflow case not found.")
    return case


def record_staff_eta(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    eta_minutes: int,
    actor_user_id: int,
    provider_id: Optional[int] = None,
) -> AppointmentWorkflowCase:
    """Record a staff-entered ETA on an active workflow case."""
    case = _get_scoped_case(
        db, tenant_id=tenant_id, case_id=case_id, provider_id=provider_id
    )
    if case.state == "resolved":
        raise AppointmentWorkflowConflictError("Cannot record ETA on a resolved case.")

    now_utc = _utcnow()
    case.reported_eta_minutes = eta_minutes
    case.reported_eta_at = now_utc
    case.expected_arrival_at = now_utc + timedelta(minutes=eta_minutes)
    case.state = "eta_received"
    case.next_check_at = case.expected_arrival_at + timedelta(
        minutes=ETA_OVERDUE_GRACE_MINUTES
    )
    case.updated_at = now_utc

    _record_event_idempotent(
        db,
        case=case,
        event_type="eta_recorded_by_staff",
        actor_type="staff",
        actor_user_id=actor_user_id,
        idempotency_key=f"staff_eta:{uuid.uuid4()}",
        meta={"eta_minutes": eta_minutes},
    )
    db.flush()
    return case


def send_manual_nudge(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    actor_user_id: int,
    message: Optional[str] = None,
    provider_id: Optional[int] = None,
) -> AppointmentWorkflowCase:
    """Send an explicit staff-triggered operational nudge SMS, failing closed if blocked."""
    case = _get_scoped_case(
        db, tenant_id=tenant_id, case_id=case_id, provider_id=provider_id
    )
    if case.state == "resolved":
        raise AppointmentWorkflowConflictError("Cannot send nudge on a resolved case.")

    booking = (
        db.query(Booking)
        .filter(Booking.id == case.booking_id, Booking.tenant_id == tenant_id)
        .first()
    )
    if booking is None:
        raise AppointmentWorkflowNotFoundError("Associated booking not found.")

    now_utc = _utcnow()
    body = (message or "").strip() or (
        "Hi, checking in regarding your appointment. Please reply with your ETA or let us know if you need help."
    )
    nudge_seq = (case.late_nudge_count or 0) + 1
    msg, failure_code = _send_workflow_sms_fail_closed(
        db,
        case=case,
        booking=booking,
        body=body,
        stage_key=f"manual_nudge_{nudge_seq}_{int(now_utc.timestamp())}",
        author_type="staff",
        actor_user_id=actor_user_id,
    )
    if failure_code is not None or msg is None:
        _record_event_idempotent(
            db,
            case=case,
            event_type="manual_nudge_failed",
            actor_type="staff",
            actor_user_id=actor_user_id,
            idempotency_key=f"manual_nudge_fail:{uuid.uuid4()}",
            meta={"reason": failure_code or "sms_delivery_unavailable"},
        )
        _escalate_case(
            db,
            case=case,
            reason_code=failure_code or "sms_delivery_unavailable",
            now_utc=now_utc,
            idempotency_key=f"escalated:manual_nudge_fail:{uuid.uuid4()}",
            actor_type="staff",
            actor_user_id=actor_user_id,
        )
        db.flush()
        raise AppointmentWorkflowDeliveryError(
            f"Manual nudge blocked ({failure_code or 'sms_delivery_unavailable'}).",
            reason_code=failure_code or "sms_delivery_unavailable",
        )

    case.late_nudge_count = nudge_seq
    case.last_nudge_at = now_utc
    if case.state == "monitoring":
        case.state = "check_in_sent"
    case.updated_at = now_utc

    _record_event_idempotent(
        db,
        case=case,
        event_type="manual_nudge_sent",
        actor_type="staff",
        actor_user_id=actor_user_id,
        idempotency_key=f"manual_nudge:{msg.id}",
        meta={"sms_message_id": msg.id, "nudge_number": nudge_seq},
    )
    db.flush()
    return case


def resolve_workflow_case(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    resolution_reason: str,
    actor_user_id: int,
    mark_no_show: bool = False,
    provider_id: Optional[int] = None,
) -> AppointmentWorkflowCase:
    """Resolve a workflow case and optionally mark the booking as NO_SHOW (explicit staff action)."""
    case = _get_scoped_case(
        db, tenant_id=tenant_id, case_id=case_id, provider_id=provider_id
    )
    now_utc = _utcnow()

    if mark_no_show:
        booking = (
            db.query(Booking)
            .filter(Booking.id == case.booking_id, Booking.tenant_id == tenant_id)
            .first()
        )
        if booking is None:
            raise AppointmentWorkflowNotFoundError("Associated booking not found.")
        if booking.status not in TERMINAL_BOOKING_STATUSES:
            booking.status = BookingStatus.NO_SHOW
            slot_allocation_service.release_allocations_for_booking(db, booking.id)
            scheduling_service.release_resources(db, booking=booking, commit=False)
            payload = {
                "id": booking.id,
                "client_id": booking.client_id,
                "provider_id": booking.provider_id,
                "service_id": booking.service_id,
                "status": booking.status.value,
            }
            create_outbox_event(db, "booking.no_show", payload, tenant_id=tenant_id)

    case.state = "resolved"
    case.resolved_at = now_utc
    case.resolution_reason = resolution_reason.strip()[:64]
    case.next_check_at = None
    case.updated_at = now_utc

    _record_event_idempotent(
        db,
        case=case,
        event_type="resolved",
        actor_type="staff",
        actor_user_id=actor_user_id,
        idempotency_key=f"resolved:{uuid.uuid4()}",
        meta={
            "resolution_reason": case.resolution_reason,
            "mark_no_show": bool(mark_no_show),
        },
    )
    db.flush()
    return case


def set_workflow_pause(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    paused: bool,
    actor_user_id: int,
    provider_id: Optional[int] = None,
) -> AppointmentWorkflowCase:
    """Pause or resume automated monitoring for a workflow case."""
    case = _get_scoped_case(
        db, tenant_id=tenant_id, case_id=case_id, provider_id=provider_id
    )
    now_utc = _utcnow()
    case.automation_paused = bool(paused)
    case.updated_at = now_utc

    _record_event_idempotent(
        db,
        case=case,
        event_type="automation_paused" if paused else "automation_resumed",
        actor_type="staff",
        actor_user_id=actor_user_id,
        idempotency_key=f"pause:{int(paused)}:{uuid.uuid4()}",
        meta={"automation_paused": bool(paused)},
    )
    db.flush()
    return case


def serialize_case_summary(
    db: Session,
    case: AppointmentWorkflowCase,
) -> Dict[str, Any]:
    """Build enriched summary dict for API responses."""
    booking = case.booking
    arrival = (
        db.query(SmsArrivalSession)
        .filter(
            SmsArrivalSession.booking_id == case.booking_id,
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
        )
        .order_by(SmsArrivalSession.id.desc())
        .first()
    )
    return {
        "id": case.id,
        "tenant_id": case.tenant_id,
        "booking_id": case.booking_id,
        "provider_id": case.provider_id,
        "client_id": case.client_id,
        "conversation_id": case.conversation_id,
        "state": case.state,
        "automation_paused": case.automation_paused,
        "check_in_prompt_sent_at": case.check_in_prompt_sent_at,
        "late_nudge_count": case.late_nudge_count,
        "last_nudge_at": case.last_nudge_at,
        "reported_eta_minutes": case.reported_eta_minutes,
        "reported_eta_at": case.reported_eta_at,
        "expected_arrival_at": case.expected_arrival_at,
        "escalated_at": case.escalated_at,
        "escalation_reason": case.escalation_reason,
        "resolved_at": case.resolved_at,
        "resolution_reason": case.resolution_reason,
        "next_check_at": case.next_check_at,
        "created_at": case.created_at,
        "updated_at": case.updated_at,
        "booking_start_time": booking.start_time if booking else None,
        "booking_end_time": booking.end_time if booking else None,
        "booking_status": (
            booking.status.value
            if booking and hasattr(booking.status, "value")
            else (str(booking.status) if booking else None)
        ),
        "service_name": (
            booking.service.name if booking and booking.service else None
        ),
        "provider_name": case.provider.name if case.provider else None,
        "client_name": case.client.name if case.client else None,
        "arrived_at": arrival.arrived_at if arrival else None,
    }


def list_workflow_cases(
    db: Session,
    *,
    tenant_id: int,
    bucket: Optional[str] = None,
    state: Optional[str] = None,
    provider_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """List tenant-scoped (and optionally provider-scoped) workflow cases."""
    query = (
        db.query(AppointmentWorkflowCase)
        .options(
            selectinload(AppointmentWorkflowCase.booking).selectinload(Booking.service),
            selectinload(AppointmentWorkflowCase.provider),
            selectinload(AppointmentWorkflowCase.client),
        )
        .filter(AppointmentWorkflowCase.tenant_id == tenant_id)
    )
    if provider_id is not None:
        query = query.filter(AppointmentWorkflowCase.provider_id == provider_id)

    if state:
        query = query.filter(AppointmentWorkflowCase.state == state)
    elif bucket:
        b = bucket.lower()
        if b == "active":
            query = query.filter(AppointmentWorkflowCase.state != "resolved")
        elif b == "escalated":
            query = query.filter(AppointmentWorkflowCase.state == "escalated")
        elif b == "eta_received":
            query = query.filter(AppointmentWorkflowCase.state == "eta_received")
        elif b == "resolved":
            query = query.filter(AppointmentWorkflowCase.state == "resolved")

    cases = (
        query.order_by(
            AppointmentWorkflowCase.updated_at.desc(),
            AppointmentWorkflowCase.id.desc(),
        )
        .limit(200)
        .all()
    )
    return [serialize_case_summary(db, c) for c in cases]


def get_workflow_case_detail(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    provider_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Retrieve a single workflow case with its full audit event timeline."""
    query = (
        db.query(AppointmentWorkflowCase)
        .options(
            selectinload(AppointmentWorkflowCase.booking).selectinload(Booking.service),
            selectinload(AppointmentWorkflowCase.provider),
            selectinload(AppointmentWorkflowCase.client),
            selectinload(AppointmentWorkflowCase.events),
        )
        .filter(
            AppointmentWorkflowCase.id == case_id,
            AppointmentWorkflowCase.tenant_id == tenant_id,
        )
    )
    if provider_id is not None:
        query = query.filter(AppointmentWorkflowCase.provider_id == provider_id)
    case = query.first()
    if case is None:
        raise AppointmentWorkflowNotFoundError("Appointment workflow case not found.")

    payload = serialize_case_summary(db, case)
    payload["events"] = list(case.events)
    return payload


async def start_appointment_workflow_worker_loop(
    interval_seconds: float = 60.0,
    stop_event: Optional[asyncio.Event] = None,
) -> None:
    """Continuous async runner for appointment workflow monitoring with graceful shutdown."""
    if stop_event is None:
        stop_event = asyncio.Event()

    logger.info(
        "Appointment workflow monitor worker started (interval=%.1fs)",
        interval_seconds,
    )

    while not stop_event.is_set():
        try:
            from ...db.database import SessionLocal

            def _run_once() -> WorkflowCheckSummary:
                db = SessionLocal()
                try:
                    result = process_appointment_workflow_checks(db)
                    db.commit()
                    return result
                except Exception:
                    db.rollback()
                    raise
                finally:
                    db.close()

            summary = await asyncio.to_thread(_run_once)
            if (
                summary.cases_created
                or summary.check_ins_sent
                or summary.late_nudges_sent
                or summary.escalated
                or summary.auto_resolved
            ):
                logger.info(
                    "Appointment workflow tick complete: checked=%d created=%d check_ins=%d nudges=%d escalated=%d resolved=%d",
                    summary.checked_bookings,
                    summary.cases_created,
                    summary.check_ins_sent,
                    summary.late_nudges_sent,
                    summary.escalated,
                    summary.auto_resolved,
                )
        except Exception:
            logger.error(
                "Appointment workflow monitor tick failed",
                exc_info=True,
            )

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass

    logger.info("Appointment workflow monitor worker stopped gracefully")


ACTIVE_APPOINTMENT_WORKFLOW_STATES = frozenset(
    {
        "monitoring",
        "check_in_sent",
        "confirmed_on_time",
        "running_late",
        "late_nudge_sent",
        "reschedule_requested",
        "escalated",
    }
)


def has_active_appointment_workflow_case(
    db: Session,
    *,
    tenant_id: int,
    conversation_id: Optional[int] = None,
    client_id: Optional[int] = None,
) -> bool:
    """Return True if an active (non-resolved) appointment workflow case exists for this conversation/client.

    Used as a hard-stop guard in the SMS inbound and AI orchestrator pipelines so
    autonomous AI replies do not collide with live late-client/ETA/check-in workflows.
    """
    if conversation_id is None and client_id is None:
        return False

    query = db.query(AppointmentWorkflowCase.id).filter(
        AppointmentWorkflowCase.tenant_id == tenant_id,
        AppointmentWorkflowCase.state.in_(ACTIVE_APPOINTMENT_WORKFLOW_STATES),
        AppointmentWorkflowCase.resolved_at.is_(None),
    )

    conditions = []
    if conversation_id is not None:
        conditions.append(AppointmentWorkflowCase.conversation_id == conversation_id)
    if client_id is not None:
        conditions.append(AppointmentWorkflowCase.client_id == client_id)

    if not conditions:
        return False

    return query.filter(or_(*conditions)).first() is not None
