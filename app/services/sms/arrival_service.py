"""Secure booking-linked arrival sessions, Arrivals v2 lifecycle engine, and stateful WebRTC calls."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import random
import re
import secrets
from typing import Any, Optional, Sequence

from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...models.booking import Booking
from ...models.client import Client
from ...models.location import Location
from ...models.outbox import OutboxEvent
from ...models.provider import Provider
from ...models.service import Service
from ...models.short_link import ShortLink
from ...models.sms_account import SmsAccount
from ...models.sms_arrival import (
    SmsArrivalCallSession,
    SmsArrivalCallSignal,
    SmsArrivalMessage,
    SmsArrivalSession,
)
from ...models.sms_conversation import SmsConversation
from ...models.sms_outbox import SmsConversationEvent
from ...models.tenant import Tenant
from .arrival_event_broker import arrival_event_broker
from .operational_settings_service import (
    DEFAULT_ARRIVAL_SMS_KEYWORDS,
    build_webrtc_ice_servers,
    get_or_create_operational_settings,
    normalize_quick_replies,
    redact_phone_numbers,
)
from .operations_service import (
    detect_mms_image_type,
    load_mms_image_bytes,
    resolve_mms_media_path,
)
from .outbound_service import enqueue_outbound_message_transactional

logger = logging.getLogger(__name__)

ARRIVAL_TOKEN_MAX_AGE = timedelta(days=7)
ARRIVAL_POST_BOOKING_GRACE = timedelta(hours=4)
ARRIVAL_ALERT_INTERVAL_SECONDS = 60
ARRIVAL_MESSAGE_MAX_LENGTH = 2000
ARRIVAL_SIGNAL_MAX_BYTES = 100_000
ALLOWED_CALL_SIGNAL_TYPES = frozenset({"offer", "answer", "ice_candidate", "hangup", "reject"})
ALLOWED_CALL_SENDER_ROLES = frozenset({"staff", "customer"})

ROOM_DETAILS_EXPIRY_CAP_MINUTES = 15
BOOKING_END_WARNING_MINUTES = 5
BOOKING_END_ALARM_REPEAT_SECONDS = 90
ACK_FOLLOWUP_MINUTES = 2
FIVE_MIN_FOLLOWUP_MINUTES = 6
CALL_RINGING_TIMEOUT_SECONDS = 60
DEFERRED_WAIT_MSG_MIN_SECONDS = 60
DEFERRED_WAIT_MSG_MAX_SECONDS = 90
DEFERRED_AI_REPLY_MIN_SECONDS = 30
DEFERRED_AI_REPLY_MAX_SECONDS = 45
MAX_ARRIVAL_REPEAT_ALERTS = 10
MAX_BOOKING_END_ALARMS = 5
BUSY_WAIT_SMS_TEXT = (
    "So sorry, I'm just freshening up and getting ready — "
    "I'll message you here in just a few minutes!"
)


class ArrivalNotFoundError(LookupError):
    """No session is available within the requested security scope."""


class ArrivalExpiredError(LookupError):
    """The arrival capability is no longer valid."""


class ArrivalStateError(ValueError):
    """The lifecycle transition is not permitted."""


class ArrivalWindowClosedError(ArrivalStateError):
    """The requested action is outside the configured arrival or management window."""


class ArrivalDeliveryError(RuntimeError):
    """Fail-closed outbound SMS/MMS delivery failure on an arrival action."""


@dataclass(frozen=True)
class ArrivalInvitation:
    """One-time return value for an invitation producer.

    ``token`` is never persisted or logged. The eventual reminder/link producer
    must commit the session and invitation atomically before exposing the token.
    """

    session: SmsArrivalSession
    token: str
    expires_at: datetime


@dataclass(frozen=True)
class ScopedArrival:
    session: SmsArrivalSession
    booking: Booking
    conversation: SmsConversation
    account: SmsAccount


@dataclass(frozen=True)
class ArrivalMutation:
    scoped: ScopedArrival
    changed: bool
    deferred: bool = False


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def hash_arrival_token(token: str) -> str:
    """Return the SHA-256 digest stored for a bearer arrival capability."""

    normalized = (token or "").strip()
    if len(normalized) < 24 or len(normalized) > 512:
        raise ArrivalNotFoundError("arrival session is unavailable")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def arrival_expires_at(arrival: SmsArrivalSession, booking: Booking) -> datetime:
    """Compute bounded expiry, honoring any explicit room-details expiry cap."""

    created_at = _as_utc(arrival.created_at)
    booking_end = _as_utc(booking.end_time)
    base_expiry = min(
        created_at + ARRIVAL_TOKEN_MAX_AGE,
        booking_end + ARRIVAL_POST_BOOKING_GRACE,
    )
    if arrival.expires_at is not None:
        return min(base_expiry, _as_utc(arrival.expires_at))
    return base_expiry


def _booking_status(booking: Booking) -> str:
    value = getattr(booking.status, "value", booking.status)
    return str(value or "").lower()


def _booking_duration_minutes(db: Session, booking: Booking) -> int:
    if booking.start_time is not None and booking.end_time is not None:
        delta_min = int((_as_utc(booking.end_time) - _as_utc(booking.start_time)).total_seconds() // 60)
        if delta_min > 0:
            return delta_min
    service = (
        db.query(Service.duration)
        .filter(Service.id == booking.service_id, Service.tenant_id == booking.tenant_id)
        .first()
    )
    if service and service[0] and int(service[0]) > 0:
        return int(service[0])
    return 60


def _validate_scope(
    *,
    tenant_id: int,
    booking: Booking,
    conversation: SmsConversation,
    account: SmsAccount,
    client_tenant_id: int,
    provider_tenant_id: int,
    service_tenant_id: int,
) -> None:
    """Enforce the transitive tenant/provider/account/client boundary."""

    if tenant_id <= 0:
        raise ArrivalNotFoundError("arrival session is unavailable")
    if booking.tenant_id != tenant_id or conversation.tenant_id != tenant_id:
        raise ArrivalNotFoundError("arrival session is unavailable")
    if account.tenant_id != tenant_id or conversation.sms_account_id != account.id:
        raise ArrivalNotFoundError("arrival session is unavailable")
    if client_tenant_id != tenant_id or provider_tenant_id != tenant_id:
        raise ArrivalNotFoundError("arrival session is unavailable")
    if service_tenant_id != tenant_id:
        raise ArrivalNotFoundError("arrival session is unavailable")
    if account.provider_id is not None:
        if account.provider_id != booking.provider_id or conversation.provider_id != booking.provider_id:
            raise ArrivalNotFoundError("arrival session is unavailable")
    else:
        if conversation.provider_id not in (None, booking.provider_id):
            raise ArrivalNotFoundError("arrival session is unavailable")
    if conversation.client_id != booking.client_id:
        raise ArrivalNotFoundError("arrival session is unavailable")


def _scoped_query(db: Session):
    return (
        db.query(
            SmsArrivalSession,
            Booking,
            SmsConversation,
            SmsAccount,
            Client.tenant_id.label("client_tenant_id"),
            Provider.tenant_id.label("provider_tenant_id"),
            Service.tenant_id.label("service_tenant_id"),
        )
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .join(SmsConversation, SmsConversation.id == SmsArrivalSession.conversation_id)
        .join(SmsAccount, SmsAccount.id == SmsConversation.sms_account_id)
        .join(Client, Client.id == Booking.client_id)
        .join(Provider, Provider.id == Booking.provider_id)
        .join(Service, Service.id == Booking.service_id)
    )


def _to_scoped(row) -> ScopedArrival:
    (
        arrival,
        booking,
        conversation,
        account,
        client_tenant_id,
        provider_tenant_id,
        service_tenant_id,
    ) = row
    _validate_scope(
        tenant_id=booking.tenant_id,
        booking=booking,
        conversation=conversation,
        account=account,
        client_tenant_id=client_tenant_id,
        provider_tenant_id=provider_tenant_id,
        service_tenant_id=service_tenant_id,
    )
    return ScopedArrival(arrival, booking, conversation, account)


def _revoke_session_short_links(
    db: Session,
    *,
    tenant_id: int,
    arrival_session_id: int,
    now: datetime,
) -> int:
    return (
        db.query(ShortLink)
        .filter(
            ShortLink.tenant_id == tenant_id,
            ShortLink.arrival_session_id == arrival_session_id,
            ShortLink.revoked_at.is_(None),
        )
        .update({"revoked_at": now}, synchronize_session=False)
    )


def _clear_session_timers(session: SmsArrivalSession) -> None:
    session.next_alert_at = None
    session.deferred_loud_alert_at = None
    session.deferred_wait_msg_due_at = None
    session.deferred_ai_reply_due_at = None
    session.followup_alert_at = None
    session.followup_reason = None
    session.followup_alert_active = False
    session.booking_end_alarm_at = None
    session.booking_end_alarm_active = False
    session.voice_guard_until = None


def create_arrival_session(
    db: Session,
    tenant_id: int,
    conversation_id: int,
    booking_id: int,
    *,
    now: Optional[datetime] = None,
) -> ArrivalInvitation:
    """Create a digest-backed arrival capability after verifying all scopes.

    Re-issuing an arrival link for a booking cleanly closes any prior active/invited
    sessions for that booking and revokes their ShortLinks.
    """

    current_time = _as_utc(now or datetime.now(timezone.utc))
    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
        .first()
    )
    conversation = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.id == conversation_id,
            SmsConversation.tenant_id == tenant_id,
        )
        .first()
    )
    if booking is None or conversation is None or conversation.sms_account_id is None:
        raise ArrivalNotFoundError("arrival session is unavailable")
    account = (
        db.query(SmsAccount)
        .filter(
            SmsAccount.id == conversation.sms_account_id,
            SmsAccount.tenant_id == tenant_id,
        )
        .first()
    )
    if account is None:
        raise ArrivalNotFoundError("arrival session is unavailable")
    client_scope = (
        db.query(Client.id)
        .filter(Client.id == booking.client_id, Client.tenant_id == tenant_id)
        .first()
    )
    provider_scope = (
        db.query(Provider.id)
        .filter(Provider.id == booking.provider_id, Provider.tenant_id == tenant_id)
        .first()
    )
    service_scope = (
        db.query(Service.id)
        .filter(Service.id == booking.service_id, Service.tenant_id == tenant_id)
        .first()
    )
    if client_scope is None or provider_scope is None or service_scope is None:
        raise ArrivalNotFoundError("arrival session is unavailable")
    _validate_scope(
        tenant_id=tenant_id,
        booking=booking,
        conversation=conversation,
        account=account,
        client_tenant_id=tenant_id,
        provider_tenant_id=tenant_id,
        service_tenant_id=tenant_id,
    )
    if _booking_status(booking) != "confirmed":
        raise ArrivalStateError("arrival invitations require a confirmed booking")
    if _as_utc(booking.end_time) + ARRIVAL_POST_BOOKING_GRACE <= current_time:
        raise ArrivalExpiredError("arrival session is unavailable")

    # Revoke-on-reissue: close any prior open sessions for this booking and revoke their ShortLinks
    prior_sessions = (
        db.query(SmsArrivalSession)
        .filter(
            SmsArrivalSession.booking_id == booking_id,
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
        )
        .all()
    )
    for prior in prior_sessions:
        prior.status = "closed"
        prior.closed_at = current_time
        _clear_session_timers(prior)
        _revoke_session_short_links(
            db,
            tenant_id=tenant_id,
            arrival_session_id=prior.id,
            now=current_time,
        )

    raw_token = secrets.token_urlsafe(32)
    computed_expiry = min(
        current_time + ARRIVAL_TOKEN_MAX_AGE,
        _as_utc(booking.end_time) + ARRIVAL_POST_BOOKING_GRACE,
    )
    arrival = SmsArrivalSession(
        conversation_id=conversation_id,
        booking_id=booking_id,
        token=hash_arrival_token(raw_token),
        status="invited",
        expires_at=computed_expiry,
        created_at=current_time,
        last_activity_at=current_time,
    )
    db.add(arrival)
    db.flush()
    expires_at = arrival_expires_at(arrival, booking)
    logger.info("arrival_session_created")
    return ArrivalInvitation(session=arrival, token=raw_token, expires_at=expires_at)


def resolve_arrival_token(
    db: Session,
    token: str,
    *,
    now: Optional[datetime] = None,
    lock_for_update: bool = False,
) -> ScopedArrival:
    """Resolve a digest-backed token, rejecting closed, expired, or non-confirmed sessions."""

    raw_token = (token or "").strip()
    digest = hash_arrival_token(raw_token)
    query = _scoped_query(db).filter(
        or_(SmsArrivalSession.token == digest, SmsArrivalSession.token == raw_token)
    )
    if lock_for_update:
        query = query.with_for_update(of=[SmsArrivalSession, Booking])
    row = query.first()
    if row is None:
        raise ArrivalNotFoundError("arrival session is unavailable")
    scoped = _to_scoped(row)
    from ...core.clock import bind_request_sandbox_clock, tenant_now

    is_sandbox_row = (
        db.query(Tenant.is_sandbox)
        .filter(Tenant.id == scoped.booking.tenant_id)
        .first()
    )
    if is_sandbox_row and bool(is_sandbox_row[0]):
        bind_request_sandbox_clock(db, scoped.booking.tenant_id)
    current_time = _as_utc(now or tenant_now(scoped.booking.tenant_id, db))
    if scoped.session.status == "closed" or scoped.session.closed_at is not None:
        raise ArrivalExpiredError("arrival session is unavailable")
    if arrival_expires_at(scoped.session, scoped.booking) <= current_time:
        raise ArrivalExpiredError("arrival session is unavailable")
    if _booking_status(scoped.booking) != "confirmed":
        raise ArrivalStateError("booking is not eligible for arrival")
    return scoped


def compute_arrival_state(
    session: SmsArrivalSession,
    booking: Booking,
    *,
    now: Optional[datetime] = None,
) -> str:
    """Compute the lifecycle state string for an arrival session."""

    current_time = _as_utc(now or datetime.now(timezone.utc))
    if session.status == "closed" or session.closed_at is not None:
        return "closed"
    if session.acknowledged_at is not None:
        return "acknowledged"
    if arrival_expires_at(session, booking) <= current_time or session.status == "expired":
        return "expired"
    if session.arrived_at is not None:
        return "arrived"
    return "invited"


def session_ids_with_customer_messages(
    db: Session,
    session_ids: Sequence[int],
) -> set[int]:
    """Return the subset of arrival session IDs that have at least one non-empty customer message."""

    ids = [int(sid) for sid in session_ids if sid is not None]
    if not ids:
        return set()
    rows = (
        db.query(
            SmsArrivalMessage.arrival_session_id,
            SmsArrivalMessage.body,
            SmsArrivalMessage.media_rel_path,
        )
        .filter(
            SmsArrivalMessage.arrival_session_id.in_(ids),
            SmsArrivalMessage.sender_type == "customer",
        )
        .all()
    )
    return {
        int(session_id)
        for session_id, body, media_rel_path in rows
        if (body and body.strip()) or (media_rel_path and media_rel_path.strip())
    }


def compute_arrival_window_info(
    db: Session,
    scoped: ScopedArrival,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Compute check-in window, chat/call gating, and client reschedule/cancel permissions."""

    current_time = _as_utc(now or datetime.now(timezone.utc))
    cfg = get_or_create_operational_settings(db, scoped.booking.tenant_id)
    start_utc = _as_utc(scoped.booking.start_time)
    before_min = max(0, int(cfg.arrival_window_before_minutes or 0))
    after_min = max(0, int(cfg.arrival_window_after_minutes or 0))
    cutoff_min = max(0, int(cfg.client_manage_cutoff_minutes or 0))

    window_opens_at = start_utc - timedelta(minutes=before_min)
    window_closes_at = start_utc + timedelta(minutes=after_min)

    window_reason: Optional[str] = None
    if current_time < window_opens_at:
        window_open = False
        window_reason = "too_early"
    elif current_time > window_closes_at:
        window_open = False
        window_reason = "too_late"
    else:
        window_open = True

    state = compute_arrival_state(scoped.session, scoped.booking, now=current_time)
    is_terminal = state in ("closed", "expired")
    checked_in = scoped.session.arrived_at is not None

    require_checkin = bool(cfg.require_checkin_for_chat_and_call)
    chat_enabled = bool(cfg.arrival_chat_enabled)
    call_enabled = bool(cfg.voice_call_enabled)
    allow_call_before = bool(cfg.allow_call_before_checkin)

    can_check_in = (not is_terminal) and (not checked_in) and window_open
    can_chat = (not is_terminal) and chat_enabled and (checked_in or not require_checkin)
    can_call = (
        (not is_terminal)
        and call_enabled
        and (checked_in or allow_call_before or not require_checkin)
    )

    manage_cutoff_at = start_utc - timedelta(minutes=cutoff_min)
    within_manage_window = (
        (not is_terminal)
        and (not checked_in)
        and (_booking_status(scoped.booking) == "confirmed")
        and (current_time < manage_cutoff_at)
    )
    already_rescheduled = int(getattr(scoped.booking, "reschedule_count", 0) or 0) >= 1

    return {
        "window_open": window_open,
        "window_opens_at": window_opens_at,
        "window_closes_at": window_closes_at,
        "window_reason": window_reason,
        "can_check_in": can_check_in,
        "can_chat": can_chat,
        "can_call": can_call,
        "can_reschedule": within_manage_window and not already_rescheduled,
        "can_cancel": within_manage_window,
        "already_rescheduled": already_rescheduled,
        "manage_cutoff_at": manage_cutoff_at,
        "voice_call_enabled": call_enabled,
        "arrival_chat_enabled": chat_enabled,
        "require_checkin_for_chat_and_call": require_checkin,
    }


def _effective_room_end(db: Session, session: SmsArrivalSession, booking: Booking) -> datetime:
    if booking.actual_end_time is not None:
        return _as_utc(booking.actual_end_time)
    duration_min = _booking_duration_minutes(db, booking)
    booking_end = _as_utc(booking.end_time)
    if booking.actual_start_time is not None:
        actual_end = _as_utc(booking.actual_start_time) + timedelta(minutes=duration_min)
        return max(booking_end, actual_end)
    if session.room_details_sent_at is not None:
        sent_end = _as_utc(session.room_details_sent_at) + timedelta(minutes=duration_min)
        return max(booking_end, sent_end)
    return booking_end


def find_in_room_arrival_session(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    exclude_session_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Optional[tuple[SmsArrivalSession, Booking, datetime]]:
    """Find an active in-room session for the same provider whose appointment has not yet ended."""

    current_time = _as_utc(now or datetime.now(timezone.utc))
    query = (
        db.query(SmsArrivalSession, Booking)
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .filter(
            Booking.tenant_id == tenant_id,
            Booking.provider_id == provider_id,
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
            SmsArrivalSession.room_details_sent_at.isnot(None),
        )
        .order_by(SmsArrivalSession.room_details_sent_at.desc())
    )
    if exclude_session_id is not None:
        query = query.filter(SmsArrivalSession.id != exclude_session_id)

    for sess, booking in query.all():
        room_end = _effective_room_end(db, sess, booking)
        if room_end > current_time:
            return sess, booking, room_end
    return None


def _promote_deferred_arrivals_for_provider(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    now: datetime,
) -> int:
    """Promote any deferred arriving guests for a provider immediately to loud arrival_activated."""

    rows = (
        db.query(SmsArrivalSession, Booking)
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .filter(
            Booking.tenant_id == tenant_id,
            Booking.provider_id == provider_id,
            SmsArrivalSession.status == "arrived",
            SmsArrivalSession.acknowledged_at.is_(None),
            SmsArrivalSession.closed_at.is_(None),
            SmsArrivalSession.deferred_loud_alert_at.isnot(None),
        )
        .all()
    )
    promoted = 0
    for sess, booking in rows:
        sess.deferred_loud_alert_at = None
        sess.last_alert_at = now
        sess.next_alert_at = now + timedelta(seconds=ARRIVAL_ALERT_INTERVAL_SECONDS)
        sess.alert_count = int(sess.alert_count or 0) + 1
        db.flush()
        arrival_event_broker.publish_tenant_event(
            tenant_id,
            "arrival_activated",
            {
                "arrival_session_id": sess.id,
                "booking_id": booking.id,
                "arrived_at": sess.arrived_at.isoformat() if sess.arrived_at else now.isoformat(),
                "promoted_from_deferred": True,
                "title": "Waiting Customer Ready",
                "bodyLines": ["Previous appointment ended — waiting guest needs room details."],
            },
        )
        promoted += 1
    return promoted


def mark_customer_arrived(
    db: Session,
    token: str,
    *,
    now: Optional[datetime] = None,
    enforce_window: bool = True,
    lock_for_update: bool = False,
) -> ArrivalMutation:
    """Idempotently mark a valid customer arrival, enforcing check-in window and in-room collision."""

    current_time = _as_utc(now or datetime.now(timezone.utc))
    scoped = resolve_arrival_token(
        db,
        token,
        now=current_time,
        lock_for_update=lock_for_update,
    )
    return _mark_scoped_customer_arrived(db, scoped, current_time, enforce_window=enforce_window)


def _mark_customer_arrived_for_conversation(
    db: Session,
    *,
    tenant_id: int,
    conversation_id: int,
    booking_id: int,
    arrival_id: int,
    now: Optional[datetime] = None,
    source: str = "arrival_capability",
) -> ArrivalMutation:
    """Use the canonical arrival transition for a server-scoped SMS session.

    This is an internal service operation, not a public capability endpoint.
    Its caller must bind the identifiers to the verified SMS conversation.
    """
    current_time = _as_utc(now or datetime.now(timezone.utc))
    row = (
        _scoped_query(db)
        .filter(
            SmsArrivalSession.id == arrival_id,
            SmsArrivalSession.conversation_id == conversation_id,
            SmsArrivalSession.booking_id == booking_id,
            Booking.tenant_id == tenant_id,
            SmsConversation.tenant_id == tenant_id,
            SmsAccount.tenant_id == tenant_id,
        )
        .with_for_update(of=[SmsArrivalSession, Booking])
        .first()
    )
    if row is None:
        raise ArrivalNotFoundError("arrival session is unavailable")
    scoped = _to_scoped(row)
    if scoped.session.status in {"closed", "expired"} or scoped.session.closed_at is not None:
        raise ArrivalExpiredError("arrival session is unavailable")
    if arrival_expires_at(scoped.session, scoped.booking) <= current_time:
        raise ArrivalExpiredError("arrival session is unavailable")
    if _booking_status(scoped.booking) != "confirmed":
        raise ArrivalStateError("booking is not eligible for arrival")
    return _mark_scoped_customer_arrived(db, scoped, current_time, enforce_window=True, source=source)


def _mark_scoped_customer_arrived(
    db: Session,
    scoped: ScopedArrival,
    current_time: datetime,
    *,
    enforce_window: bool,
    source: str = "arrival_capability",
) -> ArrivalMutation:
    """Apply the shared transition after the caller has validated its scope."""
    changed = scoped.session.arrived_at is None
    deferred = False

    if changed:
        if enforce_window:
            win = compute_arrival_window_info(db, scoped, now=current_time)
            if not win["window_open"]:
                reason = win["window_reason"] or "outside_window"
                if reason == "too_early":
                    raise ArrivalWindowClosedError(
                        "Check-in window is not open yet for this appointment."
                    )
                raise ArrivalWindowClosedError(
                    "Check-in window has closed for this appointment."
                )

        scoped.session.arrived_at = current_time
        scoped.session.status = "arrived"
        scoped.session.last_activity_at = current_time

        from ..booking.appointment_workflow_service import resolve_case_on_arrival

        resolve_case_on_arrival(
            db,
            tenant_id=scoped.booking.tenant_id,
            booking_id=scoped.booking.id,
            now=current_time,
            reason="client_arrived_sms" if source == "sms" else "client_arrived_web",
            arrival_session_id=scoped.session.id,
        )

        if (
            scoped.session.concierge_enabled
            and scoped.session.acknowledged_at is None
            and scoped.session.provider_manual_reply_at is None
            and scoped.session.deferred_ai_reply_due_at is None
        ):
            ai_delay = random.randint(
                DEFERRED_AI_REPLY_MIN_SECONDS, DEFERRED_AI_REPLY_MAX_SECONDS
            )
            scoped.session.deferred_ai_reply_due_at = current_time + timedelta(
                seconds=ai_delay
            )

        in_room = find_in_room_arrival_session(
            db,
            tenant_id=scoped.booking.tenant_id,
            provider_id=scoped.booking.provider_id,
            exclude_session_id=scoped.session.id,
            now=current_time,
        )
        if in_room is not None:
            _in_room_sess, _in_room_booking, room_end = in_room
            deferred = True
            scoped.session.deferred_loud_alert_at = room_end
            if not scoped.session.concierge_enabled:
                wait_delay = random.randint(
                    DEFERRED_WAIT_MSG_MIN_SECONDS, DEFERRED_WAIT_MSG_MAX_SECONDS
                )
                scoped.session.deferred_wait_msg_due_at = current_time + timedelta(
                    seconds=wait_delay
                )
            else:
                scoped.session.deferred_wait_msg_due_at = None
            scoped.session.next_alert_at = None
        else:
            scoped.session.last_alert_at = current_time
            scoped.session.next_alert_at = current_time + timedelta(
                seconds=ARRIVAL_ALERT_INTERVAL_SECONDS
            )
            scoped.session.alert_count = int(scoped.session.alert_count or 0) + 1

        db.add(
            SmsConversationEvent(
                conversation_id=scoped.conversation.id,
                type="customer_arrived",
                meta={
                    "arrival_session_id": scoped.session.id,
                    "booking_id": scoped.booking.id,
                    "source": source,
                    "deferred": deferred,
                },
            )
        )
        db.flush()
        logger.info("customer_arrival_recorded deferred=%s", deferred)

        if deferred:
            arrival_event_broker.publish_tenant_event(
                scoped.booking.tenant_id,
                "customer_arrival_deferred",
                {
                    "arrival_session_id": scoped.session.id,
                    "booking_id": scoped.booking.id,
                    "arrived_at": scoped.session.arrived_at.isoformat(),
                    "deferred_until": scoped.session.deferred_loud_alert_at.isoformat()
                    if scoped.session.deferred_loud_alert_at
                    else None,
                    "behavior": "burst",
                    "burstCount": 1,
                    "title": "Next Guest Arrived (In-Room Active)",
                    "bodyLines": [
                        "Loud alarm deferred until your current appointment finishes."
                    ],
                },
            )
        else:
            arrival_event_broker.publish_tenant_event(
                scoped.booking.tenant_id,
                "arrival_activated",
                {
                    "arrival_session_id": scoped.session.id,
                    "booking_id": scoped.booking.id,
                    "arrived_at": scoped.session.arrived_at.isoformat(),
                },
            )

        arrival_event_broker.publish_session_event(
            scoped.session.id,
            "arrival_checked_in",
            {
                "state": "arrived",
                "arrived_at": scoped.session.arrived_at.isoformat(),
                "deferred": deferred,
            },
        )
    else:
        deferred = scoped.session.deferred_loud_alert_at is not None

    return ArrivalMutation(scoped=scoped, changed=changed, deferred=deferred)


def acknowledge_arrival(
    db: Session,
    *,
    tenant_id: int,
    arrival_id: int,
    actor_user_id: int,
    now: Optional[datetime] = None,
) -> ArrivalMutation:
    """Idempotently acknowledge an arrived tenant-scoped session and schedule 2m follow-up."""

    row = (
        _scoped_query(db)
        .filter(
            SmsArrivalSession.id == arrival_id,
            Booking.tenant_id == tenant_id,
            SmsConversation.tenant_id == tenant_id,
            SmsAccount.tenant_id == tenant_id,
        )
        .first()
    )
    if row is None:
        raise ArrivalNotFoundError("arrival session is unavailable")
    scoped = _to_scoped(row)
    if scoped.session.arrived_at is None:
        raise ArrivalStateError("arrival must be recorded before acknowledgement")
    changed = scoped.session.acknowledged_at is None
    if changed:
        current_time = _as_utc(now or datetime.now(timezone.utc))
        scoped.session.acknowledged_at = current_time
        scoped.session.status = "acknowledged"
        scoped.session.next_alert_at = None
        scoped.session.deferred_loud_alert_at = None
        scoped.session.deferred_wait_msg_due_at = None
        scoped.session.last_activity_at = current_time
        if scoped.session.room_details_sent_at is None:
            scoped.session.followup_alert_at = current_time + timedelta(
                minutes=ACK_FOLLOWUP_MINUTES
            )
            scoped.session.followup_reason = "no_reply_after_ack"
            scoped.session.followup_alert_active = False

        db.add(
            SmsConversationEvent(
                conversation_id=scoped.conversation.id,
                type="arrival_acknowledged",
                meta={
                    "arrival_session_id": scoped.session.id,
                    "booking_id": scoped.booking.id,
                    "actor_user_id": actor_user_id,
                    "closure": False,
                },
            )
        )
        db.flush()
        logger.info("arrival_acknowledged")
        arrival_event_broker.publish_tenant_event(
            scoped.booking.tenant_id,
            "arrival_acknowledged",
            {
                "arrival_session_id": scoped.session.id,
                "booking_id": scoped.booking.id,
                "acknowledged_at": scoped.session.acknowledged_at.isoformat(),
                "targetAlertId": f"arrival:{scoped.session.id}",
            },
        )
        arrival_event_broker.publish_session_event(
            scoped.session.id,
            "arrival_acknowledged",
            {
                "state": "acknowledged",
                "acknowledged_at": scoped.session.acknowledged_at.isoformat(),
            },
        )
    return ArrivalMutation(scoped=scoped, changed=changed)


def acknowledge_booking_end_warning(
    db: Session,
    *,
    tenant_id: int,
    arrival_id: int,
    actor_user_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> ArrivalMutation:
    """Acknowledge a booking-end warning alarm and broadcast silence to all connected clients."""

    scoped = get_tenant_arrival_detail(db, tenant_id=tenant_id, arrival_id=arrival_id)
    current_time = _as_utc(now or datetime.now(timezone.utc))
    changed = scoped.session.booking_end_alarm_acked_at is None or bool(
        scoped.session.booking_end_alarm_active
    )
    scoped.session.booking_end_alarm_active = False
    scoped.session.booking_end_alarm_at = None
    if scoped.session.booking_end_alarm_acked_at is None:
        scoped.session.booking_end_alarm_acked_at = current_time
    scoped.session.last_activity_at = current_time
    db.flush()

    arrival_event_broker.publish_tenant_event(
        tenant_id,
        "booking_end_warning_acked",
        {
            "arrival_session_id": scoped.session.id,
            "booking_id": scoped.booking.id,
            "targetAlertId": f"end_warning:{scoped.session.id}",
            "acknowledged_at": scoped.session.booking_end_alarm_acked_at.isoformat(),
        },
    )
    return ArrivalMutation(scoped=scoped, changed=changed)


def close_arrival_session(
    db: Session,
    *,
    tenant_id: int,
    arrival_id: int,
    actor_user_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> ArrivalMutation:
    """Close an arrival session, revoke its ShortLinks, clear alarms, and promote deferred guests."""

    scoped = get_tenant_arrival_detail(db, tenant_id=tenant_id, arrival_id=arrival_id)
    current_time = _as_utc(now or datetime.now(timezone.utc))
    changed = scoped.session.status != "closed" and scoped.session.closed_at is None
    had_voice_guard = (
        scoped.session.voice_guard_until is not None
        and _as_utc(scoped.session.voice_guard_until) > current_time
    )
    was_in_room = scoped.session.room_details_sent_at is not None

    if changed:
        scoped.session.status = "closed"
        scoped.session.closed_at = current_time
        scoped.session.last_activity_at = current_time
        _clear_session_timers(scoped.session)
        _revoke_session_short_links(
            db,
            tenant_id=tenant_id,
            arrival_session_id=scoped.session.id,
            now=current_time,
        )
        db.add(
            SmsConversationEvent(
                conversation_id=scoped.conversation.id,
                type="arrival_closed",
                meta={
                    "arrival_session_id": scoped.session.id,
                    "booking_id": scoped.booking.id,
                    "actor_user_id": actor_user_id,
                },
            )
        )
        db.flush()

        arrival_event_broker.publish_tenant_event(
            tenant_id,
            "arrival_closed",
            {
                "arrival_session_id": scoped.session.id,
                "booking_id": scoped.booking.id,
                "closed_at": current_time.isoformat(),
                "targetAlertId": f"arrival:{scoped.session.id}",
            },
        )
        arrival_event_broker.publish_session_event(
            scoped.session.id,
            "arrival_closed",
            {
                "state": "closed",
                "closed_at": current_time.isoformat(),
            },
        )
        if had_voice_guard:
            cfg = get_or_create_operational_settings(db, tenant_id)
            next_guard = get_active_voice_guard(db, tenant_id, now=current_time)
            arrival_event_broker.publish_tenant_event(
                tenant_id,
                "config_updated",
                {
                    "configVersion": int(cfg.config_version),
                    "voiceGuardActive": next_guard is not None,
                    "voiceGuardUntil": next_guard.isoformat() if next_guard else None,
                },
            )
        if was_in_room:
            _promote_deferred_arrivals_for_provider(
                db,
                tenant_id=tenant_id,
                provider_id=scoped.booking.provider_id,
                now=current_time,
            )

    return ArrivalMutation(scoped=scoped, changed=changed)


def get_active_voice_guard(
    db: Session,
    tenant_id: int,
    *,
    now: Optional[datetime] = None,
) -> Optional[datetime]:
    """Return the latest active ``voice_guard_until`` timestamp for a tenant, or None."""

    current_time = _as_utc(now or datetime.now(timezone.utc))
    rows = (
        db.query(SmsArrivalSession.voice_guard_until)
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .filter(
            Booking.tenant_id == tenant_id,
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
            SmsArrivalSession.voice_guard_until.isnot(None),
        )
        .all()
    )
    active_until: Optional[datetime] = None
    for (until_dt,) in rows:
        if until_dt is None:
            continue
        utc_dt = _as_utc(until_dt)
        if utc_dt > current_time and (active_until is None or utc_dt > active_until):
            active_until = utc_dt
    return active_until


def list_tenant_arrivals(
    db: Session,
    *,
    tenant_id: int,
    limit: int = 50,
) -> list[ScopedArrival]:
    """Return structurally scoped arrival records without capability or PII."""

    rows = (
        _scoped_query(db)
        .filter(
            Booking.tenant_id == tenant_id,
            SmsConversation.tenant_id == tenant_id,
            SmsAccount.tenant_id == tenant_id,
        )
        .order_by(
            SmsArrivalSession.arrived_at.desc().nullslast(),
            SmsArrivalSession.created_at.desc(),
        )
        .limit(max(1, min(limit, 100)))
        .all()
    )
    scoped_rows: list[ScopedArrival] = []
    for row in rows:
        try:
            scoped_rows.append(_to_scoped(row))
        except ArrivalNotFoundError:
            logger.warning("arrival_scope_mismatch_skipped")
    return scoped_rows


def get_active_arrival_sessions(db: Session, tenant_id: int) -> list[SmsArrivalSession]:
    """Return arrived, unacknowledged, non-closed, and unexpired sessions for one tenant."""

    now = datetime.now(timezone.utc)
    return [
        item.session
        for item in list_tenant_arrivals(db, tenant_id=tenant_id, limit=100)
        if item.session.arrived_at is not None
        and item.session.acknowledged_at is None
        and item.session.status != "closed"
        and item.session.closed_at is None
        and arrival_expires_at(item.session, item.booking) > now
    ]


def _alert_sequence(arrived_at: datetime, now: datetime) -> int:
    elapsed = int((_as_utc(now) - _as_utc(arrived_at)).total_seconds())
    return elapsed // ARRIVAL_ALERT_INTERVAL_SECONDS


def process_repeated_arrival_alerts(
    db: Session,
    *,
    now: Optional[datetime] = None,
    tenant_id: Optional[int] = None,
    exclude_sandbox: bool = False,
) -> int:
    """Enqueue one durable structural alert per elapsed interval for non-deferred arrivals.

    The outbox unique idempotency key is the concurrency backstop. No bearer
    token, customer identity, phone number or message content enters the event.
    """
    from ...core.clock import tenant_now

    current_time = _as_utc(now or tenant_now(tenant_id, db))
    query = _scoped_query(db).filter(
        SmsArrivalSession.arrived_at.isnot(None),
        SmsArrivalSession.acknowledged_at.is_(None),
        SmsArrivalSession.status.notin_(["closed", "expired"]),
        SmsArrivalSession.closed_at.is_(None),
        SmsArrivalSession.deferred_loud_alert_at.is_(None),
    )
    if tenant_id is not None:
        query = query.filter(Booking.tenant_id == tenant_id)
    elif exclude_sandbox:
        query = query.join(Tenant, Tenant.id == Booking.tenant_id).filter(
            Tenant.is_sandbox.is_(False)
        )
    rows = query.all()
    created = 0
    for row in rows:
        try:
            scoped = _to_scoped(row)
        except ArrivalNotFoundError:
            logger.warning("arrival_scope_mismatch_skipped")
            continue
        if _booking_status(scoped.booking) != "confirmed":
            continue
        if (
            scoped.booking.actual_start_time is not None
            or scoped.booking.actual_end_time is not None
        ):
            continue
        if arrival_expires_at(scoped.session, scoped.booking) <= current_time:
            continue
        if int(scoped.session.alert_count or 0) >= MAX_ARRIVAL_REPEAT_ALERTS:
            if scoped.session.next_alert_at is not None:
                scoped.session.next_alert_at = None
                db.commit()
            continue
        sequence = _alert_sequence(scoped.session.arrived_at, current_time)
        if sequence < 1:
            continue
        idempotency_key = f"arrival-alert:{scoped.session.id}:{sequence}"
        if (
            db.query(OutboxEvent.id)
            .filter(OutboxEvent.idempotency_key == idempotency_key)
            .first()
            is not None
        ):
            continue
        payload = {
            "arrival_session_id": scoped.session.id,
            "booking_id": scoped.booking.id,
            "conversation_id": scoped.conversation.id,
            "provider_id": scoped.booking.provider_id,
            "sms_account_id": scoped.account.id,
            "alert_sequence": sequence,
        }
        try:
            with db.begin_nested():
                outbox = OutboxEvent(
                    tenant_id=scoped.booking.tenant_id,
                    type="arrival.alert",
                    payload=json.dumps(payload, sort_keys=True),
                    status="PENDING",
                    processed=False,
                    idempotency_key=idempotency_key,
                    created_at=current_time,
                    next_attempt_at=current_time,
                )
                db.add(outbox)
                db.flush()
                db.add(
                    SmsConversationEvent(
                        conversation_id=scoped.conversation.id,
                        type="arrival_alert_triggered",
                        meta={
                            "arrival_session_id": scoped.session.id,
                            "booking_id": scoped.booking.id,
                            "alert_sequence": sequence,
                            "outbox_event_id": outbox.id,
                        },
                    )
                )
                scoped.session.last_alert_at = current_time
                scoped.session.next_alert_at = current_time + timedelta(
                    seconds=ARRIVAL_ALERT_INTERVAL_SECONDS
                )
                scoped.session.alert_count = int(scoped.session.alert_count or 0) + 1
                db.flush()
            arrival_event_broker.publish_tenant_event(
                scoped.booking.tenant_id,
                "arrival_repeat",
                {
                    "arrival_session_id": scoped.session.id,
                    "booking_id": scoped.booking.id,
                    "alert_sequence": sequence,
                    "title": "Customer Still Waiting",
                    "bodyLines": ["Guest has checked in and is waiting for a reply."],
                },
            )
            created += 1
        except IntegrityError:
            # Another worker won the same unique outbox key.
            continue
    if created:
        db.commit()
        logger.info("arrival_alerts_enqueued count=%s", created)
    return created


async def process_arrival_lifecycle_tick(
    db: Session,
    *,
    now: Optional[datetime] = None,
    tenant_id: Optional[int] = None,
    exclude_sandbox: bool = False,
) -> dict[str, int]:
    """Run one complete Arrivals v2 lifecycle tick (designed for exclusive execution in sms-worker).

    Covers:
    1. Promote due deferred loud alarms (in-room collision finished).
    2. Send 60-90s delayed busy-wait SMS.
    3. Run 30-45s debounced first-person waiting concierge (fail-closed, zero fallback prose).
    4. Fire 60s repeated arrival alerts (Outbox + SSE).
    5. Fire 2m/6m follow-up alarms (require_message mode).
    6. Fire 90s booking-end warning repeats.
    7. Expire stale ringing WebRTC calls (60s -> missed + silence SSE).
    8. Clear expired voice_guard_until windows (config_updated SSE).
    """
    from ...core.clock import tenant_now

    effective_exclude_sandbox = exclude_sandbox if tenant_id is None else False
    current_time = _as_utc(now or tenant_now(tenant_id, db))
    stats = {
        "deferred_promoted": 0,
        "busy_wait_sent": 0,
        "concierge_replied": 0,
        "concierge_failed": 0,
        "repeat_alerts": 0,
        "followup_alerts": 0,
        "end_warnings": 0,
        "calls_missed": 0,
        "voice_guards_cleared": 0,
    }

    open_query = _scoped_query(db).filter(
        SmsArrivalSession.status.notin_(["closed", "expired"]),
        SmsArrivalSession.closed_at.is_(None),
    )
    if tenant_id is not None:
        open_query = open_query.filter(Booking.tenant_id == tenant_id)
    elif effective_exclude_sandbox:
        open_query = open_query.join(Tenant, Tenant.id == Booking.tenant_id).filter(
            Tenant.is_sandbox.is_(False)
        )
    open_rows = open_query.all()

    for row in open_rows:
        try:
            scoped = _to_scoped(row)
        except ArrivalNotFoundError:
            continue
        sess = scoped.session
        booking = scoped.booking

        # 1. Promote due deferred loud alarms
        if (
            sess.arrived_at is not None
            and sess.acknowledged_at is None
            and sess.deferred_loud_alert_at is not None
            and _as_utc(sess.deferred_loud_alert_at) <= current_time
        ):
            sess.deferred_loud_alert_at = None
            sess.last_alert_at = current_time
            sess.next_alert_at = current_time + timedelta(
                seconds=ARRIVAL_ALERT_INTERVAL_SECONDS
            )
            sess.alert_count = int(sess.alert_count or 0) + 1
            db.commit()
            arrival_event_broker.publish_tenant_event(
                booking.tenant_id,
                "arrival_activated",
                {
                    "arrival_session_id": sess.id,
                    "booking_id": booking.id,
                    "arrived_at": sess.arrived_at.isoformat(),
                    "promoted_from_deferred": True,
                    "title": "Waiting Customer Ready",
                    "bodyLines": [
                        "Previous appointment time ended — waiting guest needs room details."
                    ],
                },
            )
            stats["deferred_promoted"] += 1

        # 2. Send 60-90s delayed busy-wait SMS
        if (
            sess.deferred_wait_msg_due_at is not None
            and _as_utc(sess.deferred_wait_msg_due_at) <= current_time
        ):
            # Claim atomically to prevent double-send
            sess.deferred_wait_msg_due_at = None
            if (
                sess.provider_manual_reply_at is None
                and sess.acknowledged_at is None
                and sess.room_details_sent_at is None
                and booking.actual_start_time is None
                and booking.actual_end_time is None
            ):
                try:
                    if not scoped.account.is_enabled:
                        raise ArrivalDeliveryError("SMS account disabled")
                    enqueue_outbound_message_transactional(
                        db=db,
                        account=scoped.account,
                        conversation=scoped.conversation,
                        body=BUSY_WAIT_SMS_TEXT,
                        author_type="system",
                        status="queued",
                        client_request_id=f"arrival-busy-wait:{sess.id}",
                        ai_metadata={
                            "arrival_session_id": sess.id,
                            "type": "arrival_busy_wait",
                        },
                    )
                    msg = SmsArrivalMessage(
                        arrival_session_id=sess.id,
                        tenant_id=booking.tenant_id,
                        sender_type="system",
                        sender_user_id=None,
                        body=BUSY_WAIT_SMS_TEXT,
                        created_at=current_time,
                    )
                    db.add(msg)
                    db.commit()
                    arrival_event_broker.publish_session_event(
                        sess.id,
                        "arrival_message",
                        {
                            "id": msg.id,
                            "sender_type": msg.sender_type,
                            "body": msg.body,
                            "created_at": msg.created_at.isoformat(),
                            "concierge_enabled": bool(sess.concierge_enabled),
                        },
                    )
                    stats["busy_wait_sent"] += 1
                except Exception as exc:
                    db.rollback()
                    logger.error(
                        "arrival_busy_wait_sms_failed arrival_session_id=%s error=%s",
                        sess.id,
                        type(exc).__name__,
                    )
            else:
                db.commit()

        # 3. Run 30-45s debounced waiting concierge (fail-closed, zero fallback prose)
        if (
            sess.deferred_ai_reply_due_at is not None
            and _as_utc(sess.deferred_ai_reply_due_at) <= current_time
        ):
            sess.deferred_ai_reply_due_at = None
            db.commit()
            if (
                sess.concierge_enabled
                and sess.provider_manual_reply_at is None
                and sess.acknowledged_at is None
                and sess.closed_at is None
            ):
                last_cust_msg = (
                    db.query(SmsArrivalMessage)
                    .filter(
                        SmsArrivalMessage.arrival_session_id == sess.id,
                        SmsArrivalMessage.tenant_id == booking.tenant_id,
                        SmsArrivalMessage.sender_type == "customer",
                    )
                    .order_by(SmsArrivalMessage.id.desc())
                    .first()
                )
                from .arrival_concierge_service import (
                    ConciergeUnavailableError,
                    generate_concierge_reply,
                )

                try:
                    reply_text, ai_meta = await generate_concierge_reply(
                        db,
                        scoped=scoped,
                        customer_message=last_cust_msg.body if last_cust_msg is not None else None,
                        now=current_time,
                        context_hint="arrival_checkin" if last_cust_msg is None else "arrival_chat",
                    )
                    create_concierge_arrival_message(
                        db,
                        scoped=scoped,
                        body=reply_text,
                        ai_metadata=ai_meta,
                        now=current_time,
                    )
                    db.commit()
                    stats["concierge_replied"] += 1
                except ConciergeUnavailableError:
                    logger.warning(
                        "arrival_debounced_concierge_unavailable arrival_session_id=%s",
                        sess.id,
                    )
                    stats["concierge_failed"] += 1
                except Exception as exc:
                    db.rollback()
                    logger.error(
                        "arrival_debounced_concierge_error arrival_session_id=%s error=%s",
                        sess.id,
                        type(exc).__name__,
                    )
                    stats["concierge_failed"] += 1

        # 5. Fire 2m/6m follow-up alarms (require_message mode) + discreet 2m post-ack client follow-up
        if (
            sess.followup_alert_at is not None
            and _as_utc(sess.followup_alert_at) <= current_time
            and (booking.actual_end_time is not None or booking.actual_start_time is not None)
        ):
            sess.followup_alert_at = None
            sess.followup_alert_active = False
            db.commit()
        elif (
            sess.followup_alert_at is not None
            and _as_utc(sess.followup_alert_at) <= current_time
            and sess.room_details_sent_at is None
        ):
            reason = sess.followup_reason or "followup"
            was_followup_active = bool(sess.followup_alert_active)
            already_capped = int(sess.alert_count or 0) >= MAX_ARRIVAL_REPEAT_ALERTS

            # Advance & commit state BEFORE any OpenAI HTTP call so zero DB locks are held
            # across HTTP and ConciergeUnavailableError fails closed once without retrying every 60s.
            sess.followup_alert_active = True
            if already_capped:
                sess.followup_alert_at = None
                db.commit()
            else:
                sess.followup_alert_at = current_time + timedelta(
                    seconds=ARRIVAL_ALERT_INTERVAL_SECONDS
                )
                sess.alert_count = int(sess.alert_count or 0) + 1
                db.commit()
                reason_msg = (
                    "5-minute wait elapsed — please send room details or an update."
                    if reason == "five_min_followup"
                    else "No reply sent after acknowledgement — please message the waiting guest."
                )
                arrival_event_broker.publish_tenant_event(
                    booking.tenant_id,
                    "arrival_repeat",
                    {
                        "arrival_session_id": sess.id,
                        "booking_id": booking.id,
                        "alertMode": "require_message",
                        "allowAck": False,
                        "followupReason": reason,
                        "title": "Follow-Up Required",
                        "bodyLines": [reason_msg],
                    },
                )
                stats["followup_alerts"] += 1

            if (
                reason == "no_reply_after_ack"
                and not was_followup_active
                and sess.concierge_enabled
                and sess.provider_manual_reply_at is None
            ):
                existing_concierge_metas = (
                    db.query(SmsArrivalMessage.ai_metadata)
                    .filter(
                        SmsArrivalMessage.arrival_session_id == sess.id,
                        SmsArrivalMessage.tenant_id == booking.tenant_id,
                        SmsArrivalMessage.sender_type == "concierge",
                    )
                    .all()
                )
                has_post_ack_followup = any(
                    isinstance(meta, dict) and meta.get("type") == "post_ack_followup"
                    for (meta,) in existing_concierge_metas
                )
                if not has_post_ack_followup:
                    from .arrival_concierge_service import (
                        ConciergeUnavailableError,
                        generate_concierge_reply,
                    )

                    try:
                        reply_text, ai_meta = await generate_concierge_reply(
                            db,
                            scoped=scoped,
                            customer_message=None,
                            now=current_time,
                            context_hint="post_ack_followup",
                        )
                        create_concierge_arrival_message(
                            db,
                            scoped=scoped,
                            body=reply_text,
                            ai_metadata={**(ai_meta or {}), "type": "post_ack_followup"},
                            client_request_id=f"arrival-post-ack-followup:{sess.id}",
                            now=current_time,
                        )
                        db.commit()
                        stats["concierge_replied"] += 1
                    except ConciergeUnavailableError:
                        logger.warning(
                            "arrival_post_ack_concierge_unavailable arrival_session_id=%s",
                            sess.id,
                        )
                        stats["concierge_failed"] += 1
                    except Exception as exc:
                        db.rollback()
                        logger.error(
                            "arrival_post_ack_concierge_error arrival_session_id=%s error=%s",
                            sess.id,
                            type(exc).__name__,
                        )
                        stats["concierge_failed"] += 1

        # 6. Fire 90s booking-end warning repeats (bounded)
        if (
            sess.booking_end_alarm_at is not None
            and sess.booking_end_alarm_acked_at is None
            and _as_utc(sess.booking_end_alarm_at) <= current_time
        ):
            room_end = _effective_room_end(db, sess, booking)
            if (
                (
                    booking.actual_end_time is not None
                    and _as_utc(booking.actual_end_time) <= current_time
                )
                or int(sess.booking_end_alarm_count or 0) >= MAX_BOOKING_END_ALARMS
                or current_time >= room_end + timedelta(minutes=15)
            ):
                sess.booking_end_alarm_at = None
                sess.booking_end_alarm_active = False
                db.commit()
            else:
                sess.booking_end_alarm_active = True
                sess.booking_end_alarm_count = int(sess.booking_end_alarm_count or 0) + 1
                sess.booking_end_alarm_at = current_time + timedelta(
                    seconds=BOOKING_END_ALARM_REPEAT_SECONDS
                )
                db.commit()
                arrival_event_broker.publish_tenant_event(
                    booking.tenant_id,
                    "booking_end_warning",
                    {
                        "arrival_session_id": sess.id,
                        "booking_id": booking.id,
                        "category": "booking_end_warning",
                        "behavior": "continuous_until_ack",
                        "targetAlertId": f"end_warning:{sess.id}",
                        "ackEndpoint": f"/api/mobile/arrivals/{sess.id}/ack-end-warning",
                        "maxDurationMs": 30_000,
                        "title": "Appointment Ending Soon",
                        "bodyLines": [
                            f"Appointment ends in ~{BOOKING_END_WARNING_MINUTES} minutes."
                        ],
                    },
                )
                stats["end_warnings"] += 1

        # 8. Clear expired voice_guard_until windows
        if (
            sess.voice_guard_until is not None
            and _as_utc(sess.voice_guard_until) <= current_time
        ):
            sess.voice_guard_until = None
            db.commit()
            cfg = get_or_create_operational_settings(db, booking.tenant_id)
            next_guard = get_active_voice_guard(db, booking.tenant_id, now=current_time)
            arrival_event_broker.publish_tenant_event(
                booking.tenant_id,
                "config_updated",
                {
                    "configVersion": int(cfg.config_version),
                    "voiceGuardActive": next_guard is not None,
                    "voiceGuardUntil": next_guard.isoformat() if next_guard else None,
                },
            )
            stats["voice_guards_cleared"] += 1

    # 4. Run 60s repeated arrival alerts (Outbox + SSE)
    stats["repeat_alerts"] = process_repeated_arrival_alerts(
        db,
        now=current_time,
        tenant_id=tenant_id,
        exclude_sandbox=effective_exclude_sandbox,
    )

    # 7. Expire stale ringing WebRTC call sessions (60s -> missed + silence SSE)
    cutoff = current_time - timedelta(seconds=CALL_RINGING_TIMEOUT_SECONDS)
    ringing_query = db.query(SmsArrivalCallSession).filter(
        SmsArrivalCallSession.status == "ringing"
    )
    if tenant_id is not None:
        ringing_query = ringing_query.filter(SmsArrivalCallSession.tenant_id == tenant_id)
    elif effective_exclude_sandbox:
        ringing_query = ringing_query.join(
            Tenant, Tenant.id == SmsArrivalCallSession.tenant_id
        ).filter(Tenant.is_sandbox.is_(False))
    ringing_calls = ringing_query.all()
    for call in ringing_calls:
        if _as_utc(call.created_at) <= cutoff:
            call.status = "missed"
            call.ended_at = current_time
            call.updated_at = current_time
            db.commit()
            payload = {
                "callId": str(call.id),
                "arrival_session_id": call.arrival_session_id,
                "status": "missed",
                "targetAlertId": f"call:{call.id}",
            }
            arrival_event_broker.publish_tenant_event(
                call.tenant_id, "call_updated", payload
            )
            arrival_event_broker.publish_session_event(
                call.arrival_session_id, "call_updated", payload
            )
            stats["calls_missed"] += 1

    return stats


async def start_arrival_alert_worker_loop(
    interval_seconds: float = 60.0,
    stop_event: Optional[asyncio.Event] = None,
) -> None:
    """Continuous async runner for arrival alert repeated chime worker with graceful shutdown."""
    if stop_event is None:
        stop_event = asyncio.Event()

    logger.info("Arrival alert chime worker started (interval=%.1fs)", interval_seconds)

    while not stop_event.is_set():
        try:
            from ...db.database import SessionLocal

            def _run_once() -> int:
                db = SessionLocal()
                try:
                    return process_repeated_arrival_alerts(db, exclude_sandbox=True)
                finally:
                    db.close()

            count = await asyncio.to_thread(_run_once)
            if count > 0:
                logger.info("Processed %d repeated arrival alerts", count)
        except Exception as exc:
            logger.error(
                "Error during arrival alert worker execution: %s", exc, exc_info=True
            )

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            pass

    logger.info("Arrival alert chime worker stopped gracefully")


def create_arrival_session_for_booking(
    db: Session,
    *,
    tenant_id: int,
    booking_id: int,
    conversation_id: Optional[int] = None,
    now: Optional[datetime] = None,
) -> ArrivalInvitation:
    """Create a digest-backed arrival capability for a booking.

    When ``conversation_id`` is omitted, resolves the latest tenant-scoped
    conversation matching the booking's provider and client.
    """

    resolved_conversation_id = conversation_id
    if resolved_conversation_id is None:
        booking = (
            db.query(Booking)
            .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .first()
        )
        if booking is None:
            raise ArrivalNotFoundError("arrival session is unavailable")
        conversation = (
            db.query(SmsConversation)
            .join(SmsAccount, SmsAccount.id == SmsConversation.sms_account_id)
            .filter(
                SmsConversation.tenant_id == tenant_id,
                SmsAccount.tenant_id == tenant_id,
                SmsConversation.client_id == booking.client_id,
                or_(
                    and_(
                        SmsAccount.provider_id == booking.provider_id,
                        SmsConversation.provider_id == booking.provider_id,
                    ),
                    and_(
                        SmsAccount.provider_id.is_(None),
                        or_(
                            SmsConversation.provider_id.is_(None),
                            SmsConversation.provider_id == booking.provider_id,
                        ),
                    ),
                ),
            )
            .order_by(SmsConversation.id.desc())
            .first()
        )
        if conversation is None:
            raise ArrivalNotFoundError("arrival session is unavailable")
        resolved_conversation_id = conversation.id

    return create_arrival_session(
        db,
        tenant_id=tenant_id,
        conversation_id=resolved_conversation_id,
        booking_id=booking_id,
        now=now,
    )


def get_tenant_arrival_detail(
    db: Session,
    *,
    tenant_id: int,
    arrival_id: int,
) -> ScopedArrival:
    """Fetch a single arrival session strictly within tenant scope."""

    row = (
        _scoped_query(db)
        .filter(
            SmsArrivalSession.id == arrival_id,
            Booking.tenant_id == tenant_id,
            SmsConversation.tenant_id == tenant_id,
            SmsAccount.tenant_id == tenant_id,
        )
        .first()
    )
    if row is None:
        raise ArrivalNotFoundError("arrival session is unavailable")
    return _to_scoped(row)


def serialize_arrival_message(msg: SmsArrivalMessage) -> dict[str, Any]:
    media_rel = (msg.media_rel_path or "").strip() or None
    media_url = f"/api/public/arrival/media/{media_rel}" if media_rel else None
    return {
        "id": msg.id,
        "sender_type": msg.sender_type,
        "body": msg.body,
        "media_rel_path": media_rel,
        "media_url": media_url,
        "created_at": msg.created_at,
    }


def list_arrival_messages(
    db: Session,
    *,
    tenant_id: int,
    arrival_session_id: int,
    after_id: Optional[int] = None,
    limit: int = 100,
) -> list[SmsArrivalMessage]:
    """Return ordered arrival chat messages scoped by tenant and session."""

    query = db.query(SmsArrivalMessage).filter(
        SmsArrivalMessage.arrival_session_id == arrival_session_id,
        SmsArrivalMessage.tenant_id == tenant_id,
    )
    if after_id is not None and after_id > 0:
        query = query.filter(SmsArrivalMessage.id > after_id)
    return (
        query.order_by(SmsArrivalMessage.id.asc())
        .limit(max(1, min(limit, 200)))
        .all()
    )


def _clean_message_body(body: str) -> str:
    cleaned = (body or "").strip()
    if not cleaned:
        raise ArrivalStateError("message body must not be empty")
    if len(cleaned) > ARRIVAL_MESSAGE_MAX_LENGTH:
        raise ArrivalStateError(
            f"message body exceeds maximum length of {ARRIVAL_MESSAGE_MAX_LENGTH} characters"
        )
    return cleaned


def create_customer_arrival_message(
    db: Session,
    *,
    scoped: ScopedArrival,
    body: str,
    now: Optional[datetime] = None,
    schedule_debounced_concierge: bool = True,
) -> SmsArrivalMessage:
    """Persist a customer message on a validated arrival session and schedule debounced concierge."""

    cleaned = _clean_message_body(body)
    current_time = _as_utc(now or datetime.now(timezone.utc))
    message = SmsArrivalMessage(
        arrival_session_id=scoped.session.id,
        tenant_id=scoped.booking.tenant_id,
        sender_type="customer",
        sender_user_id=None,
        body=cleaned,
        created_at=current_time,
    )
    scoped.session.last_customer_activity_at = current_time
    scoped.session.last_activity_at = current_time
    if (
        schedule_debounced_concierge
        and scoped.session.concierge_enabled
        and scoped.session.acknowledged_at is None
        and scoped.session.provider_manual_reply_at is None
    ):
        delay_sec = random.randint(
            DEFERRED_AI_REPLY_MIN_SECONDS, DEFERRED_AI_REPLY_MAX_SECONDS
        )
        scoped.session.deferred_ai_reply_due_at = current_time + timedelta(
            seconds=delay_sec
        )

    db.add(message)
    db.flush()
    arrival_event_broker.publish_tenant_event(
        scoped.booking.tenant_id,
        "arrival_message",
        {
            "arrival_session_id": scoped.session.id,
            "booking_id": scoped.booking.id,
            "message_id": message.id,
            "sender_type": message.sender_type,
            "created_at": message.created_at.isoformat(),
        },
    )
    arrival_event_broker.publish_session_event(
        scoped.session.id,
        "arrival_message",
        {
            "id": message.id,
            "sender_type": message.sender_type,
            "body": message.body,
            "media_url": None,
            "created_at": message.created_at.isoformat(),
            "concierge_enabled": bool(scoped.session.concierge_enabled),
        },
    )
    return message


def create_concierge_arrival_message(
    db: Session,
    *,
    scoped: ScopedArrival,
    body: str,
    ai_metadata: Optional[dict] = None,
    client_request_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> SmsArrivalMessage:
    """Persist a Waiting Concierge reply on a validated arrival session and mirror to outbound SMS."""

    cleaned = _clean_message_body(body)
    current_time = _as_utc(now or datetime.now(timezone.utc))
    message = SmsArrivalMessage(
        arrival_session_id=scoped.session.id,
        tenant_id=scoped.booking.tenant_id,
        sender_type="concierge",
        sender_user_id=None,
        body=cleaned,
        ai_metadata=ai_metadata,
        created_at=current_time,
    )
    scoped.session.last_activity_at = current_time
    db.add(message)
    db.flush()

    if scoped.account.is_enabled and not bool(getattr(scoped.conversation, "is_blocked", False)):
        outbound_meta = {
            **(ai_metadata or {}),
            "arrival_session_id": scoped.session.id,
            "arrival_message_id": message.id,
            "type": (ai_metadata or {}).get("type") or "arrival_concierge",
        }
        try:
            enqueue_outbound_message_transactional(
                db=db,
                account=scoped.account,
                conversation=scoped.conversation,
                body=cleaned,
                author_type="ai",
                status="queued",
                client_request_id=client_request_id
                or f"arrival-concierge:{scoped.session.id}:{message.id}",
                ai_metadata=outbound_meta,
            )
        except Exception as exc:
            raise ArrivalDeliveryError(
                f"Failed to enqueue arrival concierge SMS: {exc}"
            ) from exc
    arrival_event_broker.publish_tenant_event(
        scoped.booking.tenant_id,
        "arrival_message",
        {
            "arrival_session_id": scoped.session.id,
            "booking_id": scoped.booking.id,
            "message_id": message.id,
            "sender_type": message.sender_type,
            "created_at": message.created_at.isoformat(),
        },
    )
    arrival_event_broker.publish_session_event(
        scoped.session.id,
        "arrival_message",
        {
            "id": message.id,
            "sender_type": message.sender_type,
            "body": message.body,
            "media_url": None,
            "created_at": message.created_at.isoformat(),
            "concierge_enabled": bool(scoped.session.concierge_enabled),
        },
    )
    return message


def create_staff_arrival_message(
    db: Session,
    *,
    tenant_id: int,
    arrival_id: int,
    actor_user_id: int,
    body: Optional[str] = None,
    quick_reply_slot: Optional[int] = None,
    is_room_details: bool = False,
    media_rel_path: Optional[str] = None,
    media_content_type: Optional[str] = None,
    now: Optional[datetime] = None,
) -> tuple[ScopedArrival, SmsArrivalMessage, dict[str, Any]]:
    """Persist a staff reply, dispatch fail-closed outbound SMS/MMS, and handle quick-reply / room-details triggers."""

    scoped = get_tenant_arrival_detail(db, tenant_id=tenant_id, arrival_id=arrival_id)
    if scoped.session.status == "closed" or scoped.session.closed_at is not None:
        raise ArrivalStateError("Cannot reply to a closed arrival session.")

    current_time = _as_utc(now or datetime.now(timezone.utc))
    cfg = get_or_create_operational_settings(db, tenant_id)
    resolved_media_rel_path: Optional[str] = None
    attachments: list[dict[str, Any]] = []

    resolved_body = (body or "").strip()
    if media_rel_path is not None and media_rel_path.strip():
        rel = media_rel_path.strip()
        try:
            raw_img_bytes = load_mms_image_bytes(rel)
        except Exception as exc:
            raise ArrivalDeliveryError(
                f"MMS photo attachment could not be loaded: {exc}"
            ) from exc
        resolved_media_rel_path = rel
        detected = detect_mms_image_type(raw_img_bytes)
        att_content_type = media_content_type or (detected[0] if detected else None)
        att_entry: dict[str, Any] = {"media_rel_path": rel}
        if att_content_type:
            att_entry["content_type"] = att_content_type
        attachments.append(att_entry)

    if quick_reply_slot is not None:
        if quick_reply_slot < 0 or quick_reply_slot > 5:
            raise ArrivalStateError("quick_reply_slot must be between 0 and 5.")
        replies = normalize_quick_replies(cfg.arrival_quick_replies_json)
        slot_item = replies[quick_reply_slot]
        if not resolved_body:
            resolved_body = str(slot_item.get("message") or "").strip()
        if quick_reply_slot == 3:
            is_room_details = True
        raw_img = slot_item.get("image_rel_path")
        if resolved_media_rel_path is None and isinstance(raw_img, str) and raw_img.strip():
            rel = raw_img.strip()
            try:
                # Validate image is readable on disk (fail-closed)
                _ = load_mms_image_bytes(rel)
            except Exception as exc:
                raise ArrivalDeliveryError(
                    f"Quick reply photo attachment could not be loaded: {exc}"
                ) from exc
            resolved_media_rel_path = rel
            attachments.append({"media_rel_path": rel})

    if not resolved_body and resolved_media_rel_path:
        resolved_body = "[MMS Photo]"

    cleaned = _clean_message_body(resolved_body)

    # Fail-closed outbound SMS/MMS mirror to SmsConversation
    if not scoped.account.is_enabled:
        raise ArrivalDeliveryError(
            "SMS account is disabled; cannot dispatch arrival reply SMS."
        )
    try:
        enqueue_outbound_message_transactional(
            db=db,
            account=scoped.account,
            conversation=scoped.conversation,
            body=cleaned,
            author_type="staff",
            author_id=actor_user_id,
            status="queued",
            ai_metadata={
                "arrival_session_id": scoped.session.id,
                "quick_reply_slot": quick_reply_slot,
                "is_room_details": bool(is_room_details),
                "attachments": attachments,
            },
        )
    except Exception as exc:
        raise ArrivalDeliveryError(
            f"Failed to enqueue arrival reply SMS: {exc}"
        ) from exc

    message = SmsArrivalMessage(
        arrival_session_id=scoped.session.id,
        tenant_id=tenant_id,
        sender_type="staff",
        sender_user_id=actor_user_id,
        body=cleaned,
        media_rel_path=resolved_media_rel_path,
        created_at=current_time,
    )
    scoped.session.concierge_enabled = False
    scoped.session.provider_manual_reply_at = current_time
    scoped.session.deferred_ai_reply_due_at = None
    scoped.session.deferred_wait_msg_due_at = None
    scoped.session.deferred_loud_alert_at = None
    scoped.session.next_alert_at = None
    scoped.session.last_activity_at = current_time

    # Follow-up alarm rules
    if quick_reply_slot == 0:
        scoped.session.followup_alert_at = current_time + timedelta(
            minutes=FIVE_MIN_FOLLOWUP_MINUTES
        )
        scoped.session.followup_reason = "five_min_followup"
        scoped.session.followup_alert_active = False
    else:
        scoped.session.followup_alert_at = None
        scoped.session.followup_reason = None
        scoped.session.followup_alert_active = False

    # Room-Details trigger (slot 3 or explicit flag)
    room_details_triggered = False
    if is_room_details:
        room_details_triggered = True
        scoped.session.room_details_sent_at = current_time
        capped_expiry = current_time + timedelta(minutes=ROOM_DETAILS_EXPIRY_CAP_MINUTES)
        existing_expiry = arrival_expires_at(scoped.session, scoped.booking)
        scoped.session.expires_at = min(existing_expiry, capped_expiry)

        duration_min = _booking_duration_minutes(db, scoped.booking)
        guard_until = current_time + timedelta(minutes=duration_min)
        scoped.session.voice_guard_until = guard_until

        warning_delay = max(1, duration_min - BOOKING_END_WARNING_MINUTES)
        scoped.session.booking_end_alarm_at = current_time + timedelta(
            minutes=warning_delay
        )
        scoped.session.booking_end_alarm_active = False
        scoped.session.booking_end_alarm_acked_at = None

    db.add(message)
    db.flush()
    db.add(
        SmsConversationEvent(
            conversation_id=scoped.conversation.id,
            type="arrival_staff_replied",
            meta={
                "arrival_session_id": scoped.session.id,
                "booking_id": scoped.booking.id,
                "actor_user_id": actor_user_id,
                "message_id": message.id,
                "quick_reply_slot": quick_reply_slot,
                "room_details_triggered": room_details_triggered,
            },
        )
    )
    db.flush()
    logger.info("arrival_staff_replied room_details=%s", room_details_triggered)

    # Silence active arrival alarm for this session
    arrival_event_broker.publish_tenant_event(
        tenant_id,
        "silence",
        {
            "arrival_session_id": scoped.session.id,
            "booking_id": scoped.booking.id,
            "targetAlertId": f"arrival:{scoped.session.id}",
        },
    )
    arrival_event_broker.publish_tenant_event(
        tenant_id,
        "arrival_message",
        {
            "arrival_session_id": scoped.session.id,
            "booking_id": scoped.booking.id,
            "message_id": message.id,
            "sender_type": message.sender_type,
            "created_at": message.created_at.isoformat(),
        },
    )
    media_url = (
        f"/api/public/arrival/media/{resolved_media_rel_path}"
        if resolved_media_rel_path
        else None
    )
    arrival_event_broker.publish_session_event(
        scoped.session.id,
        "arrival_message",
        {
            "id": message.id,
            "sender_type": message.sender_type,
            "body": message.body,
            "media_rel_path": media_rel_path,
            "media_url": media_url,
            "created_at": message.created_at.isoformat(),
            "concierge_enabled": bool(scoped.session.concierge_enabled),
        },
    )
    if room_details_triggered:
        arrival_event_broker.publish_tenant_event(
            tenant_id,
            "config_updated",
            {
                "configVersion": int(cfg.config_version),
                "voiceGuardActive": True,
                "voiceGuardUntil": scoped.session.voice_guard_until.isoformat()
                if scoped.session.voice_guard_until
                else None,
            },
        )

    meta_out = {
        "sms_dispatched": True,
        "room_details_triggered": room_details_triggered,
        "voice_guard_until": scoped.session.voice_guard_until,
        "booking_end_alarm_at": scoped.session.booking_end_alarm_at,
    }
    return scoped, message, meta_out


_FUTURE_SIGNOFF_NON_ARRIVAL_RE = re.compile(
    r"(?:"
    r"\bi(?:'ll|\s+will)\s+be\s+there\b"
    r"|\bbe\s+there\s+as\s+soon\s+as\s+i\s+can\b"
    r"|\bi(?:'ll|\s+will)\s+(?:let\s+you\s+know|text\s+you|message\s+you|msg\s+you)\s+when\s+i(?:'m|\s+am|'ve|\s+have|\s+get|\s+arrive)\b"
    r"|\blet\s+you\s+know\s+when\s+i(?:'m|\s+am|'ve|\s+have|\s+get|\s+arrive)\b"
    r"|\btext\s+you\s+when\s+i(?:'m|\s+am|'ve|\s+have|\s+get|\s+arrive)\b"
    r"|\bwhen\s+i(?:'m|\s+am)\s+(?:outside|here|there|parked|in\s+(?:the\s+)?lobby|at\s+the\s+door)\b"
    r"|\bwhen\s+i(?:'ve\s+arrived|\s+have\s+arrived|\s+arrive)\b"
    r"|\bsee\s+you\s+(?:soon|then|shortly|later)\b"
    r")",
    re.IGNORECASE,
)


def is_future_signoff_non_arrival_phrase(body: Optional[str]) -> bool:
    """Return True when ``body`` is a future-tense or polite sign-off phrase, not present-tense arrival."""
    normalized = (body or "").strip().replace("\u2019", "'").replace("\u2018", "'")
    if not normalized:
        return False
    return bool(_FUTURE_SIGNOFF_NON_ARRIVAL_RE.search(normalized))


class SmsArrivalDecisionUnavailable(Exception):
    """Retry the whole decision in a fresh transaction, then review if busy."""


def handle_inbound_sms_arrival_tunnel(
    db: Session, *, conversation: SmsConversation, inbound_body: str,
    now: Optional[datetime] = None, inbound_message_id: Optional[int] = None,
) -> Optional[dict[str, Any]]:
    """Select a single nearby booking under a per-client transaction guard.

    The inbound receipt must already be committed. No model or transport calls
    may run before the caller commits or rolls back this short transaction.
    """
    from .arrival_decision import classify_arrival_phrase, select_guarded_sms_arrival
    from .transactional_stream import transactional_stream_events
    from .outbound_service import enqueue_outbound_message_transactional
    from ..booking.appointment_workflow_service import _post_assistant_message

    when = _as_utc(now or datetime.now(timezone.utc))
    preliminary = get_or_create_operational_settings(db, conversation.tenant_id)
    keywords = preliminary.arrival_trigger_sms_keywords_json
    if keywords is None:
        keywords = DEFAULT_ARRIVAL_SMS_KEYWORDS
    if is_future_signoff_non_arrival_phrase(inbound_body):
        phrase_kind = 'none'
    else:
        phrase_kind = classify_arrival_phrase(inbound_body, keywords)
    if phrase_kind == 'none':
        return None
    result = select_guarded_sms_arrival(db, conversation=conversation, occurred_at=when)
    outcome = result['outcome']
    if outcome in {'guard_unavailable', 'identity_changed'}:
        raise SmsArrivalDecisionUnavailable(outcome)
    if phrase_kind == 'clarification':
        outcome = 'qualified_arrival'
    current = result['conversation']
    if (current.state or '').lower() in {'taken-over', 'human_takeover', 'needs-review'}:
        return {'checked_in':False, 'mirrored':False, 'reason':'staff_review'}
    if outcome in {'no_nearby_booking', 'ambiguous', 'identity_missing', 'qualified_arrival'}:
        current.state = 'needs-review'
        body = ("What time is the appointment you're here for? A staff member will help you check in."
                if outcome == 'qualified_arrival' else
                "What time is your appointment? A staff member will help you check in."
                if outcome == 'identity_missing' else
                "I couldn't find an appointment around this time. What time is your appointment?"
                if outcome == 'no_nearby_booking' else
                "I found more than one appointment around this time. What time is yours? You can also use that appointment's arrival link.")
        if inbound_message_id is not None:
            enqueue_outbound_message_transactional(
                db=db, account=result['account'], conversation=current, body=body,
                author_type='system', status='queued',
                client_request_id=f'arrival-clarify:{inbound_message_id}', commit_metering=False)
        db.add(SmsConversationEvent(tenant_id=current.tenant_id, conversation_id=current.id,
            type='arrival_sms_needs_review', meta={'reason':outcome, 'message_id':inbound_message_id}))
        with transactional_stream_events(db, current.tenant_id):
            _post_assistant_message(db, tenant_id=current.tenant_id, provider_id=current.provider_id,
                sender='system', requires_alert=True, emit_sse=True,
                text=f'Please review the arrival SMS in conversation #{current.id} and identify the appointment.',
                metadata={'conversation_id':current.id,'message_id':inbound_message_id})
        db.flush()
        return {'checked_in':False, 'mirrored':False, 'reason':outcome}

    booking = result['booking']
    sessions = (db.query(SmsArrivalSession).filter(
        SmsArrivalSession.booking_id==booking.id, SmsArrivalSession.closed_at.is_(None),
        SmsArrivalSession.status.notin_(['closed','expired'])).with_for_update(nowait=True).all())
    live = [item for item in sessions if arrival_expires_at(item,booking) > when]
    if len(live)>1 or (live and live[0].conversation_id != current.id):
        current.state = 'needs-review'
        db.add(SmsConversationEvent(tenant_id=current.tenant_id, conversation_id=current.id,
            type='arrival_sms_needs_review', meta={'reason':'ambiguous_arrival_session', 'message_id':inbound_message_id}))
        with transactional_stream_events(db, current.tenant_id):
            _post_assistant_message(db, tenant_id=current.tenant_id, provider_id=current.provider_id,
                sender='system', requires_alert=True, emit_sse=True,
                text=f'Please review the arrival SMS in conversation #{current.id} and identify the appointment.',
                metadata={'conversation_id':current.id,'message_id':inbound_message_id})
        db.flush()
        return {'checked_in':False, 'mirrored':False, 'reason':'ambiguous_arrival_session'}
    with transactional_stream_events(db, current.tenant_id):
        if live:
            mutation = _mark_customer_arrived_for_conversation(
                db, tenant_id=current.tenant_id, conversation_id=current.id,
                booking_id=booking.id, arrival_id=live[0].id, now=when, source="sms")
        else:
            invitation = create_arrival_session(db, tenant_id=current.tenant_id,
                conversation_id=current.id, booking_id=booking.id, now=when)
            mutation = _mark_customer_arrived_for_conversation(
                db, tenant_id=current.tenant_id, conversation_id=current.id,
                booking_id=booking.id, arrival_id=invitation.session.id, now=when, source="sms")
        msg = create_customer_arrival_message(db, scoped=mutation.scoped, body=inbound_body,
                                              now=when, schedule_debounced_concierge=True)
    return {'arrival_session_id':mutation.scoped.session.id, 'arrival_message_id':msg.id,
            'booking_id':booking.id, 'checked_in':mutation.changed, 'mirrored':True}


def serialize_call_session(
    call: SmsArrivalCallSession,
    *,
    cfg=None,
) -> dict[str, Any]:
    return {
        "id": call.id,
        "arrival_session_id": call.arrival_session_id,
        "caller": call.caller,
        "status": call.status,
        "offer_sdp": call.offer_sdp,
        "answer_sdp": call.answer_sdp,
        "client_candidates": list(call.client_candidates_json or []),
        "provider_candidates": list(call.provider_candidates_json or []),
        "sms_wake_sent": bool(call.sms_wake_sent),
        "ice_servers": build_webrtc_ice_servers(cfg),
        "force_relay": bool(cfg.webrtc_force_relay) if cfg is not None else False,
        "created_at": call.created_at,
        "answered_at": call.answered_at,
        "ended_at": call.ended_at,
        "updated_at": call.updated_at,
    }


def get_active_call_session(
    db: Session,
    *,
    tenant_id: int,
    arrival_session_id: int,
) -> Optional[SmsArrivalCallSession]:
    return (
        db.query(SmsArrivalCallSession)
        .filter(
            SmsArrivalCallSession.tenant_id == tenant_id,
            SmsArrivalCallSession.arrival_session_id == arrival_session_id,
            SmsArrivalCallSession.status.in_(["ringing", "connected"]),
        )
        .order_by(SmsArrivalCallSession.id.desc())
        .first()
    )


def create_call_offer(
    db: Session,
    *,
    scoped: ScopedArrival,
    caller: str,
    offer_sdp: str,
    base_url: Optional[str] = None,
    now: Optional[datetime] = None,
) -> SmsArrivalCallSession:
    """Create a stateful WebRTC call offer; staff-initiated calls send a fail-closed /c/{code} wake SMS."""

    if caller not in ("staff", "customer"):
        raise ArrivalStateError("caller must be 'staff' or 'customer'.")
    sdp_clean = (offer_sdp or "").strip()
    if not sdp_clean or len(sdp_clean.encode("utf-8")) > ARRIVAL_SIGNAL_MAX_BYTES:
        raise ArrivalStateError("offer_sdp is empty or exceeds maximum allowed size.")

    current_time = _as_utc(now or datetime.now(timezone.utc))

    # End any stale ringing/connected call for this arrival session
    prior_calls = (
        db.query(SmsArrivalCallSession)
        .filter(
            SmsArrivalCallSession.arrival_session_id == scoped.session.id,
            SmsArrivalCallSession.tenant_id == scoped.booking.tenant_id,
            SmsArrivalCallSession.status.in_(["ringing", "connected"]),
        )
        .all()
    )
    for prior in prior_calls:
        prior.status = "ended"
        prior.ended_at = current_time
        prior.updated_at = current_time

    sms_wake_sent = False
    if caller == "staff":
        if not scoped.account.is_enabled:
            raise ArrivalDeliveryError(
                "SMS account is disabled; cannot send call wake-up SMS."
            )
        from .short_link_service import _resolve_public_base_url, get_active_arrival_short_link

        short_link = get_active_arrival_short_link(
            db,
            tenant_id=scoped.booking.tenant_id,
            arrival_session_id=scoped.session.id,
            now=current_time,
        )
        if short_link is None:
            raise ArrivalDeliveryError(
                "No active arrival short link exists for this session; cannot send /c/{code} wake SMS."
            )
        resolved_base = _resolve_public_base_url(base_url)
        call_url = (
            f"{resolved_base}/c/{short_link.code}"
            if resolved_base
            else f"/c/{short_link.code}"
        )
        try:
            enqueue_outbound_message_transactional(
                db=db,
                account=scoped.account,
                conversation=scoped.conversation,
                body=f"I'm calling you now — tap to answer: {call_url}",
                author_type="system",
                status="queued",
                ai_metadata={
                    "arrival_session_id": scoped.session.id,
                    "type": "arrival_call_wake",
                },
            )
            sms_wake_sent = True
        except Exception as exc:
            raise ArrivalDeliveryError(
                f"Failed to enqueue call wake-up SMS: {exc}"
            ) from exc

    call = SmsArrivalCallSession(
        arrival_session_id=scoped.session.id,
        tenant_id=scoped.booking.tenant_id,
        caller=caller,
        status="ringing",
        offer_sdp=sdp_clean,
        answer_sdp=None,
        client_candidates_json=[],
        provider_candidates_json=[],
        sms_wake_sent=sms_wake_sent,
        created_at=current_time,
        updated_at=current_time,
    )
    db.add(call)
    db.flush()

    event_payload = {
        "callId": str(call.id),
        "arrival_session_id": scoped.session.id,
        "booking_id": scoped.booking.id,
        "caller": caller,
        "status": "ringing",
        "offer_sdp": call.offer_sdp,
    }
    if caller == "customer":
        arrival_event_broker.publish_tenant_event(
            scoped.booking.tenant_id,
            "incoming_call",
            {
                **event_payload,
                "targetAlertId": f"call:{call.id}",
                "title": "Incoming Customer Call",
                "bodyLines": ["Guest is calling on their arrival link."],
            },
        )
    else:
        arrival_event_broker.publish_tenant_event(
            scoped.booking.tenant_id,
            "call_updated",
            event_payload,
        )
    arrival_event_broker.publish_session_event(
        scoped.session.id,
        "call_updated",
        event_payload,
    )
    return call


def answer_call_session(
    db: Session,
    *,
    scoped: ScopedArrival,
    call_id: int,
    answer_sdp: str,
    now: Optional[datetime] = None,
) -> SmsArrivalCallSession:
    """Answer a ringing WebRTC call session and broadcast connected (silence ringing)."""

    sdp_clean = (answer_sdp or "").strip()
    if not sdp_clean or len(sdp_clean.encode("utf-8")) > ARRIVAL_SIGNAL_MAX_BYTES:
        raise ArrivalStateError("answer_sdp is empty or exceeds maximum allowed size.")

    call = (
        db.query(SmsArrivalCallSession)
        .filter(
            SmsArrivalCallSession.id == call_id,
            SmsArrivalCallSession.arrival_session_id == scoped.session.id,
            SmsArrivalCallSession.tenant_id == scoped.booking.tenant_id,
        )
        .first()
    )
    if call is None:
        raise ArrivalNotFoundError("Call session not found.")
    if call.status != "ringing":
        raise ArrivalStateError(f"Cannot answer a call in status '{call.status}'.")

    current_time = _as_utc(now or datetime.now(timezone.utc))
    call.answer_sdp = sdp_clean
    call.status = "connected"
    call.answered_at = current_time
    call.updated_at = current_time
    db.flush()

    payload = {
        "callId": str(call.id),
        "arrival_session_id": scoped.session.id,
        "status": "connected",
        "answer_sdp": call.answer_sdp,
        "targetAlertId": f"call:{call.id}",
    }
    arrival_event_broker.publish_tenant_event(
        scoped.booking.tenant_id, "call_updated", payload
    )
    arrival_event_broker.publish_session_event(
        scoped.session.id, "call_updated", payload
    )
    return call


def add_call_ice_candidate(
    db: Session,
    *,
    scoped: ScopedArrival,
    call_id: int,
    role: str,
    candidate: Any,
    now: Optional[datetime] = None,
) -> SmsArrivalCallSession:
    """Append an ICE candidate to a stateful WebRTC call session and broadcast it."""

    if role not in ("staff", "customer"):
        raise ArrivalStateError("role must be 'staff' or 'customer'.")
    call = (
        db.query(SmsArrivalCallSession)
        .filter(
            SmsArrivalCallSession.id == call_id,
            SmsArrivalCallSession.arrival_session_id == scoped.session.id,
            SmsArrivalCallSession.tenant_id == scoped.booking.tenant_id,
        )
        .first()
    )
    if call is None:
        raise ArrivalNotFoundError("Call session not found.")
    if call.status not in ("ringing", "connected"):
        raise ArrivalStateError("Cannot add ICE candidate to an ended call.")

    current_time = _as_utc(now or datetime.now(timezone.utc))
    if role == "customer":
        existing = list(call.client_candidates_json or [])
        existing.append(candidate)
        call.client_candidates_json = existing
    else:
        existing = list(call.provider_candidates_json or [])
        existing.append(candidate)
        call.provider_candidates_json = existing
    call.updated_at = current_time
    db.flush()

    payload = {
        "callId": str(call.id),
        "arrival_session_id": scoped.session.id,
        "sender_role": role,
        "candidate": candidate,
    }
    arrival_event_broker.publish_tenant_event(
        scoped.booking.tenant_id, "call_candidate", payload
    )
    arrival_event_broker.publish_session_event(
        scoped.session.id, "call_candidate", payload
    )
    return call


def end_call_session(
    db: Session,
    *,
    scoped: ScopedArrival,
    call_id: int,
    end_status: str = "ended",
    now: Optional[datetime] = None,
) -> SmsArrivalCallSession:
    """End or decline a WebRTC call session and broadcast silence."""

    if end_status not in ("ended", "declined"):
        raise ArrivalStateError("end_status must be 'ended' or 'declined'.")
    call = (
        db.query(SmsArrivalCallSession)
        .filter(
            SmsArrivalCallSession.id == call_id,
            SmsArrivalCallSession.arrival_session_id == scoped.session.id,
            SmsArrivalCallSession.tenant_id == scoped.booking.tenant_id,
        )
        .first()
    )
    if call is None:
        raise ArrivalNotFoundError("Call session not found.")

    current_time = _as_utc(now or datetime.now(timezone.utc))
    if call.status in ("ringing", "connected"):
        call.status = end_status
        call.ended_at = current_time
        call.updated_at = current_time
        db.flush()

    payload = {
        "callId": str(call.id),
        "arrival_session_id": scoped.session.id,
        "status": call.status,
        "targetAlertId": f"call:{call.id}",
    }
    arrival_event_broker.publish_tenant_event(
        scoped.booking.tenant_id, "call_updated", payload
    )
    arrival_event_broker.publish_session_event(
        scoped.session.id, "call_updated", payload
    )
    return call


def create_call_signal(
    db: Session,
    *,
    scoped: ScopedArrival,
    call_id: str,
    sender_role: str,
    signal_type: str,
    payload: str,
    now: Optional[datetime] = None,
) -> SmsArrivalCallSignal:
    """Persist and broadcast an anonymized WebRTC call signal within tenant/session scope."""

    cleaned_call_id = (call_id or "").strip()
    if not cleaned_call_id or len(cleaned_call_id) > 64:
        raise ArrivalStateError("call_id must be between 1 and 64 characters")
    if sender_role not in ALLOWED_CALL_SENDER_ROLES:
        raise ArrivalStateError("invalid call signal sender role")
    if signal_type not in ALLOWED_CALL_SIGNAL_TYPES:
        raise ArrivalStateError("unsupported WebRTC call signal type")

    raw_payload = payload or ""
    if not raw_payload.strip():
        raise ArrivalStateError("call signal payload must not be empty")
    if len(raw_payload.encode("utf-8")) > ARRIVAL_SIGNAL_MAX_BYTES:
        raise ArrivalStateError(
            f"call signal payload exceeds maximum size of {ARRIVAL_SIGNAL_MAX_BYTES} bytes"
        )

    current_time = _as_utc(now or datetime.now(timezone.utc))
    signal = SmsArrivalCallSignal(
        arrival_session_id=scoped.session.id,
        tenant_id=scoped.booking.tenant_id,
        call_id=cleaned_call_id,
        sender_role=sender_role,
        signal_type=signal_type,
        payload=raw_payload,
        created_at=current_time,
    )
    db.add(signal)
    db.flush()

    event_payload = {
        "id": signal.id,
        "arrival_session_id": scoped.session.id,
        "call_id": signal.call_id,
        "sender_role": signal.sender_role,
        "signal_type": signal.signal_type,
        "payload": signal.payload,
        "created_at": signal.created_at.isoformat(),
    }
    arrival_event_broker.publish_tenant_event(
        scoped.booking.tenant_id,
        "call_signal",
        event_payload,
    )
    arrival_event_broker.publish_session_event(
        scoped.session.id,
        "call_signal",
        event_payload,
    )
    return signal


def _load_arrival_display_names(
    db: Session,
    scoped: ScopedArrival,
    *,
    include_client_name: bool = False,
) -> dict[str, Optional[str]]:
    tenant_id = scoped.booking.tenant_id
    tenant = db.query(Tenant.name).filter(Tenant.id == tenant_id).first()
    service = (
        db.query(Service.name)
        .filter(Service.id == scoped.booking.service_id, Service.tenant_id == tenant_id)
        .first()
    )
    provider = (
        db.query(Provider.name)
        .filter(Provider.id == scoped.booking.provider_id, Provider.tenant_id == tenant_id)
        .first()
    )
    location_name: Optional[str] = None
    if scoped.booking.location_id is not None:
        loc = (
            db.query(Location.name)
            .filter(Location.id == scoped.booking.location_id, Location.tenant_id == tenant_id)
            .first()
        )
        location_name = loc[0] if loc else None

    result: dict[str, Optional[str]] = {
        "business_name": tenant[0] if tenant else "Appointment Venue",
        "service_name": service[0] if service else "Appointment",
        "provider_name": provider[0] if provider else "Your Specialist",
        "location_name": location_name,
    }
    if include_client_name:
        result["client_name"] = redact_phone_numbers((scoped.booking.client_name or "").strip() or "name not recorded")
    return result


def build_public_arrival_view(
    db: Session,
    scoped: ScopedArrival,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Assemble PII-minimized venue/appointment/instructions/window/message payload."""

    current_time = _as_utc(now or datetime.now(timezone.utc))
    names = _load_arrival_display_names(db, scoped, include_client_name=False)
    cfg = get_or_create_operational_settings(db, scoped.booking.tenant_id)
    window_info = compute_arrival_window_info(db, scoped, now=current_time)
    messages = list_arrival_messages(
        db,
        tenant_id=scoped.booking.tenant_id,
        arrival_session_id=scoped.session.id,
    )
    active_call = get_active_call_session(
        db,
        tenant_id=scoped.booking.tenant_id,
        arrival_session_id=scoped.session.id,
    )

    parking_image_url: Optional[str] = None
    if cfg.arrival_parking_image_rel_path:
        try:
            if resolve_mms_media_path(cfg.arrival_parking_image_rel_path).is_file():
                parking_image_url = (
                    f"/api/public/arrival/media/{cfg.arrival_parking_image_rel_path}"
                )
        except ValueError:
            parking_image_url = None

    return {
        "business_name": names["business_name"] or "Appointment Venue",
        "service_name": names["service_name"] or "Appointment",
        "provider_name": names["provider_name"] or "Your Specialist",
        "location_name": names["location_name"],
        "booking_start_time": scoped.booking.start_time,
        "booking_end_time": scoped.booking.end_time,
        "state": compute_arrival_state(scoped.session, scoped.booking, now=current_time),
        "arrived_at": scoped.session.arrived_at,
        "acknowledged_at": scoped.session.acknowledged_at,
        "concierge_enabled": bool(scoped.session.concierge_enabled),
        "arrival_address": cfg.arrival_address or "",
        "arrival_parking_instructions": cfg.arrival_parking_instructions or "",
        "arrival_google_maps_url": cfg.arrival_google_maps_url or "",
        "arrival_welcome_message": cfg.arrival_welcome_message or "",
        "parking_image_url": parking_image_url,
        "window_open": window_info["window_open"],
        "window_opens_at": window_info["window_opens_at"],
        "window_closes_at": window_info["window_closes_at"],
        "window_reason": window_info["window_reason"],
        "can_check_in": window_info["can_check_in"],
        "can_chat": window_info["can_chat"],
        "can_call": window_info["can_call"],
        "can_reschedule": window_info["can_reschedule"],
        "can_cancel": window_info["can_cancel"],
        "already_rescheduled": window_info["already_rescheduled"],
        "voice_call_enabled": window_info["voice_call_enabled"],
        "arrival_chat_enabled": window_info["arrival_chat_enabled"],
        "require_checkin_for_chat_and_call": window_info[
            "require_checkin_for_chat_and_call"
        ],
        "webrtc_ice_servers": build_webrtc_ice_servers(cfg),
        "webrtc_force_relay": bool(cfg.webrtc_force_relay),
        "active_call": (
            serialize_call_session(active_call, cfg=cfg) if active_call else None
        ),
        "messages": [serialize_arrival_message(m) for m in messages],
    }


def build_admin_arrival_detail(
    db: Session,
    *,
    tenant_id: int,
    arrival_id: int,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Assemble authenticated tenant-scoped staff arrival detail with live chat thread & quick replies."""

    scoped = get_tenant_arrival_detail(db, tenant_id=tenant_id, arrival_id=arrival_id)
    names = _load_arrival_display_names(db, scoped, include_client_name=True)
    cfg = get_or_create_operational_settings(db, tenant_id)
    messages = list_arrival_messages(
        db,
        tenant_id=tenant_id,
        arrival_session_id=scoped.session.id,
    )
    active_call = get_active_call_session(
        db,
        tenant_id=tenant_id,
        arrival_session_id=scoped.session.id,
    )
    expires_at = arrival_expires_at(scoped.session, scoped.booking)

    quick_replies_view: list[dict[str, Any]] = []
    for item in normalize_quick_replies(cfg.arrival_quick_replies_json):
        rel = item.get("image_rel_path")
        has_img = False
        img_url: Optional[str] = None
        if isinstance(rel, str) and rel.strip():
            try:
                if resolve_mms_media_path(rel).is_file():
                    has_img = True
                    img_url = f"/api/admin/operational-settings/quick-replies/{item['slot']}/image"
            except ValueError:
                has_img = False
        quick_replies_view.append(
            {
                "slot": int(item["slot"]),
                "label": item["label"],
                "message": item["message"],
                "has_image": has_img,
                "image_url": img_url,
                "is_room_details": int(item["slot"]) == 3,
            }
        )

    has_customer_message = any(
        m.sender_type == "customer"
        and ((m.body and m.body.strip()) or (m.media_rel_path and m.media_rel_path.strip()))
        for m in messages
    )
    confirmed_arrived = bool(
        scoped.session.arrived_at is not None and has_customer_message
    )

    return {
        "id": scoped.session.id,
        "booking_id": scoped.booking.id,
        "conversation_id": scoped.conversation.id,
        "provider_id": scoped.booking.provider_id,
        "sms_account_id": scoped.account.id,
        "service_id": scoped.booking.service_id,
        "location_id": scoped.booking.location_id,
        "state": compute_arrival_state(scoped.session, scoped.booking, now=now),
        "confirmed_arrived": confirmed_arrived,
        "arrived_at": scoped.session.arrived_at,
        "acknowledged_at": scoped.session.acknowledged_at,
        "created_at": scoped.session.created_at,
        "expires_at": expires_at,
        "booking_time": scoped.booking.start_time,
        "concierge_enabled": bool(scoped.session.concierge_enabled),
        "last_customer_activity_at": scoped.session.last_customer_activity_at,
        "room_details_sent_at": scoped.session.room_details_sent_at,
        "booking_end_alarm_at": scoped.session.booking_end_alarm_at,
        "booking_end_alarm_active": bool(scoped.session.booking_end_alarm_active),
        "booking_end_alarm_acked_at": scoped.session.booking_end_alarm_acked_at,
        "followup_alert_active": bool(scoped.session.followup_alert_active),
        "followup_reason": scoped.session.followup_reason,
        "voice_guard_until": scoped.session.voice_guard_until,
        "closed_at": scoped.session.closed_at,
        "deferred_loud_alert_at": scoped.session.deferred_loud_alert_at,
        "service_name": names["service_name"],
        "provider_name": names["provider_name"],
        "location_name": names["location_name"],
        "client_name": names.get("client_name"),
        "quick_replies": quick_replies_view,
        "webrtc_ice_servers": build_webrtc_ice_servers(cfg),
        "webrtc_force_relay": bool(cfg.webrtc_force_relay),
        "active_call": (
            serialize_call_session(active_call, cfg=cfg) if active_call else None
        ),
        "messages": [serialize_arrival_message(m) for m in messages],
    }
