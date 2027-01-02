"""Central dispatch-time communication arbiter for outbound SMS messages."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal, Optional

from sqlalchemy.orm import Session

from ...models.booking import Booking
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.sms_outbox import SmsOutboundJob

TERMINAL_BOOKING_STATUSES = frozenset({"CANCELLED", "NO_SHOW", "COMPLETED"})
MANUAL_TAKEOVER_STATES = frozenset({"taken-over", "human_takeover", "needs-review"})
AI_AUTOMATED_INTENTS = frozenset({
    "ai_reply",
    "first_contact_autoresponder",
    "workflow_nudge",
    "disruption_eta_request",
    "disruption_pushback_offer",
})
AI_AUTOMATED_AUTHORS = frozenset({"ai", "fixed_autoresponder"})


@dataclass(frozen=True)
class DispatchDecision:
    """Outcome of dispatch-time arbiter evaluation."""

    disposition: Literal["approve", "suppress", "defer"]
    reason: Optional[str] = None
    defer_until: Optional[datetime] = None


def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def evaluate_outbound_dispatch(
    db: Session,
    job: SmsOutboundJob,
    message: SmsMessage,
    conversation: SmsConversation,
    *,
    now: Optional[datetime] = None,
) -> DispatchDecision:
    """Evaluate whether an outbound SMS job is still valid to dispatch under its fenced lock."""
    _ = now  # reserved for future time-window / deferral policies

    # 1. Booking Expectation & Lifecycle Checks
    if job.expected_booking_id is not None:
        booking = (
            db.query(Booking)
            .filter(
                Booking.id == job.expected_booking_id,
                Booking.tenant_id == message.tenant_id,
            )
            .first()
        )
        if booking is None:
            return DispatchDecision("suppress", reason="expected_booking_missing")

        raw_status = getattr(booking.status, "value", booking.status)
        booking_status = str(raw_status or "").strip().upper()

        if booking_status in TERMINAL_BOOKING_STATUSES:
            return DispatchDecision(
                "suppress",
                reason=f"booking_terminal:{booking_status.lower()}",
            )

        if (
            job.expected_booking_status
            and booking_status != str(job.expected_booking_status).strip().upper()
        ):
            return DispatchDecision("suppress", reason="booking_status_changed")

        if (
            job.expected_booking_version is not None
            and booking.version != job.expected_booking_version
        ):
            return DispatchDecision("suppress", reason="booking_version_changed")

        if (
            job.expected_booking_start_at is not None
            and _as_utc(booking.start_time) != _as_utc(job.expected_booking_start_at)
        ):
            return DispatchDecision("suppress", reason="booking_start_time_changed")

    # 2. Manual Takeover & Newer Staff Reply Checks (T-21)
    author_type = (message.author_type or "").strip().lower()
    if author_type == "staff":
        return DispatchDecision("approve")

    intent_type = (job.intent_type or "").strip().lower()
    if author_type in AI_AUTOMATED_AUTHORS or intent_type in AI_AUTOMATED_INTENTS:
        conv_state = (conversation.state or "").strip().lower()
        if conv_state in MANUAL_TAKEOVER_STATES or conversation.ai_enabled is False:
            return DispatchDecision("suppress", reason="conversation_manual_takeover")

    is_opt_out_ack = bool((message.ai_metadata or {}).get("opt_out_confirmation"))
    if not is_opt_out_ack:
        msg_occurred_at = _as_utc(message.occurred_at)
        if msg_occurred_at is not None:
            newer_staff_reply = (
                db.query(SmsMessage.id)
                .filter(
                    SmsMessage.conversation_id == conversation.id,
                    SmsMessage.tenant_id == message.tenant_id,
                    SmsMessage.direction == "outbound",
                    SmsMessage.author_type == "staff",
                    SmsMessage.status.notin_(("failed", "discarded", "cancelled", "suppressed")),
                    SmsMessage.occurred_at > msg_occurred_at,
                )
                .first()
            )
            if newer_staff_reply is not None:
                return DispatchDecision("suppress", reason="newer_staff_reply")

    return DispatchDecision("approve")
