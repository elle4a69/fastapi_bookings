"""Native Two-Stage Conversational SMS Booking Service.

Implements strict server-gated two-stage conversational booking for live SMS:
- Stage 1 (``propose_sms_booking``): Validates tenant/provider/service/mode/
  lead-time/availability and fail-closed policies (deposits, management
  approval), supersedes any prior active proposal on the conversation, and
  persists a short-lived ``SmsBookingProposal(status="awaiting_confirmation")``.
  Creates ZERO ``Booking`` rows and ZERO ``ReservedTime`` holds.
- Stage 2 (``confirm_sms_booking_proposal``): Triggered deterministically on a
  subsequent customer turn after strict full-match confirmation. Locks the
  proposal and provider rows, enforces cross-turn confirmation, re-verifies
  expiry/policy/availability, and executes the atomic booking transaction
  (``Booking``, ``BookingSlotAllocation``, resource allocation, ``OutboxEvent``,
  itinerary recalculation, and sanitized ``SmsConversationEvent``).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from ...core.clock import tenant_now
import logging
import re
from typing import Any, Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...core.capability_validator import (
    ServiceModeValidationError,
    validate_booking_service_mode,
)
from ...core.state_machine import BookingStatus
from ...models import (
    BlockedTime,
    Booking,
    Client,
    Location,
    Provider,
    ReservedTime,
    Service,
    SmsBookingProposal,
    SmsConversation,
    SmsConversationEvent,
    Tenant,
)
from .. import scheduling_service, slot_allocation_service
from .booking_command_service import (
    BookingCommandError,
    BookingCommandService,
    BookingConflictError,
)
from ..scheduling_utils import resolve_effective_buffers, resolve_tenant_timezone
from ..outbox_service import create_outbox_event
from ..sms.arrival_event_broker import arrival_event_broker
from ..sms.transports.base import normalize_sms_destination
from .itinerary_service import recalculate_provider_itinerary

logger = logging.getLogger(__name__)

# Strict full-match confirmation whitelist (rejects conditional/ambiguous replies
# such as "yes but 4pm", "maybe", or questions containing "?").
_EXPLICIT_CONFIRMATION_PHRASES = frozenset(
    {
        "yes",
        "yep",
        "yeah",
        "yup",
        "confirm",
        "confirmed",
        "yes please",
        "yep please",
        "yeah please",
        "book it",
        "book it please",
        "go ahead",
        "go ahead and book",
        "go ahead and book it",
        "sounds good",
        "sounds great",
        "lock it in",
        "please book",
        "please book it",
        "please confirm",
        "yes confirm",
        "yes book it",
        "that works",
        "perfect book it",
        "ok book it",
        "okay book it",
    }
)

# Strict full-match rejection whitelist.
_EXPLICIT_REJECTION_PHRASES = frozenset(
    {
        "no",
        "nope",
        "nah",
        "cancel",
        "cancel it",
        "never mind",
        "nevermind",
        "no thanks",
        "no thank you",
        "don't book",
        "dont book",
        "do not book",
        "don't book it",
        "dont book it",
        "do not book it",
        "pass",
        "not now",
        "forget it",
    }
)


def _normalize_reply_phrase(text: Optional[str]) -> str:
    """Normalize customer reply text for strict full-match phrase checks."""
    if not text or not isinstance(text, str):
        return ""
    cleaned = text.strip().lower()
    # Replace commas with spaces and strip trailing periods/exclamations only
    # (never strip '?' so questions fail closed).
    cleaned = cleaned.replace(",", " ")
    cleaned = re.sub(r"[.!]+$", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def is_explicit_booking_confirmation(text: Optional[str]) -> bool:
    """Return True only when ``text`` is an unambiguous full-match confirmation."""
    if not text or not isinstance(text, str):
        return False
    if "?" in text:
        return False
    normalized = _normalize_reply_phrase(text)
    return normalized in _EXPLICIT_CONFIRMATION_PHRASES


def is_explicit_booking_rejection(text: Optional[str]) -> bool:
    """Return True only when ``text`` is an unambiguous full-match rejection."""
    if not text or not isinstance(text, str):
        return False
    if "?" in text:
        return False
    normalized = _normalize_reply_phrase(text)
    return normalized in _EXPLICIT_REJECTION_PHRASES


def _ensure_utc(dt: datetime) -> datetime:
    """Return a timezone-aware UTC datetime (handles SQLite naive readbacks)."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_tenant_timezone(tz_name: Optional[str]) -> ZoneInfo:
    """Resolve an IANA timezone name; fail closed if missing or invalid."""
    if not tz_name or not str(tz_name).strip():
        raise ValueError("Tenant timezone is not configured.")
    try:
        return ZoneInfo(str(tz_name).strip())
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Invalid tenant timezone '{tz_name}': {exc}") from exc


_ISO_SINGLE_DIGIT_RE = re.compile(
    r"^(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})(?P<sep>[T ])(?P<h>\d{1,2}):(?P<min>\d{2})(?::(?P<s>\d{2})(?P<frac>\.\d+)?)?\s*(?P<tz>Z|z|[+-]\d{2}:?\d{2})?$"
)
_LOCAL_12H_RE = re.compile(
    r"^(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})[T ]+(?P<h>\d{1,2})(?::(?P<min>\d{2}))?(?::(?P<s>\d{2}))?\s*(?P<ampm>am|pm)$",
    re.IGNORECASE,
)
_SERVICE_MODE_ALIASES = {
    "in_call": "in_call",
    "incall": "in_call",
    "in-call": "in_call",
    "in call": "in_call",
    "out_call": "out_call",
    "outcall": "out_call",
    "out-call": "out_call",
    "out call": "out_call",
}


def _parse_start_time_utc(start_time_iso: str, tenant_tz_name: Optional[str]) -> datetime:
    """Parse an unambiguous ISO-8601 or YYYY-MM-DD 12h start time into UTC."""
    if not start_time_iso or not isinstance(start_time_iso, str):
        raise ValueError("start_time must be a non-empty ISO-8601 datetime string.")
    raw = start_time_iso.strip()

    m12 = _LOCAL_12H_RE.match(raw)
    if m12:
        year = int(m12.group("y"))
        month = int(m12.group("m"))
        day = int(m12.group("d"))
        hour = int(m12.group("h"))
        minute = int(m12.group("min") or 0)
        second = int(m12.group("s") or 0)
        ampm = m12.group("ampm").lower()
        if hour < 1 or hour > 12:
            raise ValueError(f"Invalid 12-hour clock value in start_time '{start_time_iso}'.")
        if ampm == "pm" and hour != 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        tz = _resolve_tenant_timezone(tenant_tz_name)
        return datetime(year, month, day, hour, minute, second, tzinfo=tz).astimezone(timezone.utc)

    m_iso = _ISO_SINGLE_DIGIT_RE.match(raw)
    if m_iso:
        tz_part = m_iso.group("tz") or ""
        if tz_part.lower() == "z":
            tz_part = "+00:00"
        elif tz_part and len(tz_part) == 5 and ":" not in tz_part:
            tz_part = f"{tz_part[:3]}:{tz_part[3:]}"
        sec_part = f":{m_iso.group('s')}" if m_iso.group("s") is not None else ":00"
        frac_part = m_iso.group("frac") or ""
        normalized = (
            f"{int(m_iso.group('y')):04d}-{int(m_iso.group('m')):02d}-{int(m_iso.group('d')):02d}"
            f"T{int(m_iso.group('h')):02d}:{m_iso.group('min')}{sec_part}{frac_part}{tz_part}"
        )
    else:
        normalized = raw[:-1] + "+00:00" if raw[-1:] in ("Z", "z") else raw

    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(
            f"Invalid ISO-8601 start_time '{start_time_iso}': {exc}. "
            "Pass full 24-hour ISO-8601 date and time with timezone offset "
            "(e.g., '2026-12-28T14:30:00+11:00')."
        ) from exc

    if parsed.tzinfo is None:
        tz = _resolve_tenant_timezone(tenant_tz_name)
        parsed = parsed.replace(tzinfo=tz)
    return parsed.astimezone(timezone.utc)


def _check_slot_conflicts(
    db: Session,
    *,
    tenant_id: int,
    provider_obj: Provider,
    service_obj: Service,
    start_time: datetime,
    end_time: datetime,
    location_obj: Optional[Location] = None,
    idempotency_key: Optional[str] = None,
    service_mode: str = "in_call",
) -> Optional[str]:
    """Return a conflict reason string if the slot is unavailable, else None."""
    now_utc = tenant_now(tenant_id, db)
    buf_before, buf_after = resolve_effective_buffers(service_obj, service_mode)
    padded_start = start_time - timedelta(minutes=buf_before)
    padded_end = end_time + timedelta(minutes=buf_after)

    buffer_prefilter_margin = timedelta(minutes=120)
    active_bookings = (
        db.query(Booking)
        .filter(
            Booking.provider_id == provider_obj.id,
            Booking.status != BookingStatus.CANCELLED,
            Booking.start_time < padded_end + buffer_prefilter_margin,
            Booking.end_time > padded_start - buffer_prefilter_margin,
        )
        .all()
    )
    for b in active_bookings:
        if idempotency_key and b.idempotency_key == idempotency_key:
            continue
        b_start = _ensure_utc(b.start_time)
        b_end = _ensure_utc(b.end_time)
        b_buf_before, b_buf_after = resolve_effective_buffers(
            b.service, getattr(b, "service_mode", "in_call")
        )
        b_blocked_start = b_start - timedelta(minutes=b_buf_before)
        b_blocked_end = b_end + timedelta(minutes=b_buf_after)
        if b_blocked_start < padded_end and b_blocked_end > padded_start:
            return "The requested time slot overlaps an existing booking."

    blocked_time = (
        db.query(BlockedTime)
        .filter(
            BlockedTime.tenant_id == tenant_id,
            BlockedTime.active.is_(True),
            (BlockedTime.provider_id == provider_obj.id) | (BlockedTime.provider_id.is_(None)),
            BlockedTime.start_time < end_time,
            BlockedTime.end_time > start_time,
        )
        .first()
    )
    if blocked_time:
        return "The requested time slot is blocked by provider schedule."

    active_reservation = (
        db.query(ReservedTime)
        .filter(
            ReservedTime.tenant_id == tenant_id,
            ReservedTime.status == "reserved",
            (ReservedTime.provider_id == provider_obj.id) | (ReservedTime.provider_id.is_(None)),
            ReservedTime.start_time < end_time,
            ReservedTime.end_time > start_time,
            (ReservedTime.expires_at.is_(None)) | (ReservedTime.expires_at > now_utc),
        )
        .first()
    )
    if active_reservation:
        return "The requested time slot is currently reserved."

    resources = scheduling_service.find_available_resources(
        db,
        service=service_obj,
        start_time=start_time,
        end_time=end_time,
        provider=provider_obj,
        location=location_obj,
    )
    if resources is None:
        return "Required resources are not available for this time slot."

    return None


class SmsClientIdentityNeedsReview(ValueError):
    """The conversation cannot be safely linked to exactly one client."""


def _lookup_existing_client(
    db: Session, *, tenant_id: int, conversation: SmsConversation,
    proposal_client_id: Optional[int] = None,
) -> Optional[Client]:
    """Match the sender's normalized phone and reject ambiguous or mismatched links."""
    phone = normalize_sms_destination(conversation.customer_address or "")
    if not phone:
        raise SmsClientIdentityNeedsReview()
    rows = []
    for client in db.query(Client).filter(Client.tenant_id == tenant_id,
            Client.phone.is_not(None), Client.deleted_at.is_(None)).yield_per(500):
        if normalize_sms_destination(client.phone) == phone:
            rows.append(client)
            if len(rows) > 1:
                raise SmsClientIdentityNeedsReview()
    linked_ids = {value for value in (proposal_client_id, conversation.client_id) if value is not None}
    if len(linked_ids) > 1 or (linked_ids and (not rows or rows[0].id not in linked_ids)):
        raise SmsClientIdentityNeedsReview()
    if rows and not rows[0].active:
        raise SmsClientIdentityNeedsReview()
    return rows[0] if rows else None


def get_active_sms_proposal(
    db: Session,
    *,
    tenant_id: int,
    conversation_id: int,
    for_update: bool = False,
) -> Optional[SmsBookingProposal]:
    """Return the latest active ``awaiting_confirmation`` proposal for a conversation."""
    query = (
        db.query(SmsBookingProposal)
        .filter(
            SmsBookingProposal.tenant_id == tenant_id,
            SmsBookingProposal.conversation_id == conversation_id,
            SmsBookingProposal.status == "awaiting_confirmation",
        )
        .order_by(SmsBookingProposal.id.desc())
    )
    if for_update:
        query = query.with_for_update()
    return query.first()


def propose_sms_booking(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    conversation_id: int,
    service_id: int,
    start_time_iso: str,
    created_turn_ref: str,
    service_mode: str = "in_call",
    client_name: Optional[str] = None,
    service_address: Optional[str] = None,
    notes: Optional[str] = None,
    location_id: Optional[int] = None,
    sms_account_id: Optional[int] = None,
    ttl_minutes: int = 15,
) -> Dict[str, Any]:
    """Stage 1: Validate availability and persist a short-lived ``SmsBookingProposal``.

    Does NOT create a ``Booking`` or ``ReservedTime`` row.
    """
    if not created_turn_ref or not str(created_turn_ref).strip():
        return {"success": False, "error": "A valid turn reference is required to create a booking proposal."}

    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if not tenant:
        return {"success": False, "error": f"Tenant {tenant_id} not found."}

    try:
        start_time_utc = _parse_start_time_utc(start_time_iso, tenant.timezone)
    except ValueError as exc:
        return {"success": False, "status": "invalid_start_time", "error": str(exc)}

    conversation = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.id == conversation_id,
            SmsConversation.tenant_id == tenant_id,
            SmsConversation.provider_id == provider_id,
        )
        .first()
    )
    if not conversation:
        return {
            "success": False,
            "error": "SMS conversation not found or unauthorized for this tenant/provider.",
        }

    service_obj = (
        db.query(Service)
        .filter(
            Service.id == service_id,
            Service.tenant_id == tenant_id,
            Service.active.is_(True),
            Service.deleted_at.is_(None),
        )
        .first()
    )
    if not service_obj:
        return {
            "success": False,
            "error": f"Service id {service_id} not found or inactive for tenant {tenant_id}.",
        }

    provider_obj = (
        db.query(Provider)
        .filter(
            Provider.id == provider_id,
            Provider.tenant_id == tenant_id,
            Provider.active.is_(True),
            Provider.deleted_at.is_(None),
        )
        .first()
    )
    if not provider_obj:
        return {
            "success": False,
            "error": f"Provider id {provider_id} not found or inactive for tenant {tenant_id}.",
        }

    if service_obj.providers:
        eligible_provider_ids = {sp.provider_id for sp in service_obj.providers}
        if provider_obj.id not in eligible_provider_ids:
            return {
                "success": False,
                "error": "Provider is not eligible for the requested service.",
            }

    raw_mode = str(service_mode or "in_call").strip().lower()
    service_mode = _SERVICE_MODE_ALIASES.get(raw_mode, raw_mode)
    try:
        validate_booking_service_mode(
            service_mode=service_mode,
            service=service_obj,
            provider=provider_obj,
            tenant=tenant,
        )
    except ServiceModeValidationError as exc:
        return {"success": False, "status": "invalid_mode", "error": str(exc)}

    if service_mode == "out_call" and not (service_address or "").strip():
        return {
            "success": False,
            "error": "service_address is required for out_call bookings.",
        }

    from ..sms.operational_settings_service import get_min_booking_notice_minutes

    now_utc = tenant_now(tenant_id, db)
    min_notice = get_min_booking_notice_minutes(db, tenant_id)
    if min_notice > 0 and start_time_utc < now_utc + timedelta(minutes=min_notice):
        return {
            "success": False,
            "status": "too_soon",
            "error": f"Bookings must be made at least {min_notice} minutes in advance.",
        }

    duration_minutes = int(service_obj.duration or 30)
    end_time_utc = start_time_utc + timedelta(minutes=duration_minutes)

    # Fail-closed check 1: Paid deposits require payment/staff handoff
    deposit_amount = float(service_obj.deposit_amount or 0)
    if deposit_amount > 0:
        return {
            "success": False,
            "requires_escalation": True,
            "escalation_reason": "deposit_required",
            "error": (
                "This service requires a deposit before booking can be confirmed "
                "and must be handled by staff or via the payment flow."
            ),
        }

    # Fail-closed check 2: Management approval required on existing client
    try:
        existing_client = _lookup_existing_client(db, tenant_id=tenant_id, conversation=conversation)
    except SmsClientIdentityNeedsReview:
        return {"success": False, "requires_escalation": True, "escalation_reason": "client_identity_ambiguous",
                "error": "Client identity needs staff review before booking."}
    if existing_client and existing_client.management_approval_required:
        return {
            "success": False,
            "requires_escalation": True,
            "escalation_reason": "management_approval_required",
            "error": "This client requires management approval before booking.",
        }

    location_obj = None
    if location_id is not None:
        location_obj = (
            db.query(Location)
            .filter(Location.id == location_id, Location.tenant_id == tenant_id)
            .first()
        )
        if not location_obj:
            return {"success": False, "error": f"Location id {location_id} not found for tenant {tenant_id}."}

    conflict_reason = _check_slot_conflicts(
        db,
        tenant_id=tenant_id,
        provider_obj=provider_obj,
        service_obj=service_obj,
        start_time=start_time_utc,
        end_time=end_time_utc,
        location_obj=location_obj,
        service_mode=service_mode,
    )
    if conflict_reason:
        return {"success": False, "status": "unavailable", "error": conflict_reason}

    # Supersede any prior active awaiting_confirmation proposals on this conversation
    prior_proposals = (
        db.query(SmsBookingProposal)
        .filter(
            SmsBookingProposal.tenant_id == tenant_id,
            SmsBookingProposal.conversation_id == conversation_id,
            SmsBookingProposal.status == "awaiting_confirmation",
        )
        .all()
    )
    for old_prop in prior_proposals:
        old_prop.status = "superseded"
        old_prop.updated_at = now_utc

    expires_at = now_utc + timedelta(minutes=ttl_minutes)
    proposal = SmsBookingProposal(
        tenant_id=tenant_id,
        provider_id=provider_obj.id,
        sms_account_id=sms_account_id if sms_account_id is not None else conversation.sms_account_id,
        conversation_id=conversation.id,
        service_id=service_obj.id,
        location_id=location_obj.id if location_obj else None,
        client_id=existing_client.id if existing_client else None,
        booking_id=None,
        start_time=start_time_utc,
        end_time=end_time_utc,
        service_mode=service_mode,
        client_name=(client_name or "").strip() or None,
        service_address=(service_address or "").strip() or None,
        notes=(notes or "").strip() or None,
        created_turn_ref=str(created_turn_ref).strip(),
        confirmed_turn_ref=None,
        status="awaiting_confirmation",
        expires_at=expires_at,
    )
    db.add(proposal)
    db.flush()

    # Sanitized audit event (ZERO PII, ZERO proposal_token)
    event = SmsConversationEvent(
        tenant_id=tenant_id,
        conversation_id=conversation.id,
        type="booking_proposal_created",
        meta={
            "proposal_id": proposal.id,
            "service_id": service_obj.id,
            "provider_id": provider_obj.id,
            "service_mode": service_mode,
            "expires_at": expires_at.isoformat(),
        },
    )
    db.add(event)
    db.commit()
    db.refresh(proposal)

    return {
        "success": True,
        "proposal_id": proposal.id,
        "status": proposal.status,
        "service_id": service_obj.id,
        "service_name": service_obj.name,
        "provider_id": provider_obj.id,
        "provider_name": provider_obj.name,
        "start_time": start_time_utc.isoformat(),
        "end_time": end_time_utc.isoformat(),
        "service_mode": service_mode,
        "price": float(service_obj.price) if service_obj.price is not None else None,
        "expires_at": expires_at.isoformat(),
        "message": (
            "Proposal created (not yet booked). Present the booking summary to the "
            "customer and ask them to reply with a clear confirmation such as 'Yes' "
            "or 'Confirm' in their next message."
        ),
    }


def confirm_sms_booking_proposal(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    conversation_id: int,
    proposal_id: int,
    current_turn_ref: str,
    require_cross_turn: bool = True,
) -> Dict[str, Any]:
    """Stage 2: Atomically confirm a persisted ``SmsBookingProposal`` into a ``Booking``."""
    proposal = (
        db.query(SmsBookingProposal)
        .filter(
            SmsBookingProposal.id == proposal_id,
            SmsBookingProposal.tenant_id == tenant_id,
            SmsBookingProposal.provider_id == provider_id,
            SmsBookingProposal.conversation_id == conversation_id,
        )
        .with_for_update()
        .first()
    )
    if not proposal:
        return {
            "success": False,
            "status": "not_found",
            "error": "Booking proposal not found for this tenant, provider, and conversation.",
        }

    # Idempotent replay if already confirmed
    if proposal.status == "confirmed" and proposal.booking_id is not None:
        existing_booking = (
            db.query(Booking)
            .filter(Booking.id == proposal.booking_id, Booking.tenant_id == tenant_id)
            .first()
        )
        return {
            "success": True,
            "idempotent_replay": True,
            "status": "confirmed",
            "proposal_id": proposal.id,
            "booking_id": proposal.booking_id,
            "booking": existing_booking,
        }

    if proposal.status != "awaiting_confirmation":
        return {
            "success": False,
            "status": proposal.status,
            "error": f"Booking proposal is not awaiting confirmation (status={proposal.status}).",
        }

    # Physical cross-turn guard: same-turn confirmation is forbidden unless explicitly overridden by autopilot
    if require_cross_turn and proposal.created_turn_ref == str(current_turn_ref).strip():
        return {
            "success": False,
            "status": "same_turn_rejected",
            "error": "Booking proposal cannot be confirmed in the same customer turn it was created.",
        }

    now_utc = tenant_now(tenant_id, db)
    if _ensure_utc(proposal.expires_at) <= now_utc:
        proposal.status = "expired"
        proposal.updated_at = now_utc
        db.add(
            SmsConversationEvent(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                type="booking_proposal_expired",
                meta={"proposal_id": proposal.id},
            )
        )
        db.commit()
        return {
            "success": False,
            "status": "expired",
            "error": "Booking proposal has expired.",
        }

    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    conversation = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.id == conversation_id,
            SmsConversation.tenant_id == tenant_id,
            SmsConversation.provider_id == provider_id,
        )
        .first()
    )
    service_obj = (
        db.query(Service)
        .filter(
            Service.id == proposal.service_id,
            Service.tenant_id == tenant_id,
            Service.active.is_(True),
            Service.deleted_at.is_(None),
        )
        .first()
    )
    provider_obj = (
        db.query(Provider)
        .filter(
            Provider.id == proposal.provider_id,
            Provider.tenant_id == tenant_id,
            Provider.active.is_(True),
            Provider.deleted_at.is_(None),
        )
        .with_for_update()
        .first()
    )

    if not tenant or not conversation or not service_obj or not provider_obj:
        return {
            "success": False,
            "status": "invalid_context",
            "error": "Booking proposal references an inactive or missing tenant, conversation, service, or provider.",
        }

    # Re-check fail-closed policies before write
    if float(service_obj.deposit_amount or 0) > 0:
        return {
            "success": False,
            "requires_escalation": True,
            "escalation_reason": "deposit_required",
            "error": "This service requires a deposit and cannot be auto-booked via SMS.",
        }

    start_time_utc = _ensure_utc(proposal.start_time)
    end_time_utc = _ensure_utc(proposal.end_time)

    from ..sms.operational_settings_service import get_min_booking_notice_minutes

    min_notice = get_min_booking_notice_minutes(db, tenant_id)
    if min_notice > 0 and start_time_utc < now_utc + timedelta(minutes=min_notice):
        proposal.status = "expired"
        proposal.updated_at = now_utc
        db.commit()
        return {
            "success": False,
            "status": "expired",
            "error": f"Booking start time no longer satisfies the {min_notice}-minute minimum lead time.",
        }

    try:
        validate_booking_service_mode(
            service_mode=proposal.service_mode,
            service=service_obj,
            provider=provider_obj,
            tenant=tenant,
        )
    except ServiceModeValidationError as exc:
        return {"success": False, "status": "invalid_mode", "error": str(exc)}

    # Resolve or create tenant-scoped Client
    try:
        client_obj = _lookup_existing_client(db, tenant_id=tenant_id, conversation=conversation,
                                             proposal_client_id=proposal.client_id)
    except SmsClientIdentityNeedsReview:
        return {"success": False, "requires_escalation": True, "escalation_reason": "client_identity_ambiguous",
                "error": "Client identity needs staff review before booking."}
    if not client_obj:
        client_obj = Client(
            tenant_id=tenant_id,
            # The appointment name is recorded on the booking, never this identity.
            name=None,
            phone=normalize_sms_destination(conversation.customer_address),
            active=True,
            management_approval_required=False,
        )
        db.add(client_obj)
        db.flush()

    if client_obj.management_approval_required:
        return {
            "success": False,
            "requires_escalation": True,
            "escalation_reason": "management_approval_required",
            "error": "Client requires management approval before booking.",
        }

    location_obj = None
    if proposal.location_id is not None:
        location_obj = (
            db.query(Location)
            .filter(Location.id == proposal.location_id, Location.tenant_id == tenant_id)
            .first()
        )

    idempotency_key = f"sms-proposal:{tenant_id}:{conversation_id}:{proposal.id}"
    existing_by_idem = (
        db.query(Booking)
        .filter(
            Booking.tenant_id == tenant_id,
            Booking.idempotency_key == idempotency_key,
        )
        .first()
    )
    if existing_by_idem:
        proposal.status = "confirmed"
        proposal.booking_id = existing_by_idem.id
        proposal.client_id = existing_by_idem.client_id
        proposal.confirmed_turn_ref = str(current_turn_ref).strip()
        proposal.updated_at = now_utc
        if conversation.client_id is None:
            conversation.client_id = existing_by_idem.client_id
        db.commit()
        return {
            "success": True,
            "idempotent_replay": True,
            "status": "confirmed",
            "proposal_id": proposal.id,
            "booking_id": existing_by_idem.id,
            "booking": existing_by_idem,
        }

    # Re-verify conflicts under Provider row lock
    conflict_reason = _check_slot_conflicts(
        db,
        tenant_id=tenant_id,
        provider_obj=provider_obj,
        service_obj=service_obj,
        start_time=start_time_utc,
        end_time=end_time_utc,
        location_obj=location_obj,
        idempotency_key=idempotency_key,
        service_mode=proposal.service_mode or "in_call",
    )
    if conflict_reason:
        proposal.status = "conflict"
        proposal.updated_at = now_utc
        db.add(
            SmsConversationEvent(
                tenant_id=tenant_id,
                conversation_id=conversation_id,
                type="booking_proposal_conflict",
                meta={"proposal_id": proposal.id},
            )
        )
        db.commit()
        return {
            "success": False,
            "status": "conflict",
            "error": conflict_reason,
        }

    try:
        booking = BookingCommandService.create_booking(
            db,
            tenant_id=tenant_id,
            client_id=client_obj.id,
            provider_id=provider_obj.id,
            service_id=service_obj.id,
            start_time=start_time_utc,
            end_time=end_time_utc,
            location_id=location_obj.id if location_obj else None,
            client_name=proposal.client_name,
            notes=proposal.notes,
            idempotency_key=idempotency_key,
            status=BookingStatus.CONFIRMED,
            service_mode=proposal.service_mode or "in_call",
            service_address=proposal.service_address,
            source="sms_conversational",
        )

        proposal.status = "confirmed"
        proposal.booking_id = booking.id
        proposal.client_id = client_obj.id
        proposal.confirmed_turn_ref = str(current_turn_ref).strip()
        proposal.updated_at = now_utc

        if conversation.client_id is None:
            conversation.client_id = client_obj.id

        db.add(
            SmsConversationEvent(
                tenant_id=tenant_id,
                conversation_id=conversation.id,
                type="booking_confirmed_via_sms",
                meta={
                    "proposal_id": proposal.id,
                    "booking_id": booking.id,
                    "service_id": service_obj.id,
                    "provider_id": provider_obj.id,
                },
            )
        )
        from ..sms.booking_notification_service import enqueue_booking_confirmation_sms

        confirmation_sms_result = enqueue_booking_confirmation_sms(
            db, booking, commit=False, raise_on_error=True
        )
        db.commit()
    except BookingConflictError:
        db.rollback()
        locked_prop = (
            db.query(SmsBookingProposal)
            .filter(
                SmsBookingProposal.id == proposal_id,
                SmsBookingProposal.tenant_id == tenant_id,
            )
            .first()
        )
        if locked_prop:
            locked_prop.status = "conflict"
            locked_prop.updated_at = tenant_now(tenant_id, db)
            db.add(
                SmsConversationEvent(
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    type="booking_proposal_conflict",
                    meta={"proposal_id": locked_prop.id},
                )
            )
            db.commit()
        return {
            "success": False,
            "status": "conflict",
            "error": "The proposed time slot has just been booked. Please choose another available time.",
        }
    except BookingCommandError as exc:
        db.rollback()
        return {
            "success": False,
            "status": "error",
            "error": str(exc),
        }
    except IntegrityError as exc:
        db.rollback()
        existing_after = (
            db.query(Booking)
            .filter(
                Booking.tenant_id == tenant_id,
                Booking.idempotency_key == idempotency_key,
            )
            .first()
        )
        if existing_after:
            return {
                "success": True,
                "idempotent_replay": True,
                "status": "confirmed",
                "proposal_id": proposal_id,
                "booking_id": existing_after.id,
                "booking": existing_after,
            }

        is_slot_conflict = slot_allocation_service.is_slot_allocation_conflict(exc) or (
            "uq_active_bookings" in str(exc).lower()
        )
        if is_slot_conflict:
            locked_prop = (
                db.query(SmsBookingProposal)
                .filter(
                    SmsBookingProposal.id == proposal_id,
                    SmsBookingProposal.tenant_id == tenant_id,
                )
                .first()
            )
            if locked_prop:
                locked_prop.status = "conflict"
                locked_prop.updated_at = tenant_now(tenant_id, db)
                db.add(
                    SmsConversationEvent(
                        tenant_id=tenant_id,
                        conversation_id=conversation_id,
                        type="booking_proposal_conflict",
                        meta={"proposal_id": locked_prop.id},
                    )
                )
                db.commit()
            return {
                "success": False,
                "status": "conflict",
                "error": "The proposed time slot has just been booked. Please choose another available time.",
            }
        raise
    except Exception:
        db.rollback()
        raise

    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(
        tenant_id,
        "new_booking",
        {
            "booking_id": booking.id,
            "title": "New SMS Booking Confirmed",
            "bodyLines": [f"Booking #{booking.id} was confirmed via SMS."],
            "deepLinkPath": "/admin/calendar",
        },
    )
    arrival_event_broker.publish_tenant_event(
        tenant_id,
        "calendar_refresh",
        {"booking_id": booking.id},
    )
    from ..calendar.google_calendar_service import safe_sync_booking_to_google_calendar

    safe_sync_booking_to_google_calendar(db, booking, action="upsert")
    return {
        "success": True,
        "idempotent_replay": False,
        "status": "confirmed",
        "proposal_id": proposal.id,
        "booking_id": booking.id,
        "booking": booking,
        "service_name": service_obj.name,
        "provider_name": provider_obj.name,
        "tenant_timezone": tenant.timezone,
        "start_time": start_time_utc,
        "end_time": end_time_utc,
        "confirmation_sms_enqueued": bool(confirmation_sms_result.get("enqueued")),
        "confirmation_sms_result": confirmation_sms_result,
    }


def reject_sms_booking_proposal(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    conversation_id: int,
    proposal_id: int,
) -> Dict[str, Any]:
    """Mark an active ``SmsBookingProposal`` as ``rejected``."""
    proposal = (
        db.query(SmsBookingProposal)
        .filter(
            SmsBookingProposal.id == proposal_id,
            SmsBookingProposal.tenant_id == tenant_id,
            SmsBookingProposal.provider_id == provider_id,
            SmsBookingProposal.conversation_id == conversation_id,
        )
        .with_for_update()
        .first()
    )
    if not proposal:
        return {"success": False, "status": "not_found", "error": "Booking proposal not found."}

    proposal.status = "rejected"
    proposal.updated_at = tenant_now(tenant_id, db)
    db.add(
        SmsConversationEvent(
            tenant_id=tenant_id,
            conversation_id=conversation_id,
            type="booking_proposal_rejected",
            meta={"proposal_id": proposal.id},
        )
    )
    db.commit()
    return {
        "success": True,
        "status": "rejected",
        "proposal_id": proposal.id,
    }


def format_confirmed_booking_sms(confirm_result: Dict[str, Any]) -> str:
    """Build a concise customer confirmation SMS for a confirmed booking."""
    booking_id = confirm_result.get("booking_id")
    service_name = confirm_result.get("service_name") or "your appointment"
    provider_name = confirm_result.get("provider_name")
    start_time = confirm_result.get("start_time")
    tz_name = confirm_result.get("tenant_timezone") or "UTC"

    when_str = ""
    if isinstance(start_time, datetime):
        try:
            tz = _resolve_tenant_timezone(tz_name)
            local_dt = _ensure_utc(start_time).astimezone(tz)
            when_str = local_dt.strftime("%a %d %b at %I:%M %p").replace(" 0", " ")
        except ValueError:
            when_str = _ensure_utc(start_time).isoformat()

    parts = [f"Your booking for {service_name}"]
    if provider_name:
        parts.append(f"with {provider_name}")
    if when_str:
        parts.append(f"on {when_str}")
    parts.append(f"is confirmed (Ref #{booking_id}).")
    return " ".join(parts)
