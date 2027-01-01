"""Native Autonomous Late-Client Appointment Monitor & Atomic Reschedule Service (Port 3).

Provides 1-for-1 behavioral parity with the legacy ``assistant-ui`` Late-Client Appointment
Monitor, natively owned, tenant/provider-scoped, and persisted inside FastAPI Bookings:

- ``process_appointment_workflow_tick``: async 15s-throttled monitoring tick with per-tenant
  ``appointment_workflow_enabled`` opt-in, ``[grace_minutes, no_show_threshold + 5]`` discovery
  window (Stage 1 ``-15m`` duplicate reminder removed), Arrival v2 cross-suppression, 45s atomic
  SQL lease committed BEFORE awaiting OpenAI, pre-outreach ETA scan (``[start - 45m, now]``),
  no-show escalation (``resolved_no_show`` + 1-tap buttons, NEVER auto-cancels), repeat
  follow-up cadence up to ``max_followups``, and fail-closed first-person sole-operator SMS
  drafting via ``httpx.AsyncClient(timeout=20.0)``.
- ``handle_client_workflow_reply``: async inbound SMS classifier (OpenAI structured JSON,
  fail-closed, zero regex fallback) handling ``running_late | accept_alternative | cancel |
  arrived | unclear``, autonomous reschedule with ``in_call``-only buffer override, active
  ``SmsArrivalSession`` timer reset, ``/a/{code}`` confirmation SMS, ``_find_alternative_slots``
  conflict negotiation, and 1-tap operator escalations.
- ``reschedule_booking_atomically``: savepoint-guarded operational reschedule preserving
  ``BookingStatus.CONFIRMED``, provider row lock, ``BlockedTime`` validation, ``in_call``-only
  ``ignore_buffers`` override, resource re-allocation, itinerary recalculation, arrival timer
  reset, ``OutboxEvent("booking.rescheduled")``, and ``calendar_refresh`` SSE emission.
- ``execute_user_case_action``: 1-tap operator actions including full ``cancel_booking`` parity
  (provider lock, ``is_valid_transition``, release allocations & resources, recalculate itinerary,
  ``OutboxEvent("booking.cancelled")``, close active ``SmsArrivalSession`` & revoke ``ShortLink``s,
  resolve case, ``calendar_refresh``).
- ``handle_user_enquiry_message`` / ``acknowledge_assistant_alerts`` / ``resolve_case_on_arrival``.

Fail-closed & privacy invariants:
- ZERO mocks, ZERO static/regex fallbacks when OpenAI fails or is unconfigured.
- NEVER auto-cancels a booking.
- Phone numbers are scrubbed via ``redact_phone_numbers`` in ``AppointmentAssistantMessage.text``,
  ``context_json``, and SSE payloads; ``AppointmentWorkflowEvent.meta`` is strictly PII-free.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import math
import os
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid

from fastapi import HTTPException
import httpx
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError, DBAPIError
from sqlalchemy.orm import Session, selectinload

from ...core.config import settings
from ...core.state_machine import BookingStatus, is_valid_transition
from ...models.appointment_workflow import (
    AppointmentAssistantMessage,
    AppointmentWorkflowCase,
    AppointmentWorkflowEvent,
)
from ...models.booking import Booking
from ...models.booking_slot_allocation import BookingSlotAllocation
from ...models.client import Client
from ...models.operational_settings import TenantOperationalSettings
from ...models.provider import Provider
from ...models.schedule import BlockedTime, ProviderSpecialDay, ProviderWorkDay
from ...models.short_link import ShortLink
from ...models.sms_account import SmsAccount
from ...models.sms_arrival import SmsArrivalMessage, SmsArrivalSession
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.tenant import Tenant
from .. import resource_service, scheduling_service
from .booking_command_service import (
    BookingCommandError,
    BookingCommandService,
    BookingNotFoundError,
    BookingPermissionError,
    BookingValidationError,
)
from ..scheduling_utils import resolve_effective_buffers, resolve_tenant_timezone
from ..outbox_service import create_outbox_event
from ..sms.arrival_event_broker import arrival_event_broker
from ..sms.operational_settings_service import (
    get_or_create_operational_settings,
    redact_phone_numbers,
    sanitize_mobile_payload,
)
from ..sms.outbound_service import enqueue_outbound_message_transactional
from . import slot_allocation_service
from .association_guard import try_arrival_decision_guard
from .itinerary_service import recalculate_provider_itinerary
from .operational_window import normalize_to_utc

logger = logging.getLogger(__name__)

# OpenAI configuration (matches arrival_concierge_service.py)
OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_WORKFLOW_MODEL = "gpt-4o-mini"
OPENAI_TIMEOUT_SECONDS = 20.0

# Lease & operational constants
LEASE_DURATION_SECONDS = 45
PRE_OUTREACH_ETA_LOOKBACK_MINUTES = 45
ETA_OVERDUE_GRACE_MINUTES = 10
DISCOVERY_NO_SHOW_BUFFER_MINUTES = 5
OVERRUN_LOOKAHEAD_MINUTES = 30
MAX_OVERRUN_SHIFT_MINUTES = 30

TERMINAL_BOOKING_STATUSES = {
    BookingStatus.CANCELLED,
    BookingStatus.COMPLETED,
    BookingStatus.NO_SHOW,
}

TERMINAL_WORKFLOW_STATES = frozenset(
    {
        "resolved",
        "resolved_arrived",
        "resolved_no_show",
    }
)

ACTIVE_APPOINTMENT_WORKFLOW_STATES = frozenset(
    {
        # Port 3 canonical active states
        "monitoring",
        "awaiting_client_reply",
        "negotiating",
        "awaiting_user_decision",
        "eta_received",
        "failed",
        # Legacy active states preserved for backward compatibility
        "check_in_sent",
        "confirmed_on_time",
        "running_late",
        "late_nudge_sent",
        "reschedule_requested",
        "escalated",
    }
)

_HUMAN_TAKEOVER_CONVERSATION_STATES = frozenset({"taken-over", "human_takeover", "needs-review"})
_ALLOWED_REPLY_INTENTS = frozenset(
    {
        "running_late",
        "accept_alternative",
        "accept_delay",
        "decline_delay",
        "cancel",
        "arrived",
        "unclear",
    }
)
_OVERRUN_WORKFLOW_KIND = "provider_overrun_delay"
_OVERRUN_DISCRETION_FORBIDDEN_PATTERNS = (
    re.compile(
        r"\b(?:other|another|previous|prior|current|last|earlier)\s+"
        r"(?:client|customer|guest|appointment|booking|person|someone|session)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:finishing\s+up|running\s+(?:late|over)|tied\s+up|busy)\s+with\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bwith\s+(?:someone|a\s+client|another)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\bclient\s+(?:ran|running)\s+over\b",
        re.IGNORECASE,
    ),
)


def _assert_discreet_overrun_copy(text: str) -> None:
    """Fail closed if a drafted overrun SMS discloses another client or appointment."""
    for pattern in _OVERRUN_DISCRETION_FORBIDDEN_PATTERNS:
        if pattern.search(text or ""):
            raise AppointmentWorkflowAIError("Draft violated discretion policy.")


def _is_overrun_delay_case(case: Optional[AppointmentWorkflowCase]) -> bool:
    if case is None:
        return False
    return (case.context_json or {}).get("workflow_kind") == _OVERRUN_WORKFLOW_KIND


def _format_local_time_label(dt: datetime, tenant: Optional[Tenant]) -> str:
    """Format a UTC datetime in the tenant's local timezone (e.g. '2:15 PM AEST')."""
    tz = resolve_tenant_timezone(tenant)
    local_dt = normalize_to_utc(dt).astimezone(tz)
    clock = local_dt.strftime("%I:%M %p").lstrip("0")
    tz_abbr = (local_dt.tzname() or "").strip()
    return f"{clock} {tz_abbr}".strip()


def _mirror_workflow_sms_to_arrival_chat(
    db: Session,
    *,
    arrival: SmsArrivalSession,
    tenant_id: int,
    body: str,
    now_utc: datetime,
) -> SmsArrivalMessage:
    """Mirror an operational workflow SMS into an active arrival session chat & clear busy-wait timer."""
    arrival_msg = SmsArrivalMessage(
        arrival_session_id=arrival.id,
        tenant_id=tenant_id,
        sender_type="system",
        body=body,
        created_at=now_utc,
    )
    db.add(arrival_msg)
    arrival.deferred_wait_msg_due_at = None
    arrival.last_activity_at = now_utc
    db.flush()

    arrival_event_broker.publish_session_event(
        arrival.id,
        "arrival_message",
        {
            "id": arrival_msg.id,
            "sender_type": arrival_msg.sender_type,
            "body": arrival_msg.body,
            "created_at": arrival_msg.created_at.isoformat(),
        },
    )
    _publish_workflow_tenant_event(
        db,
        tenant_id,
        "arrival_message",
        {
            "arrival_session_id": arrival.id,
            "booking_id": arrival.booking_id,
            "message_id": arrival_msg.id,
            "sender_type": arrival_msg.sender_type,
        },
    )
    return arrival_msg


class AppointmentWorkflowError(Exception):
    """Base error for appointment workflow operations."""


class AppointmentWorkflowNotFoundError(AppointmentWorkflowError):
    """Raised when a target booking or workflow case cannot be found in tenant/provider scope."""


class AppointmentWorkflowConflictError(AppointmentWorkflowError):
    """Raised on slot conflict, blocked time overlap, or invalid booking/case state."""


class AppointmentWorkflowValidationError(AppointmentWorkflowError):
    """Raised on invalid input parameters."""


class AppointmentWorkflowDeliveryError(AppointmentWorkflowError):
    """Raised when an operational SMS cannot be delivered (fail-closed)."""

    def __init__(self, message: str, reason_code: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


class AppointmentWorkflowAIError(AppointmentWorkflowError):
    """Raised when OpenAI drafting, classification, or assistant chat fails (fail-closed)."""


@dataclass
class WorkflowCheckSummary:
    checked_bookings: int = 0
    cases_created: int = 0
    check_ins_sent: int = 0
    late_nudges_sent: int = 0
    escalated: int = 0
    auto_resolved: int = 0


def _utcnow() -> datetime:
    from ...core.clock import tenant_now

    return tenant_now()


def _ceil_15m(dt: datetime) -> datetime:
    """Round a UTC datetime up to the next 15-minute boundary."""
    utc = normalize_to_utc(dt).replace(second=0, microsecond=0)
    remainder = utc.minute % 15
    if remainder == 0 and dt.second == 0 and dt.microsecond == 0:
        return utc
    delta = 15 - remainder if remainder != 0 else 15
    return utc + timedelta(minutes=delta)


def _resolve_openai_api_key() -> str:
    api_key = (getattr(settings, "OPENAI_API_KEY", None) or "").strip()
    if not api_key:
        api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        raise AppointmentWorkflowAIError(
            "OpenAI API key is not configured for Appointment Workflow."
        )
    return api_key


def _resolve_workflow_model() -> str:
    configured = (getattr(settings, "BUSINESS_ASSISTANT_TEXT_MODEL", None) or "").strip()
    if not configured:
        return DEFAULT_WORKFLOW_MODEL
    from ..business_assistant.runtime import BusinessAssistantTextRuntime

    return (
        BusinessAssistantTextRuntime._resolve_chat_model(configured)
        or DEFAULT_WORKFLOW_MODEL
    )


async def _call_openai_chat(
    messages: List[Dict[str, str]],
    *,
    response_format: Optional[Dict[str, Any]] = None,
    max_tokens: int = 260,
    temperature: float = 0.2,
) -> str:
    """Execute an async OpenAI chat completion call outside DB locks. Fails closed on any error."""
    api_key = _resolve_openai_api_key()
    model = _resolve_workflow_model()

    body: Dict[str, Any] = {
        "model": model,
        "messages": messages,
    }
    if model.lower().startswith(("gpt-5", "o1", "o3", "o4")):
        body["max_completion_tokens"] = max_tokens
    else:
        body["temperature"] = temperature
        body["max_tokens"] = max_tokens
    if response_format is not None:
        body["response_format"] = response_format

    try:
        async with httpx.AsyncClient(timeout=OPENAI_TIMEOUT_SECONDS) as client:
            resp = await client.post(
                OPENAI_CHAT_COMPLETIONS_URL,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, httpx.HTTPStatusError):
            logger.error(
                "Appointment workflow OpenAI request failed: model=%s status_code=%s error_type=%s",
                model,
                exc.response.status_code,
                type(exc).__name__,
            )
        else:
            logger.error(
                "Appointment workflow OpenAI request failed: model=%s error_type=%s",
                model,
                type(exc).__name__,
            )
        raise AppointmentWorkflowAIError(
            f"OpenAI request failed ({type(exc).__name__})."
        ) from None

    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices or not isinstance(choices, list):
        raise AppointmentWorkflowAIError("OpenAI returned an empty choices list.")
    msg = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = (msg.get("content") or "").strip() if isinstance(msg, dict) else ""
    if not content:
        raise AppointmentWorkflowAIError("OpenAI returned empty content.")
    return content


async def _draft_first_person_sms(
    *,
    scenario: str,
    provider_name: str,
    business_name: str,
    client_first_name: Optional[str],
    service_name: str,
    appointment_time_label: str,
    minutes_late: Optional[int] = None,
    delay_minutes: Optional[int] = None,
    followup_number: int = 1,
    new_time_label: Optional[str] = None,
    arrival_link: Optional[str] = None,
    alternative_slots: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """Draft a concise, natural first-person sole-operator SMS via OpenAI. Fails closed on error."""
    system_prompt = (
        f"You are {provider_name} at {business_name}, a sole operator texting your client directly "
        "in first person ('I', 'me', 'my'). NEVER say 'we', 'our team', 'our staff', or 'reception'. "
        "Write a single short, warm, clear SMS (1-2 sentences, under 280 characters). "
        "Do NOT wrap in quotation marks. Do NOT include phone numbers or invented addresses."
    )

    guest_ref = f"Client first name: {client_first_name}." if client_first_name else "Client name: unknown."
    if scenario == "late_check_in":
        user_prompt = (
            f"{guest_ref} Service: {service_name}. Scheduled start: {appointment_time_label}. "
            f"They are about {minutes_late or 5} minutes past start time and haven't arrived yet. "
            "Check in politely, ask if they're on their way and what their ETA is, or if they need to adjust the time."
        )
    elif scenario == "late_followup":
        user_prompt = (
            f"{guest_ref} Service: {service_name}. Scheduled start: {appointment_time_label}. "
            f"This is follow-up #{followup_number}; they are about {minutes_late or 15} minutes past start time "
            "with no reply yet. Gently ask if they can still make it or need to reschedule."
        )
    elif scenario == "reschedule_confirmation":
        link_clause = (
            f" Include this exact arrival check-in link so they can tap it when they arrive: {arrival_link}"
            if arrival_link
            else ""
        )
        user_prompt = (
            f"{guest_ref} Service: {service_name}. I have moved their appointment to {new_time_label}. "
            f"Confirm the updated time warmly.{link_clause}"
        )
    elif scenario == "offer_alternatives":
        slot_labels = ", ".join(
            f"({idx + 1}) {s.get('label', s.get('start_time', ''))}"
            for idx, s in enumerate(alternative_slots or [])
        )
        user_prompt = (
            f"{guest_ref} Service: {service_name}. Their requested late arrival time conflicts with my schedule. "
            f"Offer these available times today and ask which one works best: {slot_labels}."
        )
    elif scenario == "overrun_delay_proposal":
        delay_mins = max(1, int(delay_minutes or 15))
        user_prompt = (
            f"{guest_ref} Service: {service_name}. Original appointment time: {appointment_time_label}. "
            f"I am running about {delay_mins} minutes behind getting ready and would like to push their "
            f"appointment back to {new_time_label}. "
            "Apologise warmly with a natural personal reason like running a little behind getting ready "
            "or losing track of time getting ready, and ask if the new time works for them. "
            "CRITICAL DISCRETION RULE: NEVER mention another client, another appointment, a previous booking, "
            "being with someone, or a schedule conflict with anyone else."
        )
    elif scenario == "overrun_offer_alternatives":
        slot_labels = ", ".join(
            f"({idx + 1}) {s.get('label', s.get('start_time', ''))}"
            for idx, s in enumerate(alternative_slots or [])
        )
        user_prompt = (
            f"{guest_ref} Service: {service_name}. Original appointment time: {appointment_time_label}. "
            "I got held up getting ready and need to adjust their appointment time today. "
            f"Apologise warmly with a natural personal reason (e.g. running behind getting ready) and offer "
            f"these available times today, asking which one works best: {slot_labels}. "
            "CRITICAL DISCRETION RULE: NEVER mention another client, another appointment, a previous booking, "
            "being with someone, or a schedule conflict with anyone else."
        )
    else:
        raise AppointmentWorkflowAIError(f"Unsupported SMS drafting scenario '{scenario}'.")

    raw = await _call_openai_chat(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        max_tokens=160,
        temperature=0.3,
    )
    cleaned = raw.strip().strip('"').strip("'").strip()
    if not cleaned:
        raise AppointmentWorkflowAIError("Drafted SMS content was empty.")
    if scenario in ("overrun_delay_proposal", "overrun_offer_alternatives"):
        _assert_discreet_overrun_copy(cleaned)
    if arrival_link and scenario == "reschedule_confirmation" and arrival_link not in cleaned:
        cleaned = f"{cleaned} {arrival_link}".strip()
    return cleaned


async def _classify_client_reply(
    *,
    client_message: str,
    booking_start_iso: str,
    now_iso: str,
    offered_slots: Optional[List[Dict[str, Any]]] = None,
    proposed_start_iso: Optional[str] = None,
    workflow_kind: Optional[str] = None,
) -> Dict[str, Any]:
    """Classify an inbound client SMS into a strict JSON intent structure via OpenAI.

    Fails closed on any network, JSON, or schema error — zero regex fallback.
    """
    slots_desc = json.dumps(offered_slots or [])
    system_prompt = (
        "You are a strict JSON classifier for an appointment workflow. "
        "Return ONLY a JSON object with keys: "
        '"intent" (one of "running_late", "accept_alternative", "accept_delay", "decline_delay", "cancel", "arrived", "unclear"), '
        '"eta_minutes" (integer 1..240 or null), '
        '"requested_time_iso" (ISO-8601 UTC string or null), '
        '"chosen_slot_index" (0-based integer index into offered_slots or null), '
        '"summary" (brief 1-sentence operator summary with NO phone numbers). '
        'Use "accept_delay" when workflow_kind is "provider_overrun_delay" and the client agrees to the proposed delayed time. '
        'Use "decline_delay" when workflow_kind is "provider_overrun_delay" and the client cannot make the proposed delayed time without explicitly cancelling.'
    )
    extra_lines: List[str] = []
    if workflow_kind:
        extra_lines.append(f"Workflow kind: {workflow_kind}")
    if proposed_start_iso:
        extra_lines.append(f"Proposed delayed start UTC: {proposed_start_iso}")
    extra_block = ("\n".join(extra_lines) + "\n") if extra_lines else ""
    user_prompt = (
        f"Current UTC time: {now_iso}\n"
        f"Scheduled appointment start UTC: {booking_start_iso}\n"
        f"{extra_block}"
        f"Previously offered alternative slots: {slots_desc}\n"
        f"Client SMS reply: {redact_phone_numbers(client_message)}"
    )

    raw = await _call_openai_chat(
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        response_format={"type": "json_object"},
        max_tokens=220,
        temperature=0.0,
    )

    try:
        parsed = json.loads(raw)
    except ValueError:
        raise AppointmentWorkflowAIError("Classifier returned invalid JSON.") from None

    if not isinstance(parsed, dict):
        raise AppointmentWorkflowAIError("Classifier JSON payload is not an object.")

    intent = str(parsed.get("intent") or "").strip().lower()
    if intent not in _ALLOWED_REPLY_INTENTS:
        raise AppointmentWorkflowAIError(f"Classifier returned invalid intent '{intent}'.")

    eta_raw = parsed.get("eta_minutes")
    eta_minutes: Optional[int] = None
    if eta_raw is not None and not isinstance(eta_raw, bool):
        try:
            eta_int = int(eta_raw)
            if 1 <= eta_int <= 240:
                eta_minutes = eta_int
        except (TypeError, ValueError):
            eta_minutes = None

    slot_idx_raw = parsed.get("chosen_slot_index")
    chosen_slot_index: Optional[int] = None
    if slot_idx_raw is not None and not isinstance(slot_idx_raw, bool):
        try:
            chosen_slot_index = int(slot_idx_raw)
        except (TypeError, ValueError):
            chosen_slot_index = None

    requested_time_iso = parsed.get("requested_time_iso")
    if requested_time_iso is not None:
        requested_time_iso = str(requested_time_iso).strip() or None

    summary = redact_phone_numbers(str(parsed.get("summary") or "").strip())
    return {
        "intent": intent,
        "eta_minutes": eta_minutes,
        "requested_time_iso": requested_time_iso,
        "chosen_slot_index": chosen_slot_index,
        "summary": summary,
    }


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
    """Insert a strictly PII-free audit event idempotently using a savepoint."""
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



class WorkflowReplyGuardUnavailable(Exception):
    """A reply could not be safely bound to an appointment in this transaction."""


def _workflow_guard_active(db: Session) -> bool:
    tx = db.get_transaction()
    return tx is not None and db.info.get("workflow_reply_guard_tx") is tx


def _publish_workflow_tenant_event(db: Session, tenant_id: int, event_type: str, payload: dict) -> None:
    if _workflow_guard_active(db):
        from ..sms.transactional_stream import transactional_stream_events
        with transactional_stream_events(db, tenant_id):
            arrival_event_broker.publish_tenant_event(tenant_id, event_type, payload)
    else:
        arrival_event_broker.publish_tenant_event(tenant_id, event_type, payload)


def _lock_workflow_reply_guard(db: Session, *, tenant_id: int, client_id: int,
                               conversation_id: int, provider_id: int,
                               sms_account_id: int, message_id: int) -> SmsConversation:
    """Lock one client scope without waiting through a conflicting row writer."""
    if not try_arrival_decision_guard(db, tenant_id=tenant_id, client_id=client_id):
        raise WorkflowReplyGuardUnavailable("scope unavailable")
    current = (db.query(SmsConversation).populate_existing()
        .filter(SmsConversation.id == conversation_id, SmsConversation.tenant_id == tenant_id)
        .with_for_update(nowait=True).first())
    if (current is None or current.client_id != client_id or current.provider_id != provider_id
            or current.sms_account_id != sms_account_id or current.deleted_at is not None):
        raise WorkflowReplyGuardUnavailable("conversation changed")
    from ..sms.transports.base import normalize_sms_destination
    client = (db.query(Client).populate_existing().filter(Client.id == client_id,
        Client.tenant_id == tenant_id).with_for_update(nowait=True).first())
    account = (db.query(SmsAccount).populate_existing().filter(SmsAccount.id == sms_account_id,
        SmsAccount.tenant_id == tenant_id).with_for_update(nowait=True).first())
    address = normalize_sms_destination(current.customer_address or "")
    if (client is None or not client.active or account is None or not account.is_enabled
            or account.provider_id != provider_id or address is None
            or normalize_sms_destination(client.phone or "") != address):
        raise WorkflowReplyGuardUnavailable("sender identity changed")
    if _workflow_review_exists(db, tenant_id=tenant_id, conversation_id=conversation_id, message_id=message_id):
        raise WorkflowReplyGuardUnavailable("reply already requires review")
    db.info["workflow_reply_guard_tx"] = db.get_transaction()
    return current


def _workflow_booking_is_unique(db: Session, *, conversation: SmsConversation, booking: Booking, now_utc: datetime) -> bool:
    """A reply is unambiguous only if one active booking falls on either relevant local date."""
    from datetime import time
    tenant = db.query(Tenant).filter(Tenant.id == conversation.tenant_id).first()
    tz = resolve_tenant_timezone(tenant)
    days = {normalize_to_utc(now_utc).astimezone(tz).date(),
            normalize_to_utc(booking.start_time).astimezone(tz).date()}
    windows = [(datetime.combine(day, time.min, tzinfo=tz).astimezone(timezone.utc),
                datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz).astimezone(timezone.utc))
               for day in days]
    rows = (db.query(Booking.id).filter(Booking.tenant_id == conversation.tenant_id,
        Booking.client_id == conversation.client_id, Booking.provider_id == conversation.provider_id,
        Booking.status.notin_(TERMINAL_BOOKING_STATUSES),
        or_(*[(Booking.start_time >= start) & (Booking.start_time < end) for start,end in windows]))
        .limit(2).all())
    return len(rows) == 1 and rows[0][0] == booking.id


def _mentions_other_appointment(
    db: Session,
    *,
    body: str,
    booking: Booking,
    case: Optional[AppointmentWorkflowCase] = None,
) -> bool:
    """Do not treat an explicitly different person or appointment as this case."""
    normalized = (body or "").replace("’", "'").casefold()
    if re.search(r"\b(?:another|other)\s+(?:client|customer|person)|\bsomeone\s+else(?:'s)?\b|\bmy\s+(?:friend|partner|wife|husband|son|daughter)\b|\b[a-z]+'s\s+(?:\d[^,.;!?]*)?(?:appointment|booking)\b", normalized):
        return True
    if re.search(r"\b(?:appointment|booking)\b", normalized) and re.search(
            r"\b(?:tomorrow|yesterday|next\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)|\d{1,2}/\d{1,2})\b", normalized):
        return True
    clock = r"(?P<clock>(?:0?[1-9]|1[0-2])(?::[0-5]\d)?\s*(?:am|pm)|(?:[01]?\d|2[0-3]):[0-5]\d)"
    patterns = [rf"\b{clock}\s+(?:appointment|booking)\b",
                rf"\b(?:appointment|booking)\s+(?:at|for)\s+{clock}\b"]
    tenant = db.query(Tenant).filter(Tenant.id == booking.tenant_id).first()
    tenant_tz = resolve_tenant_timezone(tenant)
    local_start = normalize_to_utc(booking.start_time).astimezone(tenant_tz)
    allowed_clocks = {(local_start.hour, local_start.minute)}
    if case is not None:
        if case.proposed_start_time is not None:
            local_proposed = normalize_to_utc(case.proposed_start_time).astimezone(tenant_tz)
            allowed_clocks.add((local_proposed.hour, local_proposed.minute))
        for slot in (case.offered_slots_json or []):
            raw_slot_start = slot.get("start_time") if isinstance(slot, dict) else None
            if not raw_slot_start:
                continue
            try:
                slot_dt = (
                    datetime.fromisoformat(str(raw_slot_start).replace("Z", "+00:00"))
                    if isinstance(raw_slot_start, str)
                    else raw_slot_start
                )
                local_slot = normalize_to_utc(slot_dt).astimezone(tenant_tz)
                allowed_clocks.add((local_slot.hour, local_slot.minute))
            except (TypeError, ValueError):
                continue
    for pattern in patterns:
        for match in re.finditer(pattern, normalized):
            raw = re.sub(r"\s+", "", match.group("clock"))
            suffix = raw[-2:] if raw[-2:] in {"am", "pm"} else ""
            clock_part = raw[:-2] if suffix else raw
            hour, _, minute = clock_part.partition(":")
            hour, minute = int(hour), int(minute or "0")
            if suffix:
                hour = hour % 12 + (12 if suffix == "pm" else 0)
            if (hour, minute) not in allowed_clocks:
                return True
    return False


def _workflow_case_is_unique(db: Session, *, conversation: SmsConversation,
                             case_id: int, booking_id: int) -> bool:
    filters = [AppointmentWorkflowCase.conversation_id == conversation.id]
    filters.append((AppointmentWorkflowCase.client_id == conversation.client_id)
                   & (AppointmentWorkflowCase.provider_id == conversation.provider_id))
    rows = (db.query(AppointmentWorkflowCase.id, AppointmentWorkflowCase.booking_id)
        .filter(AppointmentWorkflowCase.tenant_id == conversation.tenant_id,
                AppointmentWorkflowCase.state.notin_(TERMINAL_WORKFLOW_STATES), or_(*filters))
        .limit(2).all())
    return len(rows) == 1 and rows[0] == (case_id, booking_id)


def _guarded_model_failure_case(db: Session, *, conversation: SmsConversation,
                                case_id: int, booking_id: int, now_utc: datetime,
                                expected_start: datetime, expected_end: datetime,
                                expected_offers: list, expected_state: str) -> Optional[AppointmentWorkflowCase]:
    """Avoid attributing a failed draft/classifier to stale or ambiguous state."""
    case = _reply_case_after_model_failure(db, case_id=case_id,
        conversation_id=conversation.id, booking_id=booking_id)
    if case is None:
        return None
    booking = (db.query(Booking).populate_existing().filter(
        Booking.id == booking_id, Booking.tenant_id == conversation.tenant_id)
        .with_for_update(nowait=True).first())
    if (booking is None or booking.status in TERMINAL_BOOKING_STATUSES
            or booking.client_id != conversation.client_id or booking.provider_id != conversation.provider_id
            or normalize_to_utc(booking.start_time) != normalize_to_utc(expected_start)
            or normalize_to_utc(booking.end_time) != normalize_to_utc(expected_end)
            or case.state != expected_state
            or list(case.offered_slots_json or []) != expected_offers
            or not _workflow_case_is_unique(db, conversation=conversation, case_id=case_id, booking_id=booking_id)
            or not _workflow_booking_is_unique(db, conversation=conversation, booking=booking, now_utc=now_utc)):
        raise WorkflowReplyGuardUnavailable("state changed during model request")
    return case


def _workflow_review_exists(db: Session, *, tenant_id: int, conversation_id: int, message_id: int) -> bool:
    from ...models.sms_outbox import SmsConversationEvent
    return db.query(SmsConversationEvent.id).filter(
        SmsConversationEvent.tenant_id == tenant_id, SmsConversationEvent.conversation_id == conversation_id,
        SmsConversationEvent.type == "workflow_reply_needs_review",
        SmsConversationEvent.meta["message_id"].as_integer() == message_id).first() is not None


def _queue_unbound_workflow_review(db: Session, *, tenant_id: int, conversation_id: int,
                                   message_id: int, move_already_committed: bool = False,
                                   provider_id: Optional[int] = None) -> None:
    """A durable generic review alert; never attribute uncertain text to a booking."""
    from ...models.sms_outbox import SmsConversationEvent
    message = (db.query(SmsMessage).filter(SmsMessage.id == message_id, SmsMessage.tenant_id == tenant_id,
        SmsMessage.conversation_id == conversation_id, SmsMessage.direction == "inbound")
        .with_for_update(nowait=True).first())
    conversation = db.query(SmsConversation).filter(
        SmsConversation.id == conversation_id, SmsConversation.tenant_id == tenant_id).first()
    if (message is None or conversation is None) and not move_already_committed:
        return
    existing = None
    if conversation is not None:
        existing = db.query(SmsConversationEvent).filter(
            SmsConversationEvent.tenant_id == tenant_id, SmsConversationEvent.conversation_id == conversation_id,
            SmsConversationEvent.type == "workflow_reply_needs_review",
            SmsConversationEvent.meta["message_id"].as_integer() == message_id).first()
    if existing is not None and (not move_already_committed or (existing.meta or {}).get("move_already_committed")):
        return
    if existing is not None:
        existing.meta = {**(existing.meta or {}), "move_already_committed":True}
    elif conversation is not None:
        db.add(SmsConversationEvent(tenant_id=tenant_id, conversation_id=conversation_id,
            type="workflow_reply_needs_review", meta={"message_id":message_id,"requires_review":True,
                                                       "move_already_committed":move_already_committed}))
    from ..sms.transactional_stream import transactional_stream_events
    text = (f"A booking for conversation #{conversation_id} was rescheduled, but the reply could not be completed. Please review before contacting the client."
            if move_already_committed else
            f"Please review the SMS in conversation #{conversation_id} and select the appointment.")
    def emit():
        _post_assistant_message(db, tenant_id=tenant_id,
            provider_id=conversation.provider_id if conversation is not None else provider_id,
            sender="system", requires_alert=True, emit_sse=True,
            text=text,
            metadata={"conversation_id":conversation_id,"message_id":message_id})
    if _workflow_guard_active(db):
        emit()
    else:
        with transactional_stream_events(db, tenant_id):
            emit()
    db.flush()

def _post_assistant_message(
    db: Session,
    *,
    tenant_id: int,
    text: str,
    sender: str = "assistant",
    provider_id: Optional[int] = None,
    case_id: Optional[int] = None,
    booking_id: Optional[int] = None,
    metadata: Optional[Dict[str, Any]] = None,
    requires_alert: bool = False,
    emit_sse: bool = True,
    alert_title: Optional[str] = None,
    alert_severity: str = "normal",
) -> AppointmentAssistantMessage:
    """Persist a phone-scrubbed message in the Appointment Assistant thread and optionally emit SSE."""
    scrubbed_text = redact_phone_numbers(text)
    scrubbed_meta = sanitize_mobile_payload(metadata) if metadata is not None else None
    now_utc = _utcnow()

    msg = AppointmentAssistantMessage(
        tenant_id=tenant_id,
        provider_id=provider_id,
        case_id=case_id,
        booking_id=booking_id,
        sender=sender,
        text=scrubbed_text,
        metadata_json=scrubbed_meta,
        requires_alert=bool(requires_alert),
        alert_acked_at=None,
        created_at=now_utc,
    )
    db.add(msg)
    db.flush()

    if requires_alert and emit_sse:
        severity = "urgent" if alert_severity == "urgent" else "normal"
        behavior = "continuous_until_ack" if severity == "urgent" else "burst"
        target_alert_id = f"workflow:{case_id}" if case_id is not None else f"workflow:msg:{msg.id}"
        _publish_workflow_tenant_event(db,
            tenant_id,
            "appointment_workflow_alert",
            {
                "caseId": case_id,
                "bookingId": booking_id,
                "providerId": provider_id,
                "messageId": msg.id,
                "severity": severity,
                "behavior": behavior,
                "category": "appointment_workflow",
                "targetAlertId": target_alert_id,
                "alertId": target_alert_id,
                "deepLinkPath": "/admin/sms-assistant?tab=workflows",
                "ackEndpoint": (
                    f"/api/mobile/appointment-workflows/{case_id}/ack"
                    if case_id is not None
                    else "/api/mobile/appointment-workflows/alerts/ack"
                ),
                "title": redact_phone_numbers(
                    alert_title or "Appointment Assistant Needs Attention"
                ),
                "bodyLines": [scrubbed_text],
            },
        )
    return msg


def _acquire_case_lease(db: Session, case_id: int, now_utc: datetime) -> bool:
    """Atomically acquire a 45s lease on a workflow case and commit BEFORE awaiting OpenAI."""
    lease_expires = now_utc + timedelta(seconds=LEASE_DURATION_SECONDS)
    rows = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.id == case_id,
            or_(
                AppointmentWorkflowCase.lease_until.is_(None),
                AppointmentWorkflowCase.lease_until < now_utc,
            ),
        )
        .update({"lease_until": lease_expires}, synchronize_session=False)
    )
    db.commit()
    return rows > 0


def _clear_case_lease(db: Session, case: AppointmentWorkflowCase) -> None:
    case.lease_until = None


def _active_arrival_session(db: Session, booking_id: int) -> Optional[SmsArrivalSession]:
    return (
        db.query(SmsArrivalSession)
        .filter(
            SmsArrivalSession.booking_id == booking_id,
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
        )
        .order_by(SmsArrivalSession.id.desc())
        .first()
    )


def _get_active_arrival_link(
    db: Session,
    *,
    tenant_id: int,
    booking_id: int,
) -> Optional[str]:
    """Return the active ``/a/{code}`` arrival link (full URL if PUBLIC_BASE_URL is set) for a booking."""
    session = _active_arrival_session(db, booking_id)
    if session is None:
        return None
    short_link = (
        db.query(ShortLink)
        .filter(
            ShortLink.tenant_id == tenant_id,
            ShortLink.arrival_session_id == session.id,
            ShortLink.revoked_at.is_(None),
        )
        .order_by(ShortLink.id.desc())
        .first()
    )
    if short_link is None or not short_link.code:
        return None
    base_url = (getattr(settings, "PUBLIC_BASE_URL", None) or "").strip().rstrip("/")
    if base_url:
        return f"{base_url}/a/{short_link.code}"
    return f"/a/{short_link.code}"


def _reset_arrival_session_timers_for_reschedule(
    db: Session,
    *,
    booking: Booking,
    new_end_utc: datetime,
    now_utc: datetime,
) -> None:
    """Reset active SmsArrivalSession timers & expiry after a booking is rescheduled."""
    session = _active_arrival_session(db, booking.id)
    if session is None:
        return
    from ..sms.arrival_service import ARRIVAL_POST_BOOKING_GRACE, ARRIVAL_TOKEN_MAX_AGE

    session.expires_at = min(
        now_utc + ARRIVAL_TOKEN_MAX_AGE,
        new_end_utc + ARRIVAL_POST_BOOKING_GRACE,
    )
    session.booking_end_alarm_at = None
    session.booking_end_alarm_active = False
    session.booking_end_alarm_acked_at = None
    session.followup_alert_at = None
    session.followup_alert_active = False
    if session.arrived_at is None:
        session.next_alert_at = None
        session.deferred_loud_alert_at = None
        session.deferred_wait_msg_due_at = None
    session.last_activity_at = now_utc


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

    if not (getattr(client, "phone", None) or "").strip():
        return client, None, None, "client_missing_phone"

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

    if (getattr(conversation, "state", None) or "").lower() in _HUMAN_TAKEOVER_CONVERSATION_STATES:
        return client, conversation, None, "conversation_human_takeover"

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
    """Send an operational workflow SMS via the transactional outbox, failing closed on any block."""
    client, conversation, account, reason_code = _resolve_sms_target(db, case, booking)
    if reason_code is not None or conversation is None or account is None:
        return None, reason_code or "sms_delivery_unavailable"

    client_request_id = f"appt-wf:{case.id}:{stage_key}"
    intent_type = (
        "reschedule_confirmation"
        if stage_key.startswith("reschedule_confirm:")
        else "workflow_nudge"
    )
    raw_booking_status = getattr(booking.status, "value", booking.status)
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
            intent_type=intent_type,
            expected_booking_id=booking.id,
            expected_booking_version=booking.version,
            expected_booking_status=str(raw_booking_status or "").strip().upper() or None,
            expected_booking_start_at=booking.start_time,
            **({"commit_metering":False} if _workflow_guard_active(db) else {}),
        )
        if msg is None or (msg.status or "").lower() not in {"queued", "sent", "delivered"}:
            return None, "sms_delivery_unavailable"
        return msg, None
    except ValueError:
        return None, "sms_entitlement_or_delivery_blocked"
    except HTTPException as exc:
        if exc.status_code == 402:
            return None, "sms_quota_exceeded"
        return None, f"sms_http_error_{exc.status_code}"


def _fail_case_closed(
    db: Session,
    *,
    case: AppointmentWorkflowCase,
    reason_code: str,
    now_utc: datetime,
    idempotency_key: str,
    alert_text: str,
    actor_type: str = "system",
    actor_user_id: Optional[int] = None,
    extra_meta: Optional[Dict[str, Any]] = None,
) -> bool:
    """Transition a case to ``failed`` (fail-closed), alert operator, and record PII-free audit."""
    was_already = case.state == "failed" and case.escalation_reason == reason_code
    case.state = "failed"
    case.requires_user_attention = True
    case.user_alert_acked_at = None
    if case.escalated_at is None:
        case.escalated_at = now_utc
    case.escalation_reason = reason_code[:64]
    case.next_check_at = None
    case.updated_at = now_utc

    meta: Dict[str, Any] = {"reason": reason_code}
    if extra_meta:
        meta.update(extra_meta)

    ev = _record_event_idempotent(
        db,
        case=case,
        event_type="workflow_failed_closed",
        actor_type=actor_type,
        actor_user_id=actor_user_id,
        idempotency_key=idempotency_key,
        meta=meta,
    )
    if not was_already or ev is not None:
        _post_assistant_message(
            db,
            tenant_id=case.tenant_id,
            provider_id=case.provider_id,
            case_id=case.id,
            booking_id=case.booking_id,
            sender="assistant",
            text=alert_text,
            metadata={
                "reason": reason_code,
                "actions": [
                    {"action": "dismiss", "label": "Dismiss", "style": "secondary"},
                ],
            },
            requires_alert=True,
            alert_title="Appointment Monitor Action Failed",
            alert_severity="urgent",
        )
        return True
    return False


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

    booking_start_utc = normalize_to_utc(booking.start_time)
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
                monitored_start_time=booking_start_utc,
                requires_user_attention=False,
                next_check_at=now_utc,
                context_json={},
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


def _resolve_provider_day_window(
    db: Session,
    *,
    provider: Provider,
    target_date,
) -> Tuple[bool, Optional[datetime], Optional[datetime]]:
    """Resolve provider working window on tenant-local ``target_date`` (returned as UTC).

    If explicit ``ProviderSpecialDay`` / ``ProviderWorkDay`` rows exist, enforce them strictly
    using the tenant's configured IANA timezone.
    If no schedule rows exist at all for the tenant/provider, allow full tenant-local day window
    so providers without explicit weekly schedule rows still get same-day alternative slots.
    """
    tenant = db.query(Tenant).filter(Tenant.id == provider.tenant_id).first()
    tenant_tz = resolve_tenant_timezone(tenant)
    local_date = (
        normalize_to_utc(target_date).astimezone(tenant_tz).date()
        if isinstance(target_date, datetime)
        else target_date
    )

    special_day = (
        db.query(ProviderSpecialDay)
        .filter(
            ProviderSpecialDay.tenant_id == provider.tenant_id,
            ProviderSpecialDay.date == local_date,
            ProviderSpecialDay.provider_id == provider.id,
            ProviderSpecialDay.location_id.is_(None),
        )
        .first()
    )
    if not special_day and not getattr(provider, "ignore_company_hours", False):
        special_day = (
            db.query(ProviderSpecialDay)
            .filter(
                ProviderSpecialDay.tenant_id == provider.tenant_id,
                ProviderSpecialDay.date == local_date,
                ProviderSpecialDay.provider_id.is_(None),
                ProviderSpecialDay.location_id.is_(None),
            )
            .first()
        )

    if special_day is not None:
        if not special_day.is_working or not special_day.start_time or not special_day.end_time:
            return False, None, None
        ws, we = scheduling_service.parse_working_hours(
            local_date, special_day.start_time, special_day.end_time, tz=tenant_tz
        )
        return True, normalize_to_utc(ws), normalize_to_utc(we)

    weekday_num = local_date.weekday()
    work_day = (
        db.query(ProviderWorkDay)
        .filter(
            ProviderWorkDay.tenant_id == provider.tenant_id,
            ProviderWorkDay.weekday == weekday_num,
            ProviderWorkDay.provider_id == provider.id,
            ProviderWorkDay.location_id.is_(None),
        )
        .first()
    )
    if not work_day and not getattr(provider, "ignore_company_hours", False):
        work_day = (
            db.query(ProviderWorkDay)
            .filter(
                ProviderWorkDay.tenant_id == provider.tenant_id,
                ProviderWorkDay.weekday == weekday_num,
                ProviderWorkDay.provider_id.is_(None),
                ProviderWorkDay.location_id.is_(None),
            )
            .first()
        )

    if work_day is not None:
        if not work_day.is_working or not work_day.start_time or not work_day.end_time:
            return False, None, None
        ws, we = scheduling_service.parse_working_hours(
            local_date, work_day.start_time, work_day.end_time, tz=tenant_tz
        )
        return True, normalize_to_utc(ws), normalize_to_utc(we)

    # Check whether any weekly schedule exists for this provider/tenant at all
    has_any_schedule = (
        db.query(ProviderWorkDay.id)
        .filter(
            ProviderWorkDay.tenant_id == provider.tenant_id,
            or_(
                ProviderWorkDay.provider_id == provider.id,
                ProviderWorkDay.provider_id.is_(None),
            ),
        )
        .first()
        is not None
    )
    if has_any_schedule:
        return False, None, None

    day_start = datetime(
        local_date.year, local_date.month, local_date.day, 0, 0, tzinfo=tenant_tz
    ).astimezone(timezone.utc)
    day_end = datetime(
        local_date.year, local_date.month, local_date.day, 23, 59, 59, tzinfo=tenant_tz
    ).astimezone(timezone.utc)
    return True, day_start, day_end


def _find_alternative_slots(
    db: Session,
    *,
    booking: Booking,
    now_utc: datetime,
    ignore_buffers: bool = False,
    max_slots: int = 3,
) -> List[Dict[str, Any]]:
    """Find up to ``max_slots`` conflict-free 15-minute same-day future slots for ``booking``.

    Delegates to ``scheduling_service.compute_availability`` so tenant timezone,
    working hours, special-day overrides, split-shift ``active_slots``, buffers,
    blocked periods, reservations, and resource requirements follow the single
    canonical availability engine.
    """
    provider = booking.provider or (
        db.query(Provider)
        .filter(Provider.id == booking.provider_id, Provider.tenant_id == booking.tenant_id)
        .first()
    )
    if provider is None:
        return []

    service = booking.service
    if service is None:
        return []

    orig_start = normalize_to_utc(booking.start_time)
    orig_end = normalize_to_utc(booking.end_time)
    duration = orig_end - orig_start
    if duration <= timedelta(0):
        duration = timedelta(minutes=int(getattr(service, "duration", 45) or 45))
    desired_duration = max(1, int(duration.total_seconds() // 60))

    tenant = db.query(Tenant).filter(Tenant.id == booking.tenant_id).first()
    tenant_tz = resolve_tenant_timezone(tenant)
    local_today = now_utc.astimezone(tenant_tz).date()
    earliest = _ceil_15m(now_utc + timedelta(minutes=15))
    local_day_end = datetime(
        local_today.year,
        local_today.month,
        local_today.day,
        23,
        59,
        59,
        999999,
        tzinfo=tenant_tz,
    ).astimezone(timezone.utc)
    if earliest >= local_day_end:
        return []

    raw_mode = getattr(booking, "service_mode", None)
    service_mode_str = getattr(raw_mode, "value", raw_mode) or "in_call"
    is_outcall = service_mode_str == "out_call"
    effective_ignore_buffers = bool(ignore_buffers) and not is_outcall

    slots = scheduling_service.compute_availability(
        db,
        service=service,
        provider=provider,
        location=getattr(booking, "location", None),
        start_time=earliest,
        end_time=local_day_end,
        desired_duration=desired_duration,
        service_mode=service_mode_str,
        client_suburb=getattr(booking, "client_suburb", None),
        service_address=getattr(booking, "service_address", None),
        client_postcode=getattr(booking, "client_postcode", None),
        exclude_booking_id=booking.id,
        ignore_buffers=effective_ignore_buffers,
    )

    alternatives: List[Dict[str, Any]] = []
    for slot in slots[:max_slots]:
        raw_start = slot.get("start_time") if "start_time" in slot else slot["start"]
        raw_end = slot.get("end_time") if "end_time" in slot else slot["end"]
        cand_start = normalize_to_utc(
            datetime.fromisoformat(raw_start.replace("Z", "+00:00"))
            if isinstance(raw_start, str)
            else raw_start
        )
        cand_end = normalize_to_utc(
            datetime.fromisoformat(raw_end.replace("Z", "+00:00"))
            if isinstance(raw_end, str)
            else raw_end
        )
        local_start = cand_start.astimezone(tenant_tz)
        alternatives.append(
            {
                "index": len(alternatives),
                "start_time": cand_start.isoformat(),
                "end_time": cand_end.isoformat(),
                "label": local_start.strftime("%H:%M %Z").strip(),
            }
        )

    return alternatives


def _display_context(db: Session, booking: Booking) -> Tuple[str, str, Optional[str], str]:
    """Return (provider_name, business_name, client_first_name, service_name) safely."""
    provider_name = booking.provider.name if booking.provider else "me"
    tenant_row = db.query(Tenant.name).filter(Tenant.id == booking.tenant_id).first()
    business_name = tenant_row[0] if tenant_row and tenant_row[0] else "my studio"
    client_first_name: Optional[str] = None
    if booking.client_name and booking.client_name.strip():
        client_first_name = booking.client_name.strip().split()[0]
    service_name = booking.service.name if booking.service else "your appointment"
    return provider_name, business_name, client_first_name, service_name


def resolve_case_on_arrival(
    db: Session,
    *,
    tenant_id: int,
    booking_id: int,
    now: Optional[datetime] = None,
    reason: str = "client_arrived",
    arrival_session_id: Optional[int] = None,
) -> Optional[AppointmentWorkflowCase]:
    """Auto-resolve any active appointment workflow case when the client checks in."""
    now_utc = normalize_to_utc(now or _utcnow())
    case = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == tenant_id,
            AppointmentWorkflowCase.booking_id == booking_id,
            AppointmentWorkflowCase.state.notin_(TERMINAL_WORKFLOW_STATES),
        )
        .first()
    )
    if case is None:
        return None

    # Critical guard: do NOT auto-resolve provider_overrun_delay cases merely because
    # Client B arrived outside while Client A is still in-room. Only resolve once
    # Client B has actually received room details.
    if _is_overrun_delay_case(case):
        arrival_sess: Optional[SmsArrivalSession] = None
        if arrival_session_id is not None:
            arrival_sess = (
                db.query(SmsArrivalSession)
                .filter(SmsArrivalSession.id == arrival_session_id)
                .first()
            )
        if arrival_sess is None:
            arrival_sess = _active_arrival_session(db, booking_id)
        if arrival_sess is None or arrival_sess.room_details_sent_at is None:
            return None

    case.state = "resolved_arrived"
    case.resolved_at = now_utc
    case.resolution_reason = reason[:64]
    case.requires_user_attention = False
    case.user_alert_acked_at = now_utc
    case.next_check_at = None
    case.lease_until = None
    case.updated_at = now_utc

    meta: Dict[str, Any] = {"booking_id": booking_id, "reason": reason}
    if arrival_session_id is not None:
        meta["arrival_session_id"] = arrival_session_id

    _record_event_idempotent(
        db,
        case=case,
        event_type="auto_resolved_arrived",
        actor_type="system",
        idempotency_key=f"auto_resolved:{reason}",
        meta=meta,
    )
    _post_assistant_message(
        db,
        tenant_id=tenant_id,
        provider_id=case.provider_id,
        case_id=case.id,
        booking_id=booking_id,
        sender="system",
        text=f"Client checked in for booking #{booking_id}. Monitoring case resolved.",
        requires_alert=False,
        emit_sse=False,
    )
    _publish_workflow_tenant_event(db,
        tenant_id,
        "appointment_workflow_alert_acked",
        {
            "caseId": case.id,
            "bookingId": booking_id,
            "targetAlertId": f"workflow:{case.id}",
        },
    )
    db.flush()
    return case


def _is_shift_conflict_free(
    db: Session,
    *,
    booking_b: Booking,
    proposed_start: datetime,
    proposed_end: datetime,
    ignore_buffers: bool,
) -> bool:
    """Verify whether shifting ``booking_b`` to ``[proposed_start, proposed_end]`` is conflict-free.

    Checks provider working hours (in tenant timezone), active ``BlockedTime`` rows,
    ``BookingSlotAllocation`` rows (excluding ONLY ``booking_b.id`` — never excluding
    ``booking_a.id``), and active non-terminal ``Booking`` rows.
    """
    start_utc = normalize_to_utc(proposed_start)
    end_utc = normalize_to_utc(proposed_end)
    if end_utc <= start_utc:
        return False

    provider = booking_b.provider or (
        db.query(Provider)
        .filter(Provider.id == booking_b.provider_id, Provider.tenant_id == booking_b.tenant_id)
        .first()
    )
    if provider is None:
        return False

    tenant = db.query(Tenant).filter(Tenant.id == booking_b.tenant_id).first()
    tenant_tz = resolve_tenant_timezone(tenant)
    local_target_date = start_utc.astimezone(tenant_tz).date()

    is_working, ws, we = _resolve_provider_day_window(
        db, provider=provider, target_date=local_target_date
    )
    if not is_working or ws is None or we is None:
        return False
    if start_utc < normalize_to_utc(ws) or end_utc > normalize_to_utc(we):
        return False

    blocking_interval = (
        db.query(BlockedTime.id)
        .filter(
            BlockedTime.tenant_id == booking_b.tenant_id,
            BlockedTime.active.is_(True),
            or_(
                BlockedTime.provider_id == booking_b.provider_id,
                BlockedTime.provider_id.is_(None),
            ),
            BlockedTime.start_time < end_utc,
            BlockedTime.end_time > start_utc,
        )
        .first()
    )
    if blocking_interval is not None:
        return False

    raw_mode = getattr(booking_b, "service_mode", None)
    service_mode_str = getattr(raw_mode, "value", raw_mode) or "in_call"
    is_outcall = service_mode_str == "out_call"
    effective_ignore_buffers = bool(ignore_buffers) and not is_outcall

    if effective_ignore_buffers:
        candidate_slots = slot_allocation_service.generate_slot_timestamps(
            start_utc,
            end_utc,
            buffer_before=0,
            buffer_after=0,
            operational_window_start=start_utc,
            operational_window_end=end_utc,
        )
    else:
        buf_before, buf_after = resolve_effective_buffers(booking_b.service, service_mode_str)
        candidate_slots = slot_allocation_service.generate_slot_timestamps(
            start_utc,
            end_utc,
            buffer_before=buf_before,
            buffer_after=buf_after,
        )

    if candidate_slots:
        slot_collision = (
            db.query(BookingSlotAllocation.id)
            .filter(
                BookingSlotAllocation.provider_id == booking_b.provider_id,
                BookingSlotAllocation.booking_id != booking_b.id,
                BookingSlotAllocation.slot_start.in_(candidate_slots),
            )
            .first()
        )
        if slot_collision is not None:
            return False

    booking_collision = (
        db.query(Booking.id)
        .filter(
            Booking.tenant_id == booking_b.tenant_id,
            Booking.provider_id == booking_b.provider_id,
            Booking.id != booking_b.id,
            Booking.status.notin_(TERMINAL_BOOKING_STATUSES),
            Booking.start_time < end_utc,
            Booking.end_time > start_utc,
        )
        .first()
    )
    if booking_collision is not None:
        return False

    return True


def _find_overrun_alternative_slots(
    db: Session,
    *,
    booking: Booking,
    now_utc: datetime,
    effective_free_at: datetime,
    ignore_buffers: bool,
    max_slots: int = 3,
) -> List[Dict[str, Any]]:
    """Find up to ``max_slots`` conflict-free same-day slots strictly at or after ``effective_free_at``."""
    free_utc = normalize_to_utc(effective_free_at)
    search_now = max(normalize_to_utc(now_utc), free_utc - timedelta(minutes=15))
    raw_slots = _find_alternative_slots(
        db,
        booking=booking,
        now_utc=search_now,
        ignore_buffers=ignore_buffers,
        max_slots=max_slots + 4,
    )
    filtered: List[Dict[str, Any]] = []
    for slot in raw_slots:
        try:
            cand_start = normalize_to_utc(
                datetime.fromisoformat(str(slot["start_time"]).replace("Z", "+00:00"))
            )
        except (KeyError, TypeError, ValueError):
            continue
        if cand_start < free_utc:
            continue
        filtered.append(
            {
                **slot,
                "index": len(filtered),
            }
        )
        if len(filtered) >= max_slots:
            break
    return filtered


async def _process_provider_overrun_juggling(
    db: Session,
    *,
    cfg: TenantOperationalSettings,
    now_utc: datetime,
    summary: WorkflowCheckSummary,
    provider_id: Optional[int] = None,
) -> None:
    """Detect active in-room overruns (Client A) colliding with upcoming/waiting Client B
    and proactively juggle Client B with absolute discretion.
    """
    from ..sms.arrival_service import _effective_room_end

    t_id = cfg.tenant_id
    tenant = db.query(Tenant).filter(Tenant.id == t_id).first()

    in_room_query = (
        db.query(SmsArrivalSession, Booking)
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .options(selectinload(Booking.service))
        .filter(
            Booking.tenant_id == t_id,
            Booking.status == BookingStatus.CONFIRMED,
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
            SmsArrivalSession.room_details_sent_at.isnot(None),
        )
    )
    if provider_id is not None:
        in_room_query = in_room_query.filter(Booking.provider_id == provider_id)

    in_room_sessions = in_room_query.all()
    if not in_room_sessions:
        return

    lookahead_cutoff = now_utc + timedelta(minutes=OVERRUN_LOOKAHEAD_MINUTES)
    ignore_buf = bool(cfg.appointment_ignore_buffer_on_late_reschedule)

    for sess_a, booking_a in in_room_sessions:
        base_room_end = normalize_to_utc(_effective_room_end(db, sess_a, booking_a))
        raw_mode_a = getattr(booking_a, "service_mode", None)
        mode_a = getattr(raw_mode_a, "value", raw_mode_a) or "in_call"
        _, buf_after_a = resolve_effective_buffers(booking_a.service, mode_a)
        effective_free_at = base_room_end + timedelta(minutes=buf_after_a)
        if effective_free_at <= now_utc:
            continue

        impacted_bookings = (
            db.query(Booking)
            .options(
                selectinload(Booking.client),
                selectinload(Booking.provider),
                selectinload(Booking.service),
            )
            .filter(
                Booking.tenant_id == t_id,
                Booking.provider_id == booking_a.provider_id,
                Booking.id != booking_a.id,
                Booking.status == BookingStatus.CONFIRMED,
                Booking.start_time < effective_free_at,
                Booking.start_time <= lookahead_cutoff,
                Booking.end_time > now_utc,
            )
            .order_by(Booking.start_time.asc())
            .all()
        )

        for booking_b in impacted_bookings:
            arrival_b = _active_arrival_session(db, booking_b.id)
            if arrival_b is not None and arrival_b.room_details_sent_at is not None:
                continue

            booking_b_start = normalize_to_utc(booking_b.start_time)
            booking_b_end = normalize_to_utc(booking_b.end_time)
            proposed_start = _ceil_15m(effective_free_at)
            delay_minutes = int((proposed_start - booking_b_start).total_seconds() // 60)
            if delay_minutes <= 0:
                continue
            proposed_end = proposed_start + (booking_b_end - booking_b_start)

            overrun_hash = hashlib.sha256(
                f"{t_id}:{booking_a.provider_id}:{booking_a.id}:{booking_b.id}:{booking_b_start.isoformat()}".encode(
                    "utf-8"
                )
            ).hexdigest()[:16]
            outreach_idem_key = f"overrun_outreach:{overrun_hash}"

            case, created = _get_or_create_case_for_booking(db, booking_b, now_utc)
            if created:
                summary.cases_created += 1

            # Respect human-paused or active escalated/failed cases (never clobber)
            if case.automation_paused:
                continue
            if case.state in ("awaiting_user_decision", "failed") and case.resolved_at is None:
                continue

            # Idempotency check BEFORE reopening or acquiring lease
            ctx_existing = dict(case.context_json or {})
            if ctx_existing.get("overrun_outreach_sent_for_start") == booking_b_start.isoformat():
                continue
            existing_event = (
                db.query(AppointmentWorkflowEvent.id)
                .filter(
                    AppointmentWorkflowEvent.case_id == case.id,
                    AppointmentWorkflowEvent.idempotency_key == outreach_idem_key,
                )
                .first()
            )
            if existing_event is not None:
                continue

            # Reopen prior resolved / resolved_arrived row cleanly for provider_overrun_delay
            if case.state in TERMINAL_WORKFLOW_STATES or case.resolved_at is not None:
                case.state = "monitoring"
                case.resolved_at = None
                case.resolution_reason = None
                case.escalation_reason = None
                case.requires_user_attention = False
                case.user_alert_acked_at = None
                case.monitored_start_time = booking_b_start
                case.updated_at = now_utc

            db.flush()

            if not _acquire_case_lease(db, case.id, now_utc):
                continue

            case = (
                db.query(AppointmentWorkflowCase)
                .filter(AppointmentWorkflowCase.id == case.id)
                .first()
            )
            booking_b = (
                db.query(Booking)
                .options(
                    selectinload(Booking.client),
                    selectinload(Booking.provider),
                    selectinload(Booking.service),
                )
                .filter(Booking.id == booking_b.id)
                .first()
            )
            if case is None or booking_b is None:
                continue
            arrival_b = _active_arrival_session(db, booking_b.id)

            try:
                # Re-verify idempotency under lease
                ctx = dict(case.context_json or {})
                if ctx.get("overrun_outreach_sent_for_start") == booking_b_start.isoformat():
                    _clear_case_lease(db, case)
                    db.commit()
                    continue

                # Pre-OpenAI target guard: fail closed with zero OpenAI calls if SMS target is disabled/blocked
                _c, _conv, _acct, guard_reason = _resolve_sms_target(db, case, booking_b)
                if guard_reason is not None:
                    ctx["workflow_kind"] = _OVERRUN_WORKFLOW_KIND
                    ctx["overrun_delay_minutes"] = delay_minutes
                    ctx["overrun_fingerprint"] = overrun_hash
                    ctx["overrun_effective_free_at"] = effective_free_at.isoformat()
                    case.context_json = sanitize_mobile_payload(ctx)
                    if _fail_case_closed(
                        db,
                        case=case,
                        reason_code=guard_reason,
                        now_utc=now_utc,
                        idempotency_key=f"overrun_failed:{overrun_hash}:{guard_reason}",
                        alert_text=(
                            f"Cannot contact client for booking #{booking_b.id} regarding delay "
                            f"({guard_reason}). Please handle manually."
                        ),
                        extra_meta={"overrun_fingerprint": overrun_hash},
                    ):
                        summary.escalated += 1
                    _clear_case_lease(db, case)
                    db.commit()
                    continue

                provider_name, business_name, client_first, service_name = _display_context(
                    db, booking_b
                )
                orig_time_label = _format_local_time_label(booking_b_start, tenant)
                new_time_label = _format_local_time_label(proposed_start, tenant)

                can_shift_directly = (
                    delay_minutes <= MAX_OVERRUN_SHIFT_MINUTES
                    and _is_shift_conflict_free(
                        db,
                        booking_b=booking_b,
                        proposed_start=proposed_start,
                        proposed_end=proposed_end,
                        ignore_buffers=ignore_buf,
                    )
                )

                if can_shift_directly:
                    try:
                        sms_body = await _draft_first_person_sms(
                            scenario="overrun_delay_proposal",
                            provider_name=provider_name,
                            business_name=business_name,
                            client_first_name=client_first,
                            service_name=service_name,
                            appointment_time_label=orig_time_label,
                            delay_minutes=delay_minutes,
                            new_time_label=new_time_label,
                        )
                    except AppointmentWorkflowAIError:
                        ctx["workflow_kind"] = _OVERRUN_WORKFLOW_KIND
                        ctx["overrun_delay_minutes"] = delay_minutes
                        ctx["overrun_fingerprint"] = overrun_hash
                        ctx["overrun_effective_free_at"] = effective_free_at.isoformat()
                        case.context_json = sanitize_mobile_payload(ctx)
                        if _fail_case_closed(
                            db,
                            case=case,
                            reason_code="ai_draft_failed",
                            now_utc=now_utc,
                            idempotency_key=f"overrun_ai_fail:{overrun_hash}",
                            alert_text=(
                                f"Appointment Assistant could not draft a discreet delay update for "
                                f"booking #{booking_b.id}. No SMS was sent — please follow up manually."
                            ),
                            extra_meta={"overrun_fingerprint": overrun_hash},
                        ):
                            summary.escalated += 1
                        _clear_case_lease(db, case)
                        db.commit()
                        continue

                    msg, failure_code = _send_workflow_sms_fail_closed(
                        db,
                        case=case,
                        booking=booking_b,
                        body=sms_body,
                        stage_key=f"overrun_delay:{overrun_hash}",
                        author_type="system",
                    )
                    if failure_code is not None or msg is None:
                        ctx["workflow_kind"] = _OVERRUN_WORKFLOW_KIND
                        ctx["overrun_delay_minutes"] = delay_minutes
                        ctx["overrun_fingerprint"] = overrun_hash
                        ctx["overrun_effective_free_at"] = effective_free_at.isoformat()
                        case.context_json = sanitize_mobile_payload(ctx)
                        if _fail_case_closed(
                            db,
                            case=case,
                            reason_code=failure_code or "sms_delivery_unavailable",
                            now_utc=now_utc,
                            idempotency_key=f"overrun_sms_fail:{overrun_hash}:{failure_code}",
                            alert_text=(
                                f"Failed to send delay update SMS for booking #{booking_b.id} "
                                f"({failure_code or 'sms_delivery_unavailable'}). Please follow up manually."
                            ),
                            extra_meta={"overrun_fingerprint": overrun_hash},
                        ):
                            summary.escalated += 1
                    else:
                        ctx["workflow_kind"] = _OVERRUN_WORKFLOW_KIND
                        ctx["overrun_delay_minutes"] = delay_minutes
                        ctx["overrun_fingerprint"] = overrun_hash
                        ctx["overrun_outreach_sent_for_start"] = booking_b_start.isoformat()
                        ctx["overrun_effective_free_at"] = effective_free_at.isoformat()
                        case.context_json = sanitize_mobile_payload(ctx)
                        case.state = "awaiting_client_reply"
                        case.proposed_start_time = proposed_start
                        case.proposed_end_time = proposed_end
                        case.offered_slots_json = None
                        case.resolved_at = None
                        case.resolution_reason = None
                        case.escalation_reason = None
                        case.requires_user_attention = False
                        case.monitored_start_time = booking_b_start
                        case.updated_at = now_utc

                        if arrival_b is not None:
                            _mirror_workflow_sms_to_arrival_chat(
                                db,
                                arrival=arrival_b,
                                tenant_id=t_id,
                                body=sms_body,
                                now_utc=now_utc,
                            )

                        _record_event_idempotent(
                            db,
                            case=case,
                            event_type="overrun_delay_proposed",
                            actor_type="system",
                            idempotency_key=outreach_idem_key,
                            meta={
                                "booking_id": booking_b.id,
                                "sms_message_id": msg.id,
                                "delay_minutes": delay_minutes,
                                "proposed_start": proposed_start.isoformat(),
                                "overrun_fingerprint": overrun_hash,
                            },
                        )
                        _post_assistant_message(
                            db,
                            tenant_id=t_id,
                            provider_id=case.provider_id,
                            case_id=case.id,
                            booking_id=booking_b.id,
                            sender="assistant",
                            text=(
                                f"Sent discreet {delay_minutes}-minute delay proposal for booking "
                                f"#{booking_b.id} (proposing {new_time_label})."
                            ),
                            metadata={
                                "workflow_kind": _OVERRUN_WORKFLOW_KIND,
                                "proposed_start": proposed_start.isoformat(),
                            },
                            requires_alert=False,
                            emit_sse=False,
                        )
                        summary.check_ins_sent += 1

                    _clear_case_lease(db, case)
                    db.commit()
                    continue

                # Downstream collision (Client C / BlockedTime / working hours) or delay > 30m
                alt_slots = _find_overrun_alternative_slots(
                    db,
                    booking=booking_b,
                    now_utc=now_utc,
                    effective_free_at=effective_free_at,
                    ignore_buffers=ignore_buf,
                    max_slots=3,
                )
                if alt_slots:
                    try:
                        alt_sms = await _draft_first_person_sms(
                            scenario="overrun_offer_alternatives",
                            provider_name=provider_name,
                            business_name=business_name,
                            client_first_name=client_first,
                            service_name=service_name,
                            appointment_time_label=orig_time_label,
                            delay_minutes=delay_minutes,
                            alternative_slots=alt_slots,
                        )
                    except AppointmentWorkflowAIError:
                        ctx["workflow_kind"] = _OVERRUN_WORKFLOW_KIND
                        ctx["overrun_delay_minutes"] = delay_minutes
                        ctx["overrun_fingerprint"] = overrun_hash
                        ctx["overrun_effective_free_at"] = effective_free_at.isoformat()
                        case.context_json = sanitize_mobile_payload(ctx)
                        if _fail_case_closed(
                            db,
                            case=case,
                            reason_code="ai_draft_failed",
                            now_utc=now_utc,
                            idempotency_key=f"overrun_alt_ai_fail:{overrun_hash}",
                            alert_text=(
                                f"Schedule overrun impacted booking #{booking_b.id}, and AI could not "
                                "draft discreet alternative times. No SMS was sent — please handle manually."
                            ),
                            extra_meta={"overrun_fingerprint": overrun_hash},
                        ):
                            summary.escalated += 1
                        _clear_case_lease(db, case)
                        db.commit()
                        continue

                    msg, failure_code = _send_workflow_sms_fail_closed(
                        db,
                        case=case,
                        booking=booking_b,
                        body=alt_sms,
                        stage_key=f"overrun_alt:{overrun_hash}",
                        author_type="system",
                    )
                    if failure_code is not None or msg is None:
                        ctx["workflow_kind"] = _OVERRUN_WORKFLOW_KIND
                        ctx["overrun_delay_minutes"] = delay_minutes
                        ctx["overrun_fingerprint"] = overrun_hash
                        ctx["overrun_effective_free_at"] = effective_free_at.isoformat()
                        case.context_json = sanitize_mobile_payload(ctx)
                        if _fail_case_closed(
                            db,
                            case=case,
                            reason_code=failure_code or "sms_delivery_unavailable",
                            now_utc=now_utc,
                            idempotency_key=f"overrun_alt_sms_fail:{overrun_hash}:{failure_code}",
                            alert_text=(
                                f"Failed to send alternative times SMS for booking #{booking_b.id} "
                                f"({failure_code or 'sms_delivery_unavailable'}). Please follow up manually."
                            ),
                            extra_meta={"overrun_fingerprint": overrun_hash},
                        ):
                            summary.escalated += 1
                    else:
                        ctx["workflow_kind"] = _OVERRUN_WORKFLOW_KIND
                        ctx["overrun_delay_minutes"] = delay_minutes
                        ctx["overrun_fingerprint"] = overrun_hash
                        ctx["overrun_outreach_sent_for_start"] = booking_b_start.isoformat()
                        ctx["overrun_effective_free_at"] = effective_free_at.isoformat()
                        case.context_json = sanitize_mobile_payload(ctx)
                        case.state = "negotiating"
                        case.proposed_start_time = None
                        case.proposed_end_time = None
                        case.offered_slots_json = alt_slots
                        case.resolved_at = None
                        case.resolution_reason = None
                        case.monitored_start_time = booking_b_start
                        case.updated_at = now_utc

                        if arrival_b is not None:
                            _mirror_workflow_sms_to_arrival_chat(
                                db,
                                arrival=arrival_b,
                                tenant_id=t_id,
                                body=alt_sms,
                                now_utc=now_utc,
                            )

                        should_escalate = bool(cfg.appointment_escalate_on_conflict)
                        case.requires_user_attention = should_escalate
                        if should_escalate:
                            case.user_alert_acked_at = None
                            case.escalated_at = case.escalated_at or now_utc
                            case.escalation_reason = "overrun_conflict_alternatives_offered"

                        actions = [
                            {
                                "action": "accept_slot",
                                "slot_index": s["index"],
                                "label": f"Move to {s['label']}",
                                "style": "primary",
                            }
                            for s in alt_slots
                        ]
                        actions.extend(
                            [
                                {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"},
                                {"action": "dismiss", "label": "Dismiss", "style": "secondary"},
                            ]
                        )
                        _record_event_idempotent(
                            db,
                            case=case,
                            event_type="overrun_alternatives_offered",
                            actor_type="system",
                            idempotency_key=outreach_idem_key,
                            meta={
                                "booking_id": booking_b.id,
                                "sms_message_id": msg.id,
                                "slot_count": len(alt_slots),
                                "overrun_fingerprint": overrun_hash,
                            },
                        )
                        _post_assistant_message(
                            db,
                            tenant_id=t_id,
                            provider_id=case.provider_id,
                            case_id=case.id,
                            booking_id=booking_b.id,
                            sender="assistant",
                            text=(
                                f"Direct delay shift for booking #{booking_b.id} conflicted or exceeded "
                                f"{MAX_OVERRUN_SHIFT_MINUTES}m. Offered {len(alt_slots)} alternative time(s)."
                            ),
                            metadata={
                                "workflow_kind": _OVERRUN_WORKFLOW_KIND,
                                "offered_slots": alt_slots,
                                "actions": actions,
                            },
                            requires_alert=should_escalate,
                            alert_title="Reschedule Conflict — Alternatives Offered",
                            alert_severity="urgent" if should_escalate else "normal",
                        )
                        summary.check_ins_sent += 1
                        if should_escalate:
                            summary.escalated += 1
                else:
                    # Zero conflict-free slots -> fail closed to operator decision, zero SMS sent
                    ctx["workflow_kind"] = _OVERRUN_WORKFLOW_KIND
                    ctx["overrun_delay_minutes"] = delay_minutes
                    ctx["overrun_fingerprint"] = overrun_hash
                    ctx["overrun_outreach_sent_for_start"] = booking_b_start.isoformat()
                    ctx["overrun_effective_free_at"] = effective_free_at.isoformat()
                    case.context_json = sanitize_mobile_payload(ctx)
                    case.state = "awaiting_user_decision"
                    case.proposed_start_time = None
                    case.proposed_end_time = None
                    case.offered_slots_json = []
                    case.resolved_at = None
                    case.resolution_reason = None
                    case.requires_user_attention = True
                    case.user_alert_acked_at = None
                    case.escalated_at = case.escalated_at or now_utc
                    case.escalation_reason = "overrun_conflict_no_slots"
                    case.monitored_start_time = booking_b_start
                    case.updated_at = now_utc

                    _record_event_idempotent(
                        db,
                        case=case,
                        event_type="overrun_conflict_no_slots",
                        actor_type="system",
                        idempotency_key=outreach_idem_key,
                        meta={
                            "booking_id": booking_b.id,
                            "delay_minutes": delay_minutes,
                            "overrun_fingerprint": overrun_hash,
                        },
                    )
                    _post_assistant_message(
                        db,
                        tenant_id=t_id,
                        provider_id=case.provider_id,
                        case_id=case.id,
                        booking_id=booking_b.id,
                        sender="assistant",
                        text=(
                            f"Schedule overrun impacts booking #{booking_b.id}, and no conflict-free "
                            "same-day slots are available. No SMS was sent — choose an action below."
                        ),
                        metadata={
                            "workflow_kind": _OVERRUN_WORKFLOW_KIND,
                            "actions": [
                                {"action": "keep_slot", "label": "Keep Slot", "style": "secondary"},
                                {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"},
                                {"action": "dismiss", "label": "Dismiss", "style": "secondary"},
                            ],
                        },
                        requires_alert=True,
                        alert_title="Reschedule Conflict — No Slots Available",
                        alert_severity="urgent",
                    )
                    summary.escalated += 1

                _clear_case_lease(db, case)
                db.commit()
            except Exception:
                db.rollback()
                stale = (
                    db.query(AppointmentWorkflowCase)
                    .filter(AppointmentWorkflowCase.id == case.id)
                    .first()
                )
                if stale is not None:
                    stale.lease_until = None
                    db.commit()
                raise


async def process_appointment_workflow_tick(
    db: Session,
    now: Optional[datetime] = None,
    tenant_id: Optional[int] = None,
    provider_id: Optional[int] = None,
    force: bool = False,
    exclude_sandbox: bool = False,
) -> WorkflowCheckSummary:
    """Async 15s-throttled Late-Client Appointment Monitor tick.

    - Respects per-tenant ``appointment_workflow_enabled`` unless ``force=True``.
    - Discovery window is ``[grace_minutes, no_show_threshold + 5]`` past ``booking.start_time``
      (Stage 1 ``-15m`` duplicate reminder is completely removed).
    - Acquires & commits a 45s atomic SQL lease BEFORE awaiting OpenAI so zero DB locks are
      held across HTTP calls.
    - Fails closed on any OpenAI or SMS delivery error (``state="failed"``, urgent alert, zero SMS).
    - NEVER auto-cancels a booking.
    """
    from ...core.clock import tenant_now

    now_utc = normalize_to_utc(now or tenant_now(tenant_id, db))
    summary = WorkflowCheckSummary()

    # 1. Reconcile existing active cases against terminal booking status or Arrival v2 check-in
    active_cases_query = db.query(AppointmentWorkflowCase).filter(
        AppointmentWorkflowCase.state.notin_(TERMINAL_WORKFLOW_STATES)
    )
    if tenant_id is not None:
        active_cases_query = active_cases_query.filter(
            AppointmentWorkflowCase.tenant_id == tenant_id
        )
    elif exclude_sandbox:
        active_cases_query = active_cases_query.join(
            Tenant, Tenant.id == AppointmentWorkflowCase.tenant_id
        ).filter(Tenant.is_sandbox.is_(False))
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
            case.requires_user_attention = False
            case.next_check_at = None
            case.lease_until = None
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

        arrival = _active_arrival_session(db, booking.id)
        if arrival is not None and arrival.arrived_at is not None:
            if _is_overrun_delay_case(case) and arrival.room_details_sent_at is None:
                continue
            resolved = resolve_case_on_arrival(
                db,
                tenant_id=case.tenant_id,
                booking_id=booking.id,
                now=now_utc,
                reason="client_arrived",
                arrival_session_id=arrival.id,
            )
            if resolved is not None:
                summary.auto_resolved += 1
            continue

        # Reconcile long-ETA overdue cases even if booking.start_time aged out of the discovery window
        if (
            case.state == "eta_received"
            and not case.automation_paused
            and case.expected_arrival_at is not None
            and now_utc
            >= normalize_to_utc(case.expected_arrival_at)
            + timedelta(minutes=ETA_OVERDUE_GRACE_MINUTES)
        ):
            case.state = "resolved_no_show"
            case.resolved_at = now_utc
            case.resolution_reason = "eta_overdue"
            case.escalated_at = case.escalated_at or now_utc
            case.escalation_reason = "eta_overdue"
            case.requires_user_attention = True
            case.user_alert_acked_at = None
            case.next_check_at = None
            case.lease_until = None
            case.updated_at = now_utc
            _record_event_idempotent(
                db,
                case=case,
                event_type="no_show_escalated",
                actor_type="system",
                idempotency_key="no_show:eta_overdue",
                meta={"booking_id": booking.id, "reason": "eta_overdue"},
            )
            _post_assistant_message(
                db,
                tenant_id=case.tenant_id,
                provider_id=case.provider_id,
                case_id=case.id,
                booking_id=booking.id,
                sender="assistant",
                text=(
                    f"Booking #{booking.id} is overdue past the client's reported ETA with no arrival. "
                    "Would you like to cancel the booking or dismiss?"
                ),
                metadata={
                    "reason": "eta_overdue",
                    "actions": [
                        {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"},
                        {"action": "dismiss", "label": "Dismiss", "style": "secondary"},
                    ],
                },
                requires_alert=True,
                alert_title="Client Overdue Past ETA",
                alert_severity="urgent",
            )
            summary.escalated += 1
            continue

    db.flush()

    # 2. Resolve eligible tenants and their operational settings
    tenant_configs: List[TenantOperationalSettings] = []
    if tenant_id is not None:
        cfg = get_or_create_operational_settings(db, tenant_id)
        if force or bool(cfg.appointment_workflow_enabled):
            tenant_configs.append(cfg)
    else:
        if force:
            tid_query = db.query(Booking.tenant_id).filter(
                Booking.status == BookingStatus.CONFIRMED
            )
            if exclude_sandbox:
                tid_query = tid_query.join(Tenant, Tenant.id == Booking.tenant_id).filter(
                    Tenant.is_sandbox.is_(False)
                )
            tenant_ids = [row[0] for row in tid_query.distinct().all()]
            for tid in tenant_ids:
                tenant_configs.append(get_or_create_operational_settings(db, tid))
        else:
            cfg_query = db.query(TenantOperationalSettings).filter(
                TenantOperationalSettings.appointment_workflow_enabled.is_(True)
            )
            if exclude_sandbox:
                cfg_query = cfg_query.join(
                    Tenant, Tenant.id == TenantOperationalSettings.tenant_id
                ).filter(Tenant.is_sandbox.is_(False))
            tenant_configs = cfg_query.all()

    for cfg in tenant_configs:
        # Phase B: Proactively detect active in-room overruns before Step 2 late-client scan
        await _process_provider_overrun_juggling(
            db,
            cfg=cfg,
            now_utc=now_utc,
            summary=summary,
            provider_id=provider_id,
        )

        t_id = cfg.tenant_id
        grace_minutes = max(1, int(cfg.appointment_grace_minutes or 5))
        followup_interval = max(1, int(cfg.appointment_followup_interval_minutes or 10))
        max_followups = max(1, int(cfg.appointment_max_followups or 2))
        no_show_threshold = max(
            grace_minutes + 1, int(cfg.appointment_no_show_threshold_minutes or 25)
        )

        # Discovery window: [grace_minutes, no_show_threshold + 5] past start_time
        earliest_start = now_utc - timedelta(
            minutes=no_show_threshold + DISCOVERY_NO_SHOW_BUFFER_MINUTES
        )
        latest_start = now_utc - timedelta(minutes=grace_minutes)

        bookings_query = (
            db.query(Booking)
            .options(
                selectinload(Booking.client),
                selectinload(Booking.provider),
                selectinload(Booking.service),
            )
            .filter(
                Booking.tenant_id == t_id,
                Booking.status == BookingStatus.CONFIRMED,
                Booking.start_time >= earliest_start,
                Booking.start_time <= latest_start,
            )
        )
        if provider_id is not None:
            bookings_query = bookings_query.filter(Booking.provider_id == provider_id)

        candidates = bookings_query.order_by(Booking.start_time.asc()).all()

        for booking in candidates:
            summary.checked_bookings += 1

            # Arrival v2 cross-suppression
            arrival = _active_arrival_session(db, booking.id)
            if arrival is not None and arrival.arrived_at is not None:
                continue

            case, created = _get_or_create_case_for_booking(db, booking, now_utc)
            if created:
                summary.cases_created += 1

            if case.state in TERMINAL_WORKFLOW_STATES or case.automation_paused:
                continue

            if case.state in ("awaiting_user_decision", "failed"):
                continue

            # Guard Step 2: never send contradictory late_check_in nudges or mark no-show
            # while a provider_overrun_delay juggle is active for this booking.
            if _is_overrun_delay_case(case):
                continue

            booking_start_utc = normalize_to_utc(booking.start_time)

            # Detect external manual reschedule: reset monitoring counters
            if (
                case.monitored_start_time is not None
                and normalize_to_utc(case.monitored_start_time) != booking_start_utc
            ):
                case.monitored_start_time = booking_start_utc
                case.state = "monitoring"
                case.late_nudge_count = 0
                case.last_nudge_at = None
                case.proposed_start_time = None
                case.proposed_end_time = None
                case.offered_slots_json = None
                case.requires_user_attention = False
                case.updated_at = now_utc
            elif case.monitored_start_time is None:
                case.monitored_start_time = booking_start_utc

            # Commit any newly created case / reset before atomic lease acquisition
            db.flush()

            # Acquire 45s atomic SQL lease (commits BEFORE any OpenAI call)
            if not _acquire_case_lease(db, case.id, now_utc):
                continue

            # Re-fetch case & booking in clean state after lease commit
            case = db.query(AppointmentWorkflowCase).filter(AppointmentWorkflowCase.id == case.id).first()
            booking = (
                db.query(Booking)
                .options(
                    selectinload(Booking.client),
                    selectinload(Booking.provider),
                    selectinload(Booking.service),
                )
                .filter(Booking.id == booking.id)
                .first()
            )
            if case is None or booking is None or case.state in TERMINAL_WORKFLOW_STATES:
                continue

            if _is_overrun_delay_case(case):
                _clear_case_lease(db, case)
                db.commit()
                continue

            try:
                minutes_since_start = (now_utc - normalize_to_utc(booking.start_time)).total_seconds() / 60.0

                # A. No-show threshold escalation (NEVER auto-cancels!)
                eta_overdue = (
                    case.state == "eta_received"
                    and case.expected_arrival_at is not None
                    and now_utc
                    >= normalize_to_utc(case.expected_arrival_at)
                    + timedelta(minutes=ETA_OVERDUE_GRACE_MINUTES)
                )
                if minutes_since_start >= no_show_threshold or eta_overdue:
                    reason = "eta_overdue" if eta_overdue else "no_show_threshold_exceeded"
                    case.state = "resolved_no_show"
                    case.resolved_at = now_utc
                    case.resolution_reason = reason
                    case.escalated_at = case.escalated_at or now_utc
                    case.escalation_reason = reason
                    case.requires_user_attention = True
                    case.user_alert_acked_at = None
                    case.next_check_at = None
                    case.updated_at = now_utc
                    _record_event_idempotent(
                        db,
                        case=case,
                        event_type="no_show_escalated",
                        actor_type="system",
                        idempotency_key=f"no_show:{reason}",
                        meta={
                            "booking_id": booking.id,
                            "reason": reason,
                            "minutes_late": int(round(minutes_since_start)),
                        },
                    )
                    _post_assistant_message(
                        db,
                        tenant_id=case.tenant_id,
                        provider_id=case.provider_id,
                        case_id=case.id,
                        booking_id=booking.id,
                        sender="assistant",
                        text=(
                            f"Booking #{booking.id} is {int(round(minutes_since_start))} minutes past "
                            "start time with no arrival. Would you like to cancel the booking or dismiss?"
                        ),
                        metadata={
                            "reason": reason,
                            "actions": [
                                {
                                    "action": "cancel_booking",
                                    "label": "Cancel Booking",
                                    "style": "danger",
                                },
                                {
                                    "action": "dismiss",
                                    "label": "Dismiss",
                                    "style": "secondary",
                                },
                            ],
                        },
                        requires_alert=True,
                        alert_title="Client No-Show Escalation",
                        alert_severity="urgent",
                    )
                    summary.escalated += 1
                    _clear_case_lease(db, case)
                    db.commit()
                    continue

                # B. Pre-outreach ETA scan: inspect recent inbound SMS in [start - 45m, now]
                if (case.late_nudge_count or 0) == 0:
                    _client_obj, conv_obj, _acct_obj, _guard_reason = _resolve_sms_target(
                        db, case, booking
                    )
                    if conv_obj is not None:
                        scan_since = normalize_to_utc(booking.start_time) - timedelta(
                            minutes=PRE_OUTREACH_ETA_LOOKBACK_MINUTES
                        )
                        ctx = dict(case.context_json or {})
                        last_scanned_id = int(ctx.get("last_processed_inbound_msg_id") or 0)
                        recent_inbound = (
                            db.query(SmsMessage)
                            .filter(
                                SmsMessage.conversation_id == conv_obj.id,
                                SmsMessage.direction == "inbound",
                                SmsMessage.occurred_at >= scan_since,
                                SmsMessage.occurred_at <= now_utc,
                                SmsMessage.id > last_scanned_id,
                            )
                            .order_by(SmsMessage.occurred_at.desc(), SmsMessage.id.desc())
                            .first()
                        )
                        if recent_inbound is not None:
                            _clear_case_lease(db, case)
                            db.commit()
                            await handle_client_workflow_reply(
                                db, conv_obj, recent_inbound, now=now_utc
                            )
                            db.commit()
                            continue

                # C. Determine whether an outreach SMS is due
                nudge_count = int(case.late_nudge_count or 0)
                first_outreach_due = (
                    nudge_count == 0 and minutes_since_start >= grace_minutes
                )
                followup_due = (
                    0 < nudge_count < max_followups
                    and case.last_nudge_at is not None
                    and (now_utc - normalize_to_utc(case.last_nudge_at)).total_seconds()
                    >= followup_interval * 60
                    and case.state
                    in ("awaiting_client_reply", "monitoring", "running_late", "negotiating")
                )

                if not first_outreach_due and not followup_due:
                    _clear_case_lease(db, case)
                    db.commit()
                    continue

                # D. Fail-closed outreach target guard BEFORE calling OpenAI
                _c, _conv, _acct, guard_reason = _resolve_sms_target(db, case, booking)
                if guard_reason is not None:
                    if _fail_case_closed(
                        db,
                        case=case,
                        reason_code=guard_reason,
                        now_utc=now_utc,
                        idempotency_key=f"outreach_failed:nudge_{nudge_count + 1}:{guard_reason}",
                        alert_text=(
                            f"Cannot contact client for booking #{booking.id} "
                            f"({guard_reason}). Please handle manually."
                        ),
                        extra_meta={"stage": f"nudge_{nudge_count + 1}"},
                    ):
                        summary.escalated += 1
                    _clear_case_lease(db, case)
                    db.commit()
                    continue

                # E. Draft first-person SMS via OpenAI OUTSIDE any DB lock (lease is committed)
                provider_name, business_name, client_first, service_name = _display_context(
                    db, booking
                )
                appt_time_label = normalize_to_utc(booking.start_time).strftime("%H:%M UTC")
                scenario = "late_check_in" if nudge_count == 0 else "late_followup"
                try:
                    sms_body = await _draft_first_person_sms(
                        scenario=scenario,
                        provider_name=provider_name,
                        business_name=business_name,
                        client_first_name=client_first,
                        service_name=service_name,
                        appointment_time_label=appt_time_label,
                        minutes_late=int(round(minutes_since_start)),
                        followup_number=nudge_count + 1,
                    )
                except AppointmentWorkflowAIError:
                    if _fail_case_closed(
                        db,
                        case=case,
                        reason_code="ai_draft_failed",
                        now_utc=now_utc,
                        idempotency_key=f"ai_draft_failed:nudge_{nudge_count + 1}",
                        alert_text=(
                            f"Appointment Assistant could not draft a check-in SMS for booking #{booking.id} "
                            "(AI service unavailable). No SMS was sent — please follow up manually."
                        ),
                        extra_meta={"stage": f"nudge_{nudge_count + 1}"},
                    ):
                        summary.escalated += 1
                    _clear_case_lease(db, case)
                    db.commit()
                    continue

                # F. Enqueue SMS transactionally (fail-closed on entitlement/quota/block error)
                stage_key = f"late_nudge_{nudge_count + 1}"
                msg, failure_code = _send_workflow_sms_fail_closed(
                    db,
                    case=case,
                    booking=booking,
                    body=sms_body,
                    stage_key=stage_key,
                    author_type="system",
                )
                if failure_code is not None or msg is None:
                    if _fail_case_closed(
                        db,
                        case=case,
                        reason_code=failure_code or "sms_delivery_unavailable",
                        now_utc=now_utc,
                        idempotency_key=f"outreach_failed:{stage_key}:{failure_code}",
                        alert_text=(
                            f"Failed to send late check-in SMS for booking #{booking.id} "
                            f"({failure_code or 'sms_delivery_unavailable'}). Please follow up manually."
                        ),
                        extra_meta={"stage": stage_key},
                    ):
                        summary.escalated += 1
                else:
                    case.state = "awaiting_client_reply"
                    case.late_nudge_count = nudge_count + 1
                    case.last_nudge_at = now_utc
                    case.next_check_at = now_utc + timedelta(minutes=followup_interval)
                    case.updated_at = now_utc
                    _record_event_idempotent(
                        db,
                        case=case,
                        event_type="late_nudge_sent",
                        actor_type="system",
                        idempotency_key=stage_key,
                        meta={
                            "sms_message_id": msg.id,
                            "nudge_number": case.late_nudge_count,
                        },
                    )
                    _post_assistant_message(
                        db,
                        tenant_id=case.tenant_id,
                        provider_id=case.provider_id,
                        case_id=case.id,
                        booking_id=booking.id,
                        sender="assistant",
                        text=(
                            f"Sent late check-in #{case.late_nudge_count} for booking #{booking.id}: "
                            f"{sms_body}"
                        ),
                        requires_alert=False,
                        emit_sse=False,
                    )
                    summary.late_nudges_sent += 1

                _clear_case_lease(db, case)
                db.commit()
            except Exception:
                db.rollback()
                # Best-effort lease release on unexpected error
                stale = (
                    db.query(AppointmentWorkflowCase)
                    .filter(AppointmentWorkflowCase.id == case.id)
                    .first()
                )
                if stale is not None:
                    stale.lease_until = None
                    db.commit()
                raise

    return summary


def _reply_case_after_model_failure(db: Session, *, case_id: int, conversation_id: int, booking_id: int):
    """Do not overwrite a staff takeover or a reassigned case after an AI failure."""
    case = db.query(AppointmentWorkflowCase).populate_existing().filter(
        AppointmentWorkflowCase.id == case_id
    ).first()
    conversation = db.query(SmsConversation).populate_existing().filter(
        SmsConversation.id == conversation_id
    ).first()
    if (case is None or conversation is None or case.automation_paused
            or case.state in TERMINAL_WORKFLOW_STATES or case.booking_id != booking_id
            or (conversation.state or "").lower() in _HUMAN_TAKEOVER_CONVERSATION_STATES):
        return None
    return case


# Backward-compatible async alias
process_appointment_workflow_checks = process_appointment_workflow_tick


async def handle_client_workflow_reply(
    db: Session, conversation: SmsConversation, inbound_message: SmsMessage,
    now: Optional[datetime] = None,
) -> Optional[AppointmentWorkflowCase]:
    """Retain unbound replies for review whenever a guarded decision cannot run."""
    tenant_id, conversation_id, message_id = conversation.tenant_id, conversation.id, inbound_message.id
    provider_id = conversation.provider_id
    if (message_id is None or inbound_message.tenant_id != tenant_id
            or inbound_message.conversation_id != conversation_id or inbound_message.direction != "inbound"):
        return None
    db.info.pop("workflow_reply_move_committed", None)
    try:
        return await _handle_guarded_client_workflow_reply(db, conversation, inbound_message, now=now)
    except Exception:
        move_already_committed = db.info.get("workflow_reply_move_committed") == message_id
        db.rollback()
        _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                                       message_id=message_id, move_already_committed=move_already_committed,
                                       provider_id=provider_id)
        return None
    finally:
        db.info.pop("workflow_reply_move_committed", None)


async def _handle_guarded_client_workflow_reply(
    db: Session,
    conversation: SmsConversation,
    inbound_message: SmsMessage,
    now: Optional[datetime] = None,
) -> Optional[AppointmentWorkflowCase]:
    """Classify and handle an inbound client SMS for an active appointment workflow case.

    NOTE: Callers MUST commit inbound message persistence BEFORE awaiting this coroutine so
    zero PostgreSQL row locks are held while awaiting OpenAI HTTP responses.
    """
    message_id = inbound_message.id
    raw_body = (getattr(inbound_message, "body", None) or "").strip()
    if not raw_body:
        return None

    # Callers commit the inbound receipt first; this guard never spans a model call.
    tenant_id, client_id, conversation_id = conversation.tenant_id, conversation.client_id, conversation.id
    provider_id, sms_account_id = conversation.provider_id, conversation.sms_account_id
    conversation = _lock_workflow_reply_guard(db, tenant_id=tenant_id, client_id=client_id,
                                              conversation_id=conversation_id, provider_id=provider_id, sms_account_id=sms_account_id, message_id=message_id)
    guarded_message = (db.query(SmsMessage.id).filter(SmsMessage.id == message_id,
        SmsMessage.tenant_id == tenant_id, SmsMessage.conversation_id == conversation_id,
        SmsMessage.direction == "inbound").with_for_update(nowait=True).first())
    if guarded_message is None or _workflow_review_exists(db, tenant_id=tenant_id,
            conversation_id=conversation_id, message_id=message_id):
        return None
    filters = [AppointmentWorkflowCase.conversation_id == conversation.id]
    if conversation.client_id is not None:
        filters.append(
            (AppointmentWorkflowCase.client_id == conversation.client_id)
            & (AppointmentWorkflowCase.provider_id == conversation.provider_id)
        )

    matching_cases = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == conversation.tenant_id,
            AppointmentWorkflowCase.state.notin_(TERMINAL_WORKFLOW_STATES),
            or_(*filters),
        )
        .order_by(AppointmentWorkflowCase.updated_at.desc(), AppointmentWorkflowCase.id.desc())
        .with_for_update(nowait=True)
        .all()
    )
    if not matching_cases:
        return None

    now_utc = normalize_to_utc(now or _utcnow())
    if len(matching_cases) > 1:
        if (conversation.state or "").lower() in _HUMAN_TAKEOVER_CONVERSATION_STATES:
            return None
        conversation.state = "needs-review"
        for ambiguous_case in matching_cases:
            ambiguous_case.automation_paused = True
        _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                                       message_id=message_id)
        db.flush()
        return None
    case = matching_cases[0]
    if case.conversation_id is None:
        case.conversation_id = conversation.id

    booking = (
        db.query(Booking)
        .options(
            selectinload(Booking.client),
            selectinload(Booking.provider),
            selectinload(Booking.service),
        )
        .filter(Booking.id == case.booking_id, Booking.tenant_id == case.tenant_id)
        .first()
    )
    if booking is None or booking.status in TERMINAL_BOOKING_STATUSES:
        return None
    if not _workflow_booking_is_unique(db, conversation=conversation, booking=booking, now_utc=now_utc):
        raise WorkflowReplyGuardUnavailable("multiple bookings")
    if _mentions_other_appointment(db, body=raw_body, booking=booking, case=case):
        raise WorkflowReplyGuardUnavailable("another appointment referenced")
    if (case.context_json or {}).get("last_processed_inbound_msg_id") == message_id:
        _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                                       message_id=message_id)
        return case
    # 1. Arrival check first: if client already checked in via Arrival v2, auto-resolve
    # (EXCEPT for provider_overrun_delay cases while Client B is waiting outside without room details)
    arrival = _active_arrival_session(db, booking.id)
    if arrival is not None and arrival.arrived_at is not None:
        if not (_is_overrun_delay_case(case) and arrival.room_details_sent_at is None):
            return resolve_case_on_arrival(
                db,
                tenant_id=case.tenant_id,
                booking_id=booking.id,
                now=now_utc,
                reason="client_arrived",
                arrival_session_id=arrival.id,
            )

    # 2. Persist phone-scrubbed client reply in context_json (commit before OpenAI)
    scrubbed_reply = redact_phone_numbers(raw_body)
    ctx = dict(case.context_json or {})
    ctx["last_client_reply"] = scrubbed_reply
    ctx["last_processed_inbound_msg_id"] = message_id
    case.context_json = sanitize_mobile_payload(ctx)
    case.updated_at = now_utc

    # 3. Human-takeover or paused guard: record scrubbed note only, zero autonomous SMS
    if (
        case.automation_paused
        or (getattr(conversation, "state", None) or "").lower()
        in _HUMAN_TAKEOVER_CONVERSATION_STATES
    ):
        _post_assistant_message(
            db,
            tenant_id=case.tenant_id,
            provider_id=case.provider_id,
            case_id=case.id,
            booking_id=booking.id,
            sender="system",
            text=f"Client replied while automation is paused/taken-over: {scrubbed_reply}",
            requires_alert=False,
            emit_sse=False,
        )
        db.flush()
        return case

    case_id, booking_id, conversation_id = case.id, booking.id, conversation.id
    booking_start_iso = normalize_to_utc(booking.start_time).isoformat()
    expected_start, expected_end = normalize_to_utc(booking.start_time), normalize_to_utc(booking.end_time)
    expected_case_state = case.state
    offered_slots = list(case.offered_slots_json or [])
    workflow_kind = (case.context_json or {}).get("workflow_kind")
    proposed_start_iso = (
        normalize_to_utc(case.proposed_start_time).isoformat()
        if case.proposed_start_time is not None
        else None
    )
    db.commit()  # Ensure zero DB locks are held during OpenAI HTTP call

    # 4. Classify client reply via OpenAI structured JSON (fail closed on error)
    try:
        classification = await _classify_client_reply(
            client_message=raw_body,
            booking_start_iso=booking_start_iso,
            now_iso=now_utc.isoformat(),
            offered_slots=offered_slots,
            proposed_start_iso=proposed_start_iso,
            workflow_kind=workflow_kind,
        )
    except AppointmentWorkflowAIError:
        conversation = _lock_workflow_reply_guard(db, tenant_id=tenant_id, client_id=client_id, conversation_id=conversation_id, provider_id=provider_id, sms_account_id=sms_account_id, message_id=message_id)
        case = _guarded_model_failure_case(db, conversation=conversation, case_id=case_id,
            booking_id=booking_id, now_utc=now_utc, expected_start=expected_start,
            expected_end=expected_end, expected_offers=offered_slots, expected_state=expected_case_state)
        if case is not None:
            _fail_case_closed(
                db,
                case=case,
                reason_code="ai_classification_failed",
                now_utc=now_utc,
                idempotency_key=f"inbound:{message_id}:ai_classify_fail",
                alert_text=(
                    f"Received reply for booking #{booking.id} ('{scrubbed_reply}'), "
                    "but AI classification failed. Please review and respond manually."
                ),
                extra_meta={"sms_message_id": message_id},
            )
            db.flush()
        return case

    conversation = _lock_workflow_reply_guard(db, tenant_id=tenant_id, client_id=client_id,
                                              conversation_id=conversation_id, provider_id=provider_id, sms_account_id=sms_account_id, message_id=message_id)
    if conversation is None:
        return None
    current_case = db.query(AppointmentWorkflowCase).populate_existing().filter(
        AppointmentWorkflowCase.id == case_id
    ).first()
    if (conversation.state or "").lower() in _HUMAN_TAKEOVER_CONVERSATION_STATES:
        return current_case
    if current_case is None:
        raise WorkflowReplyGuardUnavailable("workflow case removed")
    if current_case.automation_paused or current_case.state in TERMINAL_WORKFLOW_STATES:
        return current_case

    # A second case may have appeared while the classifier was running. Never
    # apply the classification to a guessed booking if the target is unclear.
    matching_cases = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == conversation.tenant_id,
            AppointmentWorkflowCase.state.notin_(TERMINAL_WORKFLOW_STATES),
            or_(*filters),
        )
        .order_by(AppointmentWorkflowCase.updated_at.desc(), AppointmentWorkflowCase.id.desc())
        .with_for_update(nowait=True)
        .all()
    )
    if len(matching_cases) > 1:
        conversation.state = "needs-review"
        for ambiguous_case in matching_cases:
            ambiguous_case.automation_paused = True
        _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                                       message_id=message_id)
        db.flush()
        return None
    if not matching_cases or matching_cases[0].id != case_id:
        raise WorkflowReplyGuardUnavailable("workflow association changed")

    # Re-fetch ORM objects cleanly after async HTTP call
    case = db.query(AppointmentWorkflowCase).populate_existing().filter(AppointmentWorkflowCase.id == case_id).first()
    booking = (
        db.query(Booking).populate_existing()
        .options(
            selectinload(Booking.client),
            selectinload(Booking.provider),
            selectinload(Booking.service),
        )
        .filter(Booking.id == booking_id)
        .first()
    )
    if case is None or booking is None:
        raise WorkflowReplyGuardUnavailable("booking or workflow removed")
    if case.state in TERMINAL_WORKFLOW_STATES:
        return case
    if not _workflow_booking_is_unique(db, conversation=conversation, booking=booking, now_utc=now_utc):
        raise WorkflowReplyGuardUnavailable("multiple bookings")
    # The model call can take long enough for staff to take over, pause the
    # case or change the booking and offers. Never apply stale classification.
    if case.automation_paused or (conversation.state or "").lower() in _HUMAN_TAKEOVER_CONVERSATION_STATES:
        return case
    if (case.state in TERMINAL_WORKFLOW_STATES or booking.status in TERMINAL_BOOKING_STATUSES
            or normalize_to_utc(booking.start_time).isoformat() != booking_start_iso
            or normalize_to_utc(booking.end_time) != expected_end or case.state != expected_case_state
            or list(case.offered_slots_json or []) != offered_slots
            or case.booking_id != booking.id or booking.client_id != conversation.client_id
            or booking.provider_id != conversation.provider_id):
        conversation.state = "needs-review"
        _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                                       message_id=message_id)
        return case

    cfg = get_or_create_operational_settings(db, case.tenant_id)
    intent = classification["intent"]
    eta_minutes = classification["eta_minutes"]
    requested_time_iso = classification["requested_time_iso"]
    chosen_slot_index = classification["chosen_slot_index"]

    # 5. Handle classified intent
    if intent == "arrived":
        # Only the guarded SMS intake path may associate arrival text with a
        # booking. A model inference cannot supply that binding.
        case.automation_paused = True
        case.requires_user_attention = True
        case.user_alert_acked_at = None
        _record_event_idempotent(db, case=case, event_type="arrival_review_required",
            actor_type="system", idempotency_key=f"inbound:{message_id}:arrival_review",
            meta={"sms_message_id": message_id})
        _post_assistant_message(db, tenant_id=case.tenant_id, provider_id=case.provider_id,
            sender="system", requires_alert=True, emit_sse=True,
            text="Please review the arrival SMS and select the appointment manually.",
            metadata={"conversation_id":conversation.id,"message_id":message_id})
        db.flush()
        return case

    if intent == "cancel":
        # NEVER auto-cancel — escalate with 1-tap [Cancel Booking, Keep Slot]
        case.state = "awaiting_user_decision"
        case.requires_user_attention = True
        case.user_alert_acked_at = None
        case.escalated_at = case.escalated_at or now_utc
        case.escalation_reason = "client_requested_cancel"
        case.updated_at = now_utc
        _record_event_idempotent(
            db,
            case=case,
            event_type="cancel_requested",
            actor_type="customer",
            idempotency_key=f"inbound:{message_id}:cancel",
            meta={"sms_message_id": message_id},
        )
        _post_assistant_message(
            db,
            tenant_id=case.tenant_id,
            provider_id=case.provider_id,
            case_id=case.id,
            booking_id=booking.id,
            sender="assistant",
            text=(
                f"Client asked to cancel booking #{booking.id}: \"{scrubbed_reply}\". "
                "Booking was NOT auto-cancelled. Choose an action below."
            ),
            metadata={
                "intent": "cancel",
                "actions": [
                    {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"},
                    {"action": "keep_slot", "label": "Keep Slot", "style": "secondary"},
                ],
            },
            requires_alert=True,
            alert_title="Client Requested Cancellation",
            alert_severity="urgent",
        )
        db.flush()
        return case

    if intent == "decline_delay":
        orig_start = normalize_to_utc(booking.start_time)
        orig_end = normalize_to_utc(booking.end_time)
        ignore_buf = bool(cfg.appointment_ignore_buffer_on_late_reschedule)
        ctx = dict(case.context_json or {})
        raw_free_at = ctx.get("overrun_effective_free_at")
        try:
            effective_free_at = (
                normalize_to_utc(datetime.fromisoformat(str(raw_free_at).replace("Z", "+00:00")))
                if raw_free_at
                else now_utc
            )
        except ValueError:
            effective_free_at = now_utc

        alt_slots = _find_overrun_alternative_slots(
            db,
            booking=booking,
            now_utc=now_utc,
            effective_free_at=effective_free_at,
            ignore_buffers=ignore_buf,
            max_slots=3,
        )
        case.offered_slots_json = alt_slots
        case.updated_at = now_utc
        if alt_slots:
            alt_case_state = case.state
            tenant_obj = db.query(Tenant).filter(Tenant.id == case.tenant_id).first()
            orig_time_label = _format_local_time_label(orig_start, tenant_obj)
            provider_name, business_name, client_first, service_name = _display_context(
                db, booking
            )
            db.commit()  # Commit before OpenAI HTTP call
            try:
                alt_sms = await _draft_first_person_sms(
                    scenario="overrun_offer_alternatives",
                    provider_name=provider_name,
                    business_name=business_name,
                    client_first_name=client_first,
                    service_name=service_name,
                    appointment_time_label=orig_time_label,
                    alternative_slots=alt_slots,
                )
            except AppointmentWorkflowAIError:
                conversation = _lock_workflow_reply_guard(
                    db,
                    tenant_id=tenant_id,
                    client_id=client_id,
                    conversation_id=conversation_id,
                    provider_id=provider_id,
                    sms_account_id=sms_account_id,
                    message_id=message_id,
                )
                case = _guarded_model_failure_case(
                    db,
                    conversation=conversation,
                    case_id=case_id,
                    booking_id=booking_id,
                    now_utc=now_utc,
                    expected_start=orig_start,
                    expected_end=orig_end,
                    expected_offers=alt_slots,
                    expected_state=alt_case_state,
                )
                if case is not None:
                    _fail_case_closed(
                        db,
                        case=case,
                        reason_code="ai_draft_failed",
                        now_utc=now_utc,
                        idempotency_key=f"inbound:{message_id}:decline_alt_draft_fail",
                        alert_text=(
                            f"Client declined delay for booking #{booking.id}, and AI failed to "
                            "draft discreet alternative times SMS. Please handle manually."
                        ),
                    )
                    db.flush()
                return case

            conversation = _lock_workflow_reply_guard(
                db,
                tenant_id=tenant_id,
                client_id=client_id,
                conversation_id=conversation_id,
                provider_id=provider_id,
                sms_account_id=sms_account_id,
                message_id=message_id,
            )
            case = (
                db.query(AppointmentWorkflowCase)
                .populate_existing()
                .filter(AppointmentWorkflowCase.id == case_id)
                .first()
            )
            booking = (
                db.query(Booking)
                .populate_existing()
                .filter(Booking.id == booking_id)
                .first()
            )
            if conversation is not None and case is not None and booking is not None:
                if (
                    not _workflow_booking_is_unique(
                        db, conversation=conversation, booking=booking, now_utc=now_utc
                    )
                    or not _workflow_case_is_unique(
                        db, conversation=conversation, case_id=case_id, booking_id=booking_id
                    )
                ):
                    raise WorkflowReplyGuardUnavailable("multiple bookings")
            if conversation is None or case is None or booking is None:
                raise WorkflowReplyGuardUnavailable("booking or workflow removed during draft")
            if (
                case.automation_paused
                or (conversation.state or "").lower() in _HUMAN_TAKEOVER_CONVERSATION_STATES
            ):
                return None
            if (
                case.state in TERMINAL_WORKFLOW_STATES
                or booking.status in TERMINAL_BOOKING_STATUSES
                or normalize_to_utc(booking.start_time) != orig_start
                or normalize_to_utc(booking.end_time) != orig_end
                or case.state != alt_case_state
                or case.booking_id != booking.id
                or booking.client_id != conversation.client_id
                or booking.provider_id != conversation.provider_id
                or list(case.offered_slots_json or []) != alt_slots
            ):
                conversation.state = "needs-review"
                _queue_unbound_workflow_review(
                    db,
                    tenant_id=tenant_id,
                    conversation_id=conversation_id,
                    message_id=message_id,
                )
                return None

            msg, fail_code = _send_workflow_sms_fail_closed(
                db,
                case=case,
                booking=booking,
                body=alt_sms,
                stage_key=f"overrun_decline_alt:{message_id}",
                author_type="system",
            )
            if fail_code is not None or msg is None:
                _fail_case_closed(
                    db,
                    case=case,
                    reason_code=fail_code or "sms_delivery_unavailable",
                    now_utc=now_utc,
                    idempotency_key=f"inbound:{message_id}:decline_alt_sms_fail",
                    alert_text=(
                        f"Client declined delay for booking #{booking.id}: failed to send "
                        f"alternative slots SMS ({fail_code or 'sms_delivery_unavailable'})."
                    ),
                )
                db.flush()
                return case

            case.state = "negotiating"
            case.proposed_start_time = None
            case.proposed_end_time = None
            arrival_b = _active_arrival_session(db, booking.id)
            if arrival_b is not None:
                _mirror_workflow_sms_to_arrival_chat(
                    db,
                    arrival=arrival_b,
                    tenant_id=case.tenant_id,
                    body=alt_sms,
                    now_utc=now_utc,
                )
            actions = [
                {
                    "action": "accept_slot",
                    "slot_index": s["index"],
                    "label": f"Move to {s['label']}",
                    "style": "primary",
                }
                for s in alt_slots
            ]
            actions.extend(
                [
                    {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"},
                    {"action": "dismiss", "label": "Dismiss", "style": "secondary"},
                ]
            )
            should_escalate = bool(cfg.appointment_escalate_on_conflict)
            case.requires_user_attention = should_escalate
            if should_escalate:
                case.user_alert_acked_at = None
                case.escalated_at = case.escalated_at or now_utc
                case.escalation_reason = "overrun_delay_declined_alternatives_offered"
            _record_event_idempotent(
                db,
                case=case,
                event_type="overrun_alternatives_offered",
                actor_type="system",
                idempotency_key=f"inbound:{message_id}:decline_alternatives",
                meta={"sms_message_id": msg.id, "slot_count": len(alt_slots)},
            )
            _post_assistant_message(
                db,
                tenant_id=case.tenant_id,
                provider_id=case.provider_id,
                case_id=case.id,
                booking_id=booking.id,
                sender="assistant",
                text=(
                    f"Client declined delay for booking #{booking.id}. "
                    f"Offered {len(alt_slots)} alternative time(s)."
                ),
                metadata={"intent": intent, "offered_slots": alt_slots, "actions": actions},
                requires_alert=should_escalate,
                alert_title="Reschedule Conflict — Alternatives Offered",
                alert_severity="urgent" if should_escalate else "normal",
            )
            db.flush()
            return case

        # No alternative slots available -> fail closed to operator decision, zero SMS sent
        case.state = "awaiting_user_decision"
        case.requires_user_attention = True
        case.user_alert_acked_at = None
        case.escalated_at = case.escalated_at or now_utc
        case.escalation_reason = "overrun_delay_declined_no_slots"
        case.updated_at = now_utc
        _record_event_idempotent(
            db,
            case=case,
            event_type="overrun_delay_declined_no_slots",
            actor_type="customer",
            idempotency_key=f"inbound:{message_id}:decline_no_slots",
            meta={"booking_id": booking.id, "sms_message_id": message_id},
        )
        _post_assistant_message(
            db,
            tenant_id=case.tenant_id,
            provider_id=case.provider_id,
            case_id=case.id,
            booking_id=booking.id,
            sender="assistant",
            text=(
                f"Client declined the proposed delay for booking #{booking.id} and no "
                "conflict-free same-day alternatives are available. Choose an action below."
            ),
            metadata={
                "intent": intent,
                "actions": [
                    {"action": "keep_slot", "label": "Keep Slot", "style": "secondary"},
                    {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"},
                    {"action": "dismiss", "label": "Dismiss", "style": "secondary"},
                ],
            },
            requires_alert=True,
            alert_title="Reschedule Conflict — No Slots Available",
            alert_severity="urgent",
        )
        db.flush()
        return case

    if intent in ("running_late", "accept_alternative", "accept_delay"):
        orig_start = normalize_to_utc(booking.start_time)
        orig_end = normalize_to_utc(booking.end_time)
        duration = orig_end - orig_start
        is_overrun_case = _is_overrun_delay_case(case)

        proposed_start: Optional[datetime] = None
        proposed_end: Optional[datetime] = None

        if intent == "accept_delay":
            if case.proposed_start_time is not None and case.proposed_end_time is not None:
                proposed_start = normalize_to_utc(case.proposed_start_time)
                proposed_end = normalize_to_utc(case.proposed_end_time)

        if intent == "accept_alternative" and offered_slots:
            if chosen_slot_index is None and len(offered_slots) > 1:
                _queue_unbound_workflow_review(db, tenant_id=tenant_id,
                    conversation_id=conversation_id, message_id=message_id)
                return None
            idx = chosen_slot_index if chosen_slot_index is not None else 0
            if 0 <= idx < len(offered_slots):
                slot_choice = offered_slots[idx]
                proposed_start = normalize_to_utc(datetime.fromisoformat(slot_choice["start_time"]))
                proposed_end = normalize_to_utc(datetime.fromisoformat(slot_choice["end_time"]))

        if proposed_start is None and requested_time_iso:
            try:
                proposed_start = normalize_to_utc(datetime.fromisoformat(requested_time_iso))
                proposed_end = proposed_start + duration
            except ValueError:
                proposed_start = None

        if proposed_start is None and eta_minutes is not None:
            case.reported_eta_minutes = eta_minutes
            case.reported_eta_at = now_utc
            case.expected_arrival_at = now_utc + timedelta(minutes=eta_minutes)
            proposed_start = _ceil_15m(now_utc + timedelta(minutes=eta_minutes))
            proposed_end = proposed_start + duration

        if proposed_start is not None and proposed_end is not None:
            case.proposed_start_time = proposed_start
            case.proposed_end_time = proposed_end

        if (
            (bool(cfg.appointment_auto_reschedule_enabled) or intent == "accept_delay")
            and proposed_start is not None
            and proposed_end is not None
        ):
            ignore_buf = bool(cfg.appointment_ignore_buffer_on_late_reschedule)
            try:
                reschedule_booking_atomically(
                    db,
                    tenant_id=case.tenant_id,
                    booking_id=booking.id,
                    new_start=proposed_start,
                    new_end=proposed_end,
                    actor_type="system",
                    notify_client=False,
                    ignore_buffers=ignore_buf,
                    keep_monitoring=True,
                )
            except AppointmentWorkflowConflictError:
                # Slot conflict -> find up to 3 same-day alternative slots & negotiate
                if is_overrun_case:
                    raw_free_at = (case.context_json or {}).get("overrun_effective_free_at")
                    try:
                        effective_free_at = (
                            normalize_to_utc(
                                datetime.fromisoformat(str(raw_free_at).replace("Z", "+00:00"))
                            )
                            if raw_free_at
                            else now_utc
                        )
                    except ValueError:
                        effective_free_at = now_utc
                    alt_slots = _find_overrun_alternative_slots(
                        db,
                        booking=booking,
                        now_utc=now_utc,
                        effective_free_at=effective_free_at,
                        ignore_buffers=ignore_buf,
                        max_slots=3,
                    )
                else:
                    alt_slots = _find_alternative_slots(
                        db,
                        booking=booking,
                        now_utc=now_utc,
                        ignore_buffers=ignore_buf,
                        max_slots=3,
                    )
                case.offered_slots_json = alt_slots
                case.updated_at = now_utc
                if alt_slots:
                    alt_case_state = case.state
                    tenant_obj = (
                        db.query(Tenant).filter(Tenant.id == case.tenant_id).first()
                        if is_overrun_case
                        else None
                    )
                    orig_time_label = (
                        _format_local_time_label(orig_start, tenant_obj)
                        if is_overrun_case
                        else orig_start.strftime("%H:%M UTC")
                    )
                    provider_name, business_name, client_first, service_name = _display_context(
                        db, booking
                    )
                    db.commit()  # Commit before OpenAI HTTP call
                    try:
                        alt_sms = await _draft_first_person_sms(
                            scenario="overrun_offer_alternatives" if is_overrun_case else "offer_alternatives",
                            provider_name=provider_name,
                            business_name=business_name,
                            client_first_name=client_first,
                            service_name=service_name,
                            appointment_time_label=orig_time_label,
                            alternative_slots=alt_slots,
                        )
                    except AppointmentWorkflowAIError:
                        conversation = _lock_workflow_reply_guard(db, tenant_id=tenant_id, client_id=client_id, conversation_id=conversation_id, provider_id=provider_id, sms_account_id=sms_account_id, message_id=message_id)
                        case = _guarded_model_failure_case(db, conversation=conversation, case_id=case_id,
                            booking_id=booking_id, now_utc=now_utc, expected_start=orig_start,
                            expected_end=orig_end, expected_offers=alt_slots, expected_state=alt_case_state)
                        if case is not None:
                            _fail_case_closed(
                                db,
                                case=case,
                                reason_code="ai_draft_failed",
                                now_utc=now_utc,
                                idempotency_key=f"inbound:{message_id}:alt_draft_fail",
                                alert_text=(
                                    f"Requested reschedule for booking #{booking.id} conflicted, "
                                    "and AI failed to draft alternative times SMS. Please handle manually."
                                ),
                            )
                            db.flush()
                        return case

                    conversation = _lock_workflow_reply_guard(db, tenant_id=tenant_id, client_id=client_id, conversation_id=conversation_id, provider_id=provider_id, sms_account_id=sms_account_id, message_id=message_id)
                    case = db.query(AppointmentWorkflowCase).populate_existing().filter(AppointmentWorkflowCase.id == case_id).first()
                    booking = db.query(Booking).populate_existing().filter(Booking.id == booking_id).first()
                    if conversation is not None and case is not None and booking is not None:
                        if (not _workflow_booking_is_unique(db, conversation=conversation, booking=booking, now_utc=now_utc)
                                or not _workflow_case_is_unique(db, conversation=conversation, case_id=case_id, booking_id=booking_id)):
                            raise WorkflowReplyGuardUnavailable("multiple bookings")
                    if conversation is None or case is None or booking is None:
                        raise WorkflowReplyGuardUnavailable("booking or workflow removed during draft")
                    if case.automation_paused or (conversation.state or "").lower() in _HUMAN_TAKEOVER_CONVERSATION_STATES:
                        return None
                    if (case.state in TERMINAL_WORKFLOW_STATES
                            or booking.status in TERMINAL_BOOKING_STATUSES
                            or normalize_to_utc(booking.start_time) != orig_start
                            or normalize_to_utc(booking.end_time) != orig_end
                            or case.state != alt_case_state
                            or case.booking_id != booking.id
                            or booking.client_id != conversation.client_id
                            or booking.provider_id != conversation.provider_id
                            or list(case.offered_slots_json or []) != alt_slots):
                        conversation.state = "needs-review"
                        _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                                                       message_id=message_id)
                        return None
                    case = db.query(AppointmentWorkflowCase).filter(AppointmentWorkflowCase.id == case.id).first()
                    booking = db.query(Booking).filter(Booking.id == booking.id).first()
                    if case is None or booking is None:
                        return case

                    msg, fail_code = _send_workflow_sms_fail_closed(
                        db,
                        case=case,
                        booking=booking,
                        body=alt_sms,
                        stage_key=f"offer_alternatives:{message_id}",
                        author_type="system",
                    )
                    if fail_code is not None or msg is None:
                        _fail_case_closed(
                            db,
                            case=case,
                            reason_code=fail_code or "sms_delivery_unavailable",
                            now_utc=now_utc,
                            idempotency_key=f"inbound:{message_id}:alt_sms_fail",
                            alert_text=(
                                f"Conflict for booking #{booking.id}: failed to send alternative slots SMS "
                                f"({fail_code or 'sms_delivery_unavailable'})."
                            ),
                        )
                        db.flush()
                        return case

                    case.state = "negotiating"
                    if is_overrun_case:
                        arrival_b = _active_arrival_session(db, booking.id)
                        if arrival_b is not None:
                            _mirror_workflow_sms_to_arrival_chat(
                                db,
                                arrival=arrival_b,
                                tenant_id=case.tenant_id,
                                body=alt_sms,
                                now_utc=now_utc,
                            )
                    actions = [
                        {
                            "action": "accept_slot",
                            "slot_index": s["index"],
                            "label": f"Move to {s['label']}",
                            "style": "primary",
                        }
                        for s in alt_slots
                    ]
                    actions.append(
                        {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"}
                    )
                    actions.append(
                        {"action": "dismiss", "label": "Dismiss", "style": "secondary"}
                    )
                    should_escalate = bool(cfg.appointment_escalate_on_conflict)
                    case.requires_user_attention = should_escalate
                    if should_escalate:
                        case.user_alert_acked_at = None
                        case.escalated_at = case.escalated_at or now_utc
                        case.escalation_reason = (
                            "overrun_conflict_alternatives_offered"
                            if is_overrun_case
                            else "reschedule_conflict_alternatives_offered"
                        )
                    _record_event_idempotent(
                        db,
                        case=case,
                        event_type="overrun_alternatives_offered" if is_overrun_case else "alternatives_offered",
                        actor_type="system",
                        idempotency_key=f"inbound:{message_id}:alternatives",
                        meta={
                            "sms_message_id": msg.id,
                            "slot_count": len(alt_slots),
                        },
                    )
                    _post_assistant_message(
                        db,
                        tenant_id=case.tenant_id,
                        provider_id=case.provider_id,
                        case_id=case.id,
                        booking_id=booking.id,
                        sender="assistant",
                        text=(
                            f"Booking #{booking.id} reschedule conflicted. "
                            f"Offered {len(alt_slots)} alternative time(s) to the client."
                        ),
                        metadata={"intent": intent, "offered_slots": alt_slots, "actions": actions},
                        requires_alert=should_escalate,
                        alert_title="Reschedule Conflict — Alternatives Offered",
                        alert_severity="urgent" if should_escalate else "normal",
                    )
                    db.flush()
                    return case
                else:
                    case.state = "awaiting_user_decision"
                    case.requires_user_attention = True
                    case.user_alert_acked_at = None
                    case.escalated_at = case.escalated_at or now_utc
                    case.escalation_reason = (
                        "overrun_conflict_no_slots"
                        if is_overrun_case
                        else "reschedule_conflict_no_slots"
                    )
                    _record_event_idempotent(
                        db,
                        case=case,
                        event_type="overrun_conflict_no_slots" if is_overrun_case else "reschedule_conflict_no_slots",
                        actor_type="system",
                        idempotency_key=f"inbound:{message_id}:no_slots",
                        meta={"booking_id": booking.id},
                    )
                    _post_assistant_message(
                        db,
                        tenant_id=case.tenant_id,
                        provider_id=case.provider_id,
                        case_id=case.id,
                        booking_id=booking.id,
                        sender="assistant",
                        text=(
                            f"Booking #{booking.id} reschedule conflicted and no same-day "
                            "alternative slots are available. Choose an action below."
                        ),
                        metadata={
                            "intent": intent,
                            "actions": [
                                {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"},
                                {"action": "keep_slot", "label": "Keep Slot", "style": "secondary"},
                            ],
                        },
                        requires_alert=True,
                        alert_title="Reschedule Conflict — No Slots Available",
                        alert_severity="urgent",
                    )
                    db.flush()
                    return case

            # Autonomous reschedule succeeded! Clear overrun flag if applicable, then draft & send confirmation SMS
            if is_overrun_case:
                ctx_done = dict(case.context_json or {})
                ctx_done.pop("workflow_kind", None)
                ctx_done["overrun_juggle_completed"] = True
                case.context_json = sanitize_mobile_payload(ctx_done)

            arrival_link = _get_active_arrival_link(
                db, tenant_id=case.tenant_id, booking_id=booking.id
            )
            provider_name, business_name, client_first, service_name = _display_context(
                db, booking
            )
            tenant_obj = (
                db.query(Tenant).filter(Tenant.id == case.tenant_id).first()
                if is_overrun_case
                else None
            )
            new_time_label = (
                _format_local_time_label(proposed_start, tenant_obj)
                if is_overrun_case
                else proposed_start.strftime("%H:%M UTC")
            )
            orig_time_label = (
                _format_local_time_label(orig_start, tenant_obj)
                if is_overrun_case
                else orig_start.strftime("%H:%M UTC")
            )
            confirm_case_state = case.state
            confirm_offered_slots = list(case.offered_slots_json or [])
            pending_notice = _post_assistant_message(
                db,
                tenant_id=tenant_id,
                provider_id=provider_id,
                case_id=case.id if case is not None else None,
                booking_id=booking_id,
                text=(f"Booking #{booking_id} was rescheduled to {new_time_label}. "
                      "Customer confirmation is pending; please check if it is not sent."),
                metadata={"kind": "reschedule_confirmation_pending"},
                requires_alert=True, alert_title="Appointment Assistant Needs Attention",
            )
            pending_notice_id = pending_notice.id
            db.commit()  # Move and durable follow-up commit together before awaiting OpenAI
            db.info["workflow_reply_move_committed"] = message_id

            try:
                confirm_sms = await _draft_first_person_sms(
                    scenario="reschedule_confirmation",
                    provider_name=provider_name,
                    business_name=business_name,
                    client_first_name=client_first,
                    service_name=service_name,
                    appointment_time_label=orig_time_label,
                    new_time_label=new_time_label,
                    arrival_link=arrival_link,
                )
            except AppointmentWorkflowAIError:
                conversation = _lock_workflow_reply_guard(db, tenant_id=tenant_id, client_id=client_id, conversation_id=conversation_id, provider_id=provider_id, sms_account_id=sms_account_id, message_id=message_id)
                case = _guarded_model_failure_case(db, conversation=conversation, case_id=case_id,
                    booking_id=booking_id, now_utc=now_utc, expected_start=proposed_start,
                    expected_end=proposed_end, expected_offers=confirm_offered_slots,
                    expected_state=confirm_case_state)
                if case is not None:
                    _fail_case_closed(
                        db,
                        case=case,
                        reason_code="ai_draft_failed",
                        now_utc=now_utc,
                        idempotency_key=f"inbound:{message_id}:confirm_draft_fail",
                        alert_text=(
                            f"Booking #{booking.id} was rescheduled to {new_time_label}, "
                            "but AI failed to draft the confirmation SMS. Please text the client manually."
                        ),
                    )
                    db.flush()
                else:
                    _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                        message_id=message_id, move_already_committed=True, provider_id=provider_id)
                return case

            conversation = _lock_workflow_reply_guard(db, tenant_id=tenant_id, client_id=client_id, conversation_id=conversation_id, provider_id=provider_id, sms_account_id=sms_account_id, message_id=message_id)
            case = db.query(AppointmentWorkflowCase).populate_existing().filter(AppointmentWorkflowCase.id == case_id).first()
            booking = db.query(Booking).populate_existing().filter(Booking.id == booking_id).first()
            if conversation is not None and case is not None and booking is not None:
                if (not _workflow_booking_is_unique(db, conversation=conversation, booking=booking, now_utc=now_utc)
                        or not _workflow_case_is_unique(db, conversation=conversation, case_id=case_id, booking_id=booking_id)):
                    raise WorkflowReplyGuardUnavailable("multiple bookings")
            if conversation is None or case is None or booking is None:
                _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                    message_id=message_id, move_already_committed=True, provider_id=provider_id)
                return case
            if case.automation_paused or (conversation.state or "").lower() in _HUMAN_TAKEOVER_CONVERSATION_STATES:
                _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                    message_id=message_id, move_already_committed=True, provider_id=provider_id)
                return None
            if (case.state in TERMINAL_WORKFLOW_STATES
                    or booking.status in TERMINAL_BOOKING_STATUSES
                    or normalize_to_utc(booking.start_time) != proposed_start
                    or normalize_to_utc(booking.end_time) != proposed_end
                    or case.state != confirm_case_state
                    or list(case.offered_slots_json or []) != confirm_offered_slots
                    or case.booking_id != booking.id
                    or booking.client_id != conversation.client_id
                    or booking.provider_id != conversation.provider_id):
                _queue_unbound_workflow_review(db, tenant_id=tenant_id, conversation_id=conversation_id,
                    message_id=message_id, move_already_committed=True, provider_id=provider_id)
                return None
            case = db.query(AppointmentWorkflowCase).filter(AppointmentWorkflowCase.id == case.id).first()
            booking = db.query(Booking).filter(Booking.id == booking.id).first()
            if case is None or booking is None:
                return case

            msg, fail_code = _send_workflow_sms_fail_closed(
                db,
                case=case,
                booking=booking,
                body=confirm_sms,
                stage_key=f"reschedule_confirm:{message_id}",
                author_type="system",
            )
            if fail_code is not None or msg is None:
                _fail_case_closed(
                    db,
                    case=case,
                    reason_code=fail_code or "sms_delivery_unavailable",
                    now_utc=now_utc,
                    idempotency_key=f"inbound:{message_id}:confirm_sms_fail",
                    alert_text=(
                        f"Booking #{booking.id} was rescheduled to {new_time_label}, "
                        f"but confirmation SMS failed ({fail_code or 'sms_delivery_unavailable'})."
                    ),
                )
                db.flush()
                return case

            if is_overrun_case:
                arrival_b = _active_arrival_session(db, booking.id)
                if arrival_b is not None:
                    _mirror_workflow_sms_to_arrival_chat(
                        db,
                        arrival=arrival_b,
                        tenant_id=case.tenant_id,
                        body=confirm_sms,
                        now_utc=now_utc,
                    )

            pending_notice = db.query(AppointmentAssistantMessage).filter(
                AppointmentAssistantMessage.id == pending_notice_id,
                AppointmentAssistantMessage.tenant_id == tenant_id,
            ).first()
            if pending_notice is not None:
                pending_notice.text = (
                    f"Booking #{booking_id} was rescheduled to {new_time_label}. "
                    "Confirmation SMS is queued; check its delivery status and follow up if needed."
                )
                pending_notice.metadata_json = {"kind": "reschedule_confirmation_pending", "sms_message_id": msg.id}
                sms_meta = dict(msg.ai_metadata or {})
                sms_meta["workflow_confirmation_notice_id"] = pending_notice_id
                msg.ai_metadata = sms_meta
            _record_event_idempotent(
                db,
                case=case,
                event_type="auto_rescheduled_confirmation_queued",
                actor_type="system",
                idempotency_key=f"inbound:{message_id}:auto_rescheduled",
                meta={
                    "booking_id": booking.id,
                    "sms_message_id": msg.id,
                    "new_start": proposed_start.isoformat(),
                },
            )
            _post_assistant_message(
                db,
                tenant_id=case.tenant_id,
                provider_id=case.provider_id,
                case_id=case.id,
                booking_id=booking.id,
                sender="assistant",
                text=(
                    f"Autonomously rescheduled booking #{booking.id} to {new_time_label} "
                    "and queued a confirmation SMS to the client; delivery is not yet confirmed."
                ),
                metadata={"intent": intent, "new_start": proposed_start.isoformat()},
                requires_alert=False,
                alert_title="Booking Rescheduled for Late Client",
                alert_severity="normal",
            )
            db.flush()
            return case

        # Auto-reschedule disabled or no concrete time -> escalate for operator decision
        case.state = "awaiting_user_decision"
        case.requires_user_attention = True
        case.user_alert_acked_at = None
        case.escalated_at = case.escalated_at or now_utc
        case.escalation_reason = "manual_reschedule_required"
        case.updated_at = now_utc
        actions = []
        if proposed_start is not None:
            actions.append(
                {
                    "action": "approve_reschedule",
                    "label": f"Move to {proposed_start.strftime('%H:%M UTC')}",
                    "style": "primary",
                }
            )
        actions.extend(
            [
                {"action": "keep_slot", "label": "Keep Slot", "style": "secondary"},
                {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"},
            ]
        )
        _post_assistant_message(
            db,
            tenant_id=case.tenant_id,
            provider_id=case.provider_id,
            case_id=case.id,
            booking_id=booking.id,
            sender="assistant",
            text=(
                f"Client is running late for booking #{booking.id}: \"{scrubbed_reply}\". "
                "Please choose how to proceed."
            ),
            metadata={"intent": intent, "actions": actions},
            requires_alert=True,
            alert_title="Client Running Late — Decision Needed",
            alert_severity="urgent",
        )
        db.flush()
        return case

    # intent == "unclear"
    case.state = "awaiting_user_decision"
    case.requires_user_attention = True
    case.user_alert_acked_at = None
    case.escalated_at = case.escalated_at or now_utc
    case.escalation_reason = "client_reply_unclear"
    case.updated_at = now_utc
    _record_event_idempotent(
        db,
        case=case,
        event_type="client_reply_unclear",
        actor_type="customer",
        idempotency_key=f"inbound:{message_id}:unclear",
        meta={"sms_message_id": message_id},
    )
    _post_assistant_message(
        db,
        tenant_id=case.tenant_id,
        provider_id=case.provider_id,
        case_id=case.id,
        booking_id=booking.id,
        sender="assistant",
        text=(
            f"Client sent an unclear reply for booking #{booking.id}: \"{scrubbed_reply}\". "
            "Please review and choose an action."
        ),
        metadata={
            "intent": "unclear",
            "actions": [
                {"action": "keep_slot", "label": "Keep Slot", "style": "secondary"},
                {"action": "cancel_booking", "label": "Cancel Booking", "style": "danger"},
                {"action": "dismiss", "label": "Dismiss", "style": "secondary"},
            ],
        },
        requires_alert=True,
        alert_title="Unclear Client Reply — Review Needed",
        alert_severity="urgent",
    )
    db.flush()
    return case


# Legacy alias kept for imports if referenced elsewhere
handle_inbound_sms_for_workflow = handle_client_workflow_reply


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
    ignore_buffers: bool = False,
    keep_monitoring: bool = False,
) -> Booking:
    """Atomically reschedule a confirmed booking while preserving ``BookingStatus.CONFIRMED``.

    - ``ignore_buffers=True`` passes ``operational_window_start=new_start_utc,
      operational_window_end=new_end_utc`` ONLY when ``booking.service_mode != "out_call"``
      (preserving out-call travel windows).
    - Resets active ``SmsArrivalSession`` expiry/timers.
    - Publishes ``calendar_refresh`` on ``arrival_event_broker`` (NEVER emits ``booking_rescheduled``
      as an alert).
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

    provider = (
        db.query(Provider)
        .filter(Provider.id == booking.provider_id, Provider.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if provider is None:
        raise AppointmentWorkflowNotFoundError("Provider not found in active tenant.")

    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    tenant_tz = resolve_tenant_timezone(tenant)
    orig_start_utc = normalize_to_utc(booking.start_time)
    orig_end_utc = normalize_to_utc(booking.end_time)
    orig_local_date = orig_start_utc.astimezone(tenant_tz).date()
    new_local_date = new_start_utc.astimezone(tenant_tz).date()
    orig_status = booking.status

    raw_mode = getattr(booking, "service_mode", None)
    service_mode_str = getattr(raw_mode, "value", raw_mode) or "in_call"
    is_outcall = service_mode_str == "out_call"
    apply_buffer_override = bool(ignore_buffers) and not is_outcall

    try:
        with db.begin_nested():
            if not apply_buffer_override:
                booking = BookingCommandService.reschedule_booking(
                    db,
                    tenant_id=tenant_id,
                    booking_id=booking_id,
                    new_start=new_start_utc,
                    new_end=new_end_utc,
                    scoped_provider_id=provider_id,
                    preserve_confirmed_or_pending=False,
                    target_status=BookingStatus.CONFIRMED,
                    check_blocked_time=True,
                    ignore_buffers=False,
                    actor_user_id=actor_user_id,
                    source=f"workflow_{actor_type}",
                )
                recalculate_provider_itinerary(
                    db, provider_id=booking.provider_id, target_date=new_local_date
                )
                if orig_local_date != new_local_date:
                    recalculate_provider_itinerary(
                        db, provider_id=booking.provider_id, target_date=orig_local_date
                    )
            else:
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

                booking.status = BookingStatus.CONFIRMED
                slot_allocation_service.reschedule_allocations_for_booking(
                    db,
                    booking=booking,
                    new_start=new_start_utc,
                    new_end=new_end_utc,
                    buffer_before=0,
                    buffer_after=0,
                    operational_window_start=new_start_utc,
                    operational_window_end=new_end_utc,
                )
                scheduling_service.release_resources(db, booking=booking, commit=False)
                scheduling_service.allocate_resources(db, booking=booking, commit=False)

                # Under apply_buffer_override=True (in_call ignore_buffers), slot allocations on
                # new_local_date intentionally omit service buffers; running recalculate_provider_itinerary
                # on new_local_date would re-expand buffers and collide with adjacent bookings.
                # Only recalculate orig_local_date when the booking moved across local calendar days.
                if orig_local_date != new_local_date:
                    recalculate_provider_itinerary(
                        db, provider_id=booking.provider_id, target_date=orig_local_date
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
    except BookingValidationError as exc:
        raise AppointmentWorkflowValidationError(str(exc)) from None
    except (BookingNotFoundError, BookingPermissionError) as exc:
        raise AppointmentWorkflowNotFoundError(str(exc)) from None
    except BookingCommandError as exc:
        raise AppointmentWorkflowConflictError(str(exc)) from None
    except IntegrityError as exc:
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

    now_utc = _utcnow()
    _reset_arrival_session_timers_for_reschedule(
        db, booking=booking, new_end_utc=new_end_utc, now_utc=now_utc
    )

    case = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == tenant_id,
            AppointmentWorkflowCase.booking_id == booking.id,
        )
        .first()
    )
    if case is not None:
        if keep_monitoring:
            cfg = get_or_create_operational_settings(db, tenant_id)
            grace = max(1, int(cfg.appointment_grace_minutes or 5))
            case.state = "monitoring"
            case.monitored_start_time = new_start_utc
            case.late_nudge_count = 0
            case.last_nudge_at = None
            case.proposed_start_time = None
            case.proposed_end_time = None
            case.offered_slots_json = None
            case.requires_user_attention = False
            case.user_alert_acked_at = now_utc
            case.resolved_at = None
            case.resolution_reason = None
            case.next_check_at = new_start_utc + timedelta(minutes=grace)
            case.updated_at = now_utc
        else:
            case.state = "resolved"
            case.resolved_at = now_utc
            case.resolution_reason = "rescheduled"
            case.requires_user_attention = False
            case.user_alert_acked_at = now_utc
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
                "ignore_buffers_applied": apply_buffer_override,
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

    _publish_workflow_tenant_event(db,
        tenant_id,
        "calendar_refresh",
        {"booking_id": booking.id},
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


async def execute_user_case_action(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    action: str,
    actor_user_id: int,
    provider_id: Optional[int] = None,
    slot_index: Optional[int] = None,
    new_start: Optional[datetime] = None,
    new_end: Optional[datetime] = None,
) -> AppointmentWorkflowCase:
    """Execute a 1-tap operator action on a workflow case (cancel_booking, dismiss, keep_slot,
    approve_reschedule, accept_slot).
    """
    case = _get_scoped_case(
        db, tenant_id=tenant_id, case_id=case_id, provider_id=provider_id
    )
    norm_action = (action or "").strip().lower()
    now_utc = _utcnow()

    if norm_action == "cancel_booking":
        try:
            booking = BookingCommandService.transition_status(
                db,
                tenant_id=tenant_id,
                booking_id=case.booking_id,
                target_status=BookingStatus.CANCELLED,
                actor_user_id=actor_user_id,
                reason="cancelled_by_operator",
                source="appointment_workflow",
            )
        except BookingNotFoundError as exc:
            raise AppointmentWorkflowNotFoundError(str(exc)) from None
        except BookingCommandError as exc:
            raise AppointmentWorkflowConflictError(str(exc)) from None

        # Resolve case & clear alerts
        case.state = "resolved"
        case.resolved_at = now_utc
        case.resolution_reason = "cancelled_by_operator"
        case.requires_user_attention = False
        case.user_alert_acked_at = now_utc
        case.next_check_at = None
        case.lease_until = None
        case.updated_at = now_utc

        _record_event_idempotent(
            db,
            case=case,
            event_type="booking_cancelled_by_operator",
            actor_type="staff",
            actor_user_id=actor_user_id,
            idempotency_key=f"cancel_booking:{uuid.uuid4()}",
            meta={"booking_id": booking.id},
        )
        _post_assistant_message(
            db,
            tenant_id=tenant_id,
            provider_id=case.provider_id,
            case_id=case.id,
            booking_id=booking.id,
            sender="system",
            text=f"Booking #{booking.id} was cancelled and slot/arrival link released.",
            requires_alert=False,
            emit_sse=False,
        )
        arrival_event_broker.publish_tenant_event(
            tenant_id, "calendar_refresh", {"booking_id": booking.id}
        )
        arrival_event_broker.publish_tenant_event(
            tenant_id,
            "appointment_workflow_alert_acked",
            {
                "caseId": case.id,
                "bookingId": booking.id,
                "targetAlertId": f"workflow:{case.id}",
            },
        )
        db.flush()
        return case

    if norm_action in ("dismiss", "keep_slot"):
        case.state = "resolved"
        case.resolved_at = now_utc
        case.resolution_reason = norm_action
        case.requires_user_attention = False
        case.user_alert_acked_at = now_utc
        case.next_check_at = None
        case.lease_until = None
        case.updated_at = now_utc

        _record_event_idempotent(
            db,
            case=case,
            event_type=f"operator_{norm_action}",
            actor_type="staff",
            actor_user_id=actor_user_id,
            idempotency_key=f"{norm_action}:{uuid.uuid4()}",
            meta={"action": norm_action},
        )
        _post_assistant_message(
            db,
            tenant_id=tenant_id,
            provider_id=case.provider_id,
            case_id=case.id,
            booking_id=case.booking_id,
            sender="system",
            text=(
                f"Operator chose '{norm_action.replace('_', ' ')}' for booking #{case.booking_id}."
            ),
            requires_alert=False,
            emit_sse=False,
        )
        arrival_event_broker.publish_tenant_event(
            tenant_id,
            "appointment_workflow_alert_acked",
            {
                "caseId": case.id,
                "bookingId": case.booking_id,
                "targetAlertId": f"workflow:{case.id}",
            },
        )
        db.flush()
        return case

    if norm_action in ("approve_reschedule", "accept_slot"):
        target_start = new_start
        target_end = new_end
        if target_start is None or target_end is None:
            if slot_index is not None and case.offered_slots_json:
                slots = list(case.offered_slots_json)
                if 0 <= slot_index < len(slots):
                    target_start = datetime.fromisoformat(slots[slot_index]["start_time"])
                    target_end = datetime.fromisoformat(slots[slot_index]["end_time"])
        if target_start is None or target_end is None:
            target_start = case.proposed_start_time
            target_end = case.proposed_end_time
        if target_start is None or target_end is None:
            raise AppointmentWorkflowValidationError(
                "No proposed or selected slot time available to reschedule."
            )

        cfg = get_or_create_operational_settings(db, tenant_id)
        reschedule_booking_atomically(
            db,
            tenant_id=tenant_id,
            booking_id=case.booking_id,
            new_start=target_start,
            new_end=target_end,
            actor_user_id=actor_user_id,
            actor_type="staff",
            notify_client=False,
            provider_id=provider_id,
            ignore_buffers=bool(cfg.appointment_ignore_buffer_on_late_reschedule),
            keep_monitoring=True,
        )
        _post_assistant_message(
            db,
            tenant_id=tenant_id,
            provider_id=case.provider_id,
            case_id=case.id,
            booking_id=case.booking_id,
            sender="system",
            text=(
                f"Operator approved reschedule for booking #{case.booking_id} to "
                f"{normalize_to_utc(target_start).strftime('%H:%M UTC')}."
            ),
            requires_alert=False,
            emit_sse=False,
        )
        arrival_event_broker.publish_tenant_event(
            tenant_id,
            "appointment_workflow_alert_acked",
            {
                "caseId": case.id,
                "bookingId": case.booking_id,
                "targetAlertId": f"workflow:{case.id}",
            },
        )
        db.flush()
        return case

    raise AppointmentWorkflowValidationError(f"Unsupported workflow action '{action}'.")


def acknowledge_assistant_alerts(
    db: Session,
    *,
    tenant_id: int,
    provider_id: Optional[int] = None,
    case_id: Optional[int] = None,
    message_ids: Optional[List[int]] = None,
) -> Dict[str, Any]:
    """Acknowledge pending Appointment Assistant alerts and emit ``appointment_workflow_alert_acked``."""
    now_utc = _utcnow()

    msg_query = db.query(AppointmentAssistantMessage).filter(
        AppointmentAssistantMessage.tenant_id == tenant_id,
        AppointmentAssistantMessage.requires_alert.is_(True),
        AppointmentAssistantMessage.alert_acked_at.is_(None),
    )
    if provider_id is not None:
        msg_query = msg_query.filter(
            or_(
                AppointmentAssistantMessage.provider_id == provider_id,
                AppointmentAssistantMessage.provider_id.is_(None),
            )
        )
    if case_id is not None:
        msg_query = msg_query.filter(AppointmentAssistantMessage.case_id == case_id)
    if message_ids:
        msg_query = msg_query.filter(AppointmentAssistantMessage.id.in_(message_ids))

    acked_messages = msg_query.update(
        {"alert_acked_at": now_utc}, synchronize_session=False
    )

    case_query = db.query(AppointmentWorkflowCase).filter(
        AppointmentWorkflowCase.tenant_id == tenant_id,
        AppointmentWorkflowCase.requires_user_attention.is_(True),
    )
    if provider_id is not None:
        case_query = case_query.filter(AppointmentWorkflowCase.provider_id == provider_id)
    if case_id is not None:
        case_query = case_query.filter(AppointmentWorkflowCase.id == case_id)

    acked_cases = case_query.update(
        {"requires_user_attention": False, "user_alert_acked_at": now_utc},
        synchronize_session=False,
    )
    db.flush()

    target_alert_id = f"workflow:{case_id}" if case_id is not None else "workflow:all"
    arrival_event_broker.publish_tenant_event(
        tenant_id,
        "appointment_workflow_alert_acked",
        {
            "caseId": case_id,
            "targetAlertId": target_alert_id,
            "ackedMessages": int(acked_messages),
            "ackedCases": int(acked_cases),
        },
    )
    return {
        "acked_messages": int(acked_messages),
        "acked_cases": int(acked_cases),
        "acknowledged_at": now_utc,
    }


def list_assistant_thread(
    db: Session,
    *,
    tenant_id: int,
    provider_id: Optional[int] = None,
    case_id: Optional[int] = None,
    limit: int = 100,
) -> Dict[str, Any]:
    """Return persistent Appointment Assistant chat messages and unacked alert count."""
    query = db.query(AppointmentAssistantMessage).filter(
        AppointmentAssistantMessage.tenant_id == tenant_id
    )
    if provider_id is not None:
        query = query.filter(
            or_(
                AppointmentAssistantMessage.provider_id == provider_id,
                AppointmentAssistantMessage.provider_id.is_(None),
            )
        )
    if case_id is not None:
        query = query.filter(AppointmentAssistantMessage.case_id == case_id)

    rows = (
        query.order_by(
            AppointmentAssistantMessage.created_at.desc(),
            AppointmentAssistantMessage.id.desc(),
        )
        .limit(max(1, min(200, limit)))
        .all()
    )
    rows.reverse()

    unacked_query = db.query(AppointmentAssistantMessage.id).filter(
        AppointmentAssistantMessage.tenant_id == tenant_id,
        AppointmentAssistantMessage.requires_alert.is_(True),
        AppointmentAssistantMessage.alert_acked_at.is_(None),
    )
    if provider_id is not None:
        unacked_query = unacked_query.filter(
            or_(
                AppointmentAssistantMessage.provider_id == provider_id,
                AppointmentAssistantMessage.provider_id.is_(None),
            )
        )
    unacked_count = unacked_query.count()

    return {
        "messages": rows,
        "unacked_alert_count": int(unacked_count),
    }


async def handle_user_enquiry_message(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    text: str,
    provider_id: Optional[int] = None,
    case_id: Optional[int] = None,
) -> Dict[str, Any]:
    """Persist an operator enquiry in the Appointment Assistant thread and generate a grounded LLM reply.

    Fails closed (raises ``AppointmentWorkflowAIError``) if OpenAI is unavailable or errors.
    """
    clean_text = (text or "").strip()
    if not clean_text:
        raise AppointmentWorkflowValidationError("Message text cannot be empty.")

    booking_id: Optional[int] = None
    eff_provider_id = provider_id
    if case_id is not None:
        scoped = _get_scoped_case(
            db, tenant_id=tenant_id, case_id=case_id, provider_id=provider_id
        )
        booking_id = scoped.booking_id
        eff_provider_id = scoped.provider_id

    user_msg = _post_assistant_message(
        db,
        tenant_id=tenant_id,
        provider_id=eff_provider_id,
        case_id=case_id,
        booking_id=booking_id,
        sender="user",
        text=clean_text,
        metadata={"actor_user_id": user_id},
        requires_alert=False,
        emit_sse=False,
    )

    op_cfg = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == tenant_id)
        .first()
    )
    user_ai_enabled = (
        True
        if (op_cfg is None or op_cfg.user_assistant_ai_enabled is None)
        else bool(op_cfg.user_assistant_ai_enabled)
    )
    if not user_ai_enabled:
        db.commit()
        db.refresh(user_msg)
        return {
            "user_message": user_msg,
            "assistant_message": None,
            "ai_enabled": False,
        }

    # Gather live grounded context (all phone-scrubbed) BEFORE releasing DB lock
    active_cases = list_workflow_cases(
        db, tenant_id=tenant_id, bucket="active", provider_id=provider_id
    )[:15]
    case_lines = [
        redact_phone_numbers(
            f"Case #{c['id']} (Booking #{c['booking_id']}): state={c['state']}, "
            f"client={c.get('client_name') or 'Unknown'}, service={c.get('service_name') or 'Unknown'}, "
            f"start={c.get('booking_start_time')}, nudges={c['late_nudge_count']}, "
            f"eta={c.get('reported_eta_minutes')}, attention={c.get('requires_user_attention')}"
        )
        for c in active_cases
    ]
    thread_data = list_assistant_thread(
        db, tenant_id=tenant_id, provider_id=provider_id, case_id=case_id, limit=12
    )
    history_msgs = [
        {
            "role": "user" if m.sender == "user" else "assistant",
            "content": redact_phone_numbers(m.text),
        }
        for m in thread_data["messages"]
    ]

    db.commit()  # Commit user message before awaiting OpenAI

    system_prompt = (
        "You are the Appointment Assistant for a sole-operator booking studio. "
        "Answer the operator's question concisely and accurately using ONLY the live workflow state "
        "below. NEVER invent bookings, times, or phone numbers. Never output phone numbers.\n\n"
        "Active appointment workflow cases:\n"
        + ("\n".join(case_lines) if case_lines else "(none)")
    )
    openai_messages = [{"role": "system", "content": system_prompt}] + history_msgs

    reply_text = await _call_openai_chat(openai_messages, max_tokens=280, temperature=0.2)

    assistant_msg = _post_assistant_message(
        db,
        tenant_id=tenant_id,
        provider_id=eff_provider_id,
        case_id=case_id,
        booking_id=booking_id,
        sender="assistant",
        text=reply_text,
        requires_alert=False,
        emit_sse=False,
    )
    db.commit()
    db.refresh(user_msg)
    db.refresh(assistant_msg)
    return {
        "user_message": user_msg,
        "assistant_message": assistant_msg,
        "ai_enabled": True,
    }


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
    if case.state in TERMINAL_WORKFLOW_STATES:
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
    if case.state in TERMINAL_WORKFLOW_STATES:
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
        "Hi, checking in regarding your appointment. Please reply with your ETA or let me know if you need to adjust the time."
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
        _fail_case_closed(
            db,
            case=case,
            reason_code=failure_code or "sms_delivery_unavailable",
            now_utc=now_utc,
            idempotency_key=f"manual_nudge_fail:{uuid.uuid4()}",
            alert_text=(
                f"Manual nudge blocked for booking #{booking.id} "
                f"({failure_code or 'sms_delivery_unavailable'})."
            ),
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
        case.state = "awaiting_client_reply"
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
            try:
                BookingCommandService.transition_status(
                    db,
                    tenant_id=tenant_id,
                    booking_id=booking.id,
                    target_status=BookingStatus.NO_SHOW,
                    actor_user_id=actor_user_id,
                    reason=resolution_reason.strip()[:64],
                    source="appointment_workflow_resolve",
                )
            except BookingNotFoundError as exc:
                raise AppointmentWorkflowNotFoundError(str(exc)) from None
            except BookingCommandError as exc:
                raise AppointmentWorkflowConflictError(str(exc)) from None

    case.state = "resolved"
    case.resolved_at = now_utc
    case.resolution_reason = resolution_reason.strip()[:64]
    case.requires_user_attention = False
    case.user_alert_acked_at = now_utc
    case.next_check_at = None
    case.lease_until = None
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
    arrival = _active_arrival_session(db, case.booking_id)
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
        "monitored_start_time": case.monitored_start_time,
        "proposed_start_time": case.proposed_start_time,
        "proposed_end_time": case.proposed_end_time,
        "offered_slots_json": case.offered_slots_json,
        "requires_user_attention": bool(case.requires_user_attention),
        "user_alert_acked_at": case.user_alert_acked_at,
        "lease_until": case.lease_until,
        "context_json": case.context_json,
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
        "client_name": redact_phone_numbers((booking.client_name or "").strip() or "name not recorded") if booking else "name not recorded",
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
            query = query.filter(
                AppointmentWorkflowCase.state.notin_(TERMINAL_WORKFLOW_STATES)
            )
        elif b == "escalated":
            query = query.filter(
                or_(
                    AppointmentWorkflowCase.state.in_(
                        ("escalated", "awaiting_user_decision", "failed")
                    ),
                    AppointmentWorkflowCase.requires_user_attention.is_(True),
                )
            )
        elif b == "eta_received":
            query = query.filter(AppointmentWorkflowCase.state == "eta_received")
        elif b == "resolved":
            query = query.filter(
                AppointmentWorkflowCase.state.in_(TERMINAL_WORKFLOW_STATES)
            )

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


def has_active_appointment_workflow_case(
    db: Session,
    *,
    tenant_id: int,
    conversation_id: Optional[int] = None,
    client_id: Optional[int] = None,
) -> bool:
    """Return True if an active (non-terminal) appointment workflow case exists for this
    conversation or client.
    """
    if conversation_id is None and client_id is None:
        return False

    query = db.query(AppointmentWorkflowCase.id).filter(
        AppointmentWorkflowCase.tenant_id == tenant_id,
        AppointmentWorkflowCase.state.in_(ACTIVE_APPOINTMENT_WORKFLOW_STATES),
        AppointmentWorkflowCase.state.notin_(TERMINAL_WORKFLOW_STATES),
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
