"""Autonomous & operator-triggered client negotiation and commitment ledger (Phase 5)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional

from sqlalchemy.orm import Session

from ...core.state_machine import BookingStatus
from ...models.booking import Booking
from ...models.bulk_sms import SmsOptOut
from ...models.client import Client
from ...models.disruption import (
    ClientCommitment,
    DisruptionCase,
    DisruptionParticipant,
    DisruptionPlan,
)
from ...models.provider import Provider
from ...models.service import Service
from ...models.sms_account import SmsAccount
from ...models.sms_arrival import SmsArrivalSession
from ...models.sms_conversation import SmsConversation
from ..outbox_service import create_outbox_event
from ..sms.outbound_service import enqueue_outbound_message_transactional
from .booking_command_service import TERMINAL_BOOKING_STATUSES, tenant_now
from .disruption_engine import (
    DisruptionAuthorityError,
    DisruptionConflictError,
    DisruptionNotFoundError,
    DisruptionValidationError,
    _lock_resources_for_bookings,
    commit_disruption_plan,
    detect_or_update_disruption,
)
from .operational_window import normalize_to_utc
from .operations_policy_service import get_effective_policy
from .schedule_projection_service import _resolve_tz_for_provider

AUTONOMOUS_NEGOTIATION_LEVELS = frozenset(
    {"auto_notify", "auto_reschedule_with_consent"}
)
TERMINAL_CASE_STATES = frozenset({"paused", "resolved", "closed"})


@dataclass(frozen=True)
class NegotiationResponseResult:
    commitment: ClientCommitment
    outcome: str  # "accepted" | "declined" | "eta_recorded" | "stale_superseded" | "post_cancellation_escalated"
    re_evaluated_case_id: Optional[int] = None
    detail: Optional[str] = None


def _format_local_time(dt_utc: datetime, tz) -> str:
    local_dt = normalize_to_utc(dt_utc).astimezone(tz)
    formatted = local_dt.strftime("%I:%M %p")
    return formatted.lstrip("0") or formatted


def _compose_negotiation_sms_body(
    *,
    negotiation_type: str,
    first_name: str,
    service_name: str,
    orig_local_start: str,
    prop_local_start: Optional[str] = None,
) -> str:
    """Compose a client-scoped SMS with zero cross-client or internal-reason disclosure."""
    if negotiation_type == "eta_request":
        return (
            f"Hi {first_name}, your {service_name} appointment is coming up at "
            f"{orig_local_start}. Could you please reply with your estimated arrival time?"
        )
    return (
        f"Hi {first_name}, we have an opening to move your {service_name} appointment "
        f"from {orig_local_start} to {prop_local_start}. Please reply YES to confirm "
        f"or NO to keep your original time."
    )


def _resolve_active_sms_channel(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    client_id: int,
) -> tuple[SmsAccount, SmsConversation]:
    """Resolve active SmsAccount (provider-specific -> tenant-default) and non-blocked SmsConversation."""
    account = (
        db.query(SmsAccount)
        .filter(
            SmsAccount.tenant_id == tenant_id,
            SmsAccount.provider_id == provider_id,
            SmsAccount.is_enabled.is_(True),
        )
        .order_by(SmsAccount.id.asc())
        .first()
    )
    if account is None:
        account = (
            db.query(SmsAccount)
            .filter(
                SmsAccount.tenant_id == tenant_id,
                SmsAccount.provider_id.is_(None),
                SmsAccount.is_enabled.is_(True),
            )
            .order_by(SmsAccount.id.asc())
            .first()
        )
    if account is None:
        raise DisruptionConflictError(
            "No enabled SMS account available for negotiation dispatch."
        )

    effective_provider_id = account.provider_id or provider_id
    conversation = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.tenant_id == tenant_id,
            SmsConversation.provider_id == effective_provider_id,
            SmsConversation.sms_account_id == account.id,
            SmsConversation.client_id == client_id,
            SmsConversation.deleted_at.is_(None),
        )
        .order_by(SmsConversation.id.desc())
        .first()
    )
    if conversation is None:
        raise DisruptionConflictError(
            "No active SMS conversation found for client."
        )
    if bool(conversation.is_blocked):
        raise DisruptionConflictError(
            "SMS conversation is blocked; cannot dispatch negotiation message."
        )

    client = (
        db.query(Client)
        .filter(Client.id == client_id, Client.tenant_id == tenant_id)
        .first()
    )
    if client is not None and (bool(client.opted_out) or not bool(client.sms_consent)):
        raise DisruptionConflictError(
            "Client has opted out of SMS; cannot dispatch negotiation message."
        )

    opt_out = (
        db.query(SmsOptOut.id)
        .filter(
            SmsOptOut.tenant_id == tenant_id,
            SmsOptOut.sms_account_id == account.id,
            SmsOptOut.phone_e164 == conversation.customer_address,
            SmsOptOut.opted_out.is_(True),
        )
        .first()
    )
    if opt_out is not None:
        raise DisruptionConflictError(
            "Client phone number has an active SMS opt-out; cannot dispatch negotiation message."
        )

    return account, conversation


def invalidate_pending_commitments_for_booking(
    db: Session,
    *,
    tenant_id: int,
    booking_id: int,
    reason: str,
    now_utc: Optional[datetime] = None,
) -> int:
    """Invalidate all pending ClientCommitment rows for a booking (e.g. early arrival or schedule mutation)."""
    ts = normalize_to_utc(now_utc) if now_utc is not None else tenant_now(tenant_id, db)
    pending_rows = (
        db.query(ClientCommitment)
        .filter(
            ClientCommitment.tenant_id == tenant_id,
            ClientCommitment.booking_id == booking_id,
            ClientCommitment.status == "pending",
        )
        .order_by(ClientCommitment.id.asc())
        .with_for_update()
        .all()
    )
    for row in pending_rows:
        row.status = "superseded"
        row.agreed_value_json = {"invalidation_reason": reason}
        row.updated_at = ts

    pending_participants = (
        db.query(DisruptionParticipant)
        .join(DisruptionCase, DisruptionCase.id == DisruptionParticipant.case_id)
        .filter(
            DisruptionCase.tenant_id == tenant_id,
            DisruptionCase.state.notin_(["resolved", "closed"]),
            DisruptionParticipant.booking_id == booking_id,
            DisruptionParticipant.consent_status == "pending",
        )
        .all()
    )
    for part in pending_participants:
        part.consent_status = "not_requested"
        part.proposed_start_time = None
        part.proposed_end_time = None

    db.flush()
    return len(pending_rows)


def request_downstream_eta_or_pushback(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    booking_id: int,
    negotiation_type: Literal["eta_request", "pushback_offer"],
    proposed_start: Optional[datetime] = None,
    proposed_end: Optional[datetime] = None,
    plan_version: Optional[int] = None,
    expires_at: Optional[datetime] = None,
    operator_triggered: bool = False,
    actor_user_id: Optional[int] = None,
    correlation_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> ClientCommitment:
    """Issue a policy-gated, cooldown-checked ETA request or pushback offer with arbiter fencing."""
    if negotiation_type not in {"eta_request", "pushback_offer"}:
        raise DisruptionValidationError(
            f"Unsupported negotiation_type '{negotiation_type}'."
        )

    # Unlocked lookup of provider_id to preserve canonical lock order:
    # Provider -> DisruptionCase -> Booking
    case_meta = (
        db.query(DisruptionCase.provider_id)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .first()
    )
    if case_meta is None:
        raise DisruptionNotFoundError("Disruption case not found.")
    target_provider_id = int(case_meta[0])

    provider = (
        db.query(Provider)
        .filter(
            Provider.id == target_provider_id,
            Provider.tenant_id == tenant_id,
            Provider.deleted_at.is_(None),
        )
        .order_by(Provider.id.asc())
        .with_for_update()
        .first()
    )
    if provider is None:
        raise DisruptionNotFoundError("Provider not found for tenant.")

    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if case is None:
        raise DisruptionNotFoundError("Disruption case not found.")

    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if booking is None:
        raise DisruptionNotFoundError("Booking not found for tenant.")

    if case.state in TERMINAL_CASE_STATES:
        raise DisruptionConflictError(
            f"Cannot negotiate while disruption case is in state '{case.state}'."
        )
    if booking.status in TERMINAL_BOOKING_STATUSES:
        status_val = (
            booking.status.value
            if isinstance(booking.status, BookingStatus)
            else str(booking.status)
        )
        raise DisruptionConflictError(
            f"Cannot negotiate for booking in terminal status '{status_val}'."
        )

    participant = (
        db.query(DisruptionParticipant)
        .filter(
            DisruptionParticipant.case_id == case.id,
            DisruptionParticipant.booking_id == booking.id,
        )
        .with_for_update()
        .first()
    )
    if participant is None:
        raise DisruptionNotFoundError(
            f"Booking {booking.id} is not a participant in disruption case {case.id}."
        )

    policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=case.provider_id)
    if not operator_triggered and policy.autonomy_level not in AUTONOMOUS_NEGOTIATION_LEVELS:
        raise DisruptionAuthorityError(
            f"Autonomous negotiation forbidden under autonomy_level='{policy.autonomy_level}'."
        )

    now_utc = normalize_to_utc(now) if now is not None else tenant_now(tenant_id, db)

    if negotiation_type == "eta_request":
        arrived_session = (
            db.query(SmsArrivalSession.id)
            .filter(
                SmsArrivalSession.booking_id == booking.id,
                SmsArrivalSession.arrived_at.isnot(None),
            )
            .first()
        )
        if arrived_session is not None:
            raise DisruptionConflictError(
                "Client has already arrived for this booking; ETA request suppressed."
            )

        cooldown_cutoff = now_utc - timedelta(
            minutes=max(0, int(policy.eta_cooldown_minutes or 0))
        )
        recent_eta_rows = (
            db.query(ClientCommitment)
            .filter(
                ClientCommitment.tenant_id == tenant_id,
                ClientCommitment.booking_id == booking.id,
                ClientCommitment.commitment_type.in_(["eta_request", "eta_reported"]),
                ClientCommitment.status.in_(["pending", "accepted"]),
            )
            .order_by(ClientCommitment.recorded_at.desc(), ClientCommitment.id.desc())
            .all()
        )
        if any(
            normalize_to_utc(row.recorded_at) >= cooldown_cutoff
            for row in recent_eta_rows
            if row.recorded_at is not None
        ):
            raise DisruptionConflictError(
                "ETA request suppressed by eta_cooldown_minutes."
            )

        proposed_value_json: Dict[str, Any] = {"requested_at": now_utc.isoformat()}
        resolved_plan_version = plan_version
        norm_prop_start: Optional[datetime] = None
        norm_prop_end: Optional[datetime] = None
    else:
        resolved_plan_version = plan_version
        if proposed_start is not None and proposed_end is not None:
            norm_prop_start = normalize_to_utc(proposed_start)
            norm_prop_end = normalize_to_utc(proposed_end)
        else:
            plan_q = db.query(DisruptionPlan).filter(DisruptionPlan.case_id == case.id)
            if plan_version is not None:
                plan_q = plan_q.filter(DisruptionPlan.plan_version == plan_version)
            else:
                plan_q = plan_q.filter(
                    DisruptionPlan.status.in_(["selected", "candidate", "approved"])
                )
            target_plan = plan_q.order_by(DisruptionPlan.plan_version.desc()).first()
            if target_plan is None:
                raise DisruptionValidationError(
                    "No active disruption plan found to derive pushback proposal."
                )
            step = next(
                (
                    s
                    for s in (target_plan.steps_json or [])
                    if int(s.get("booking_id", 0)) == booking.id
                ),
                None,
            )
            if step is None:
                raise DisruptionValidationError(
                    f"Booking {booking.id} has no move step in plan version {target_plan.plan_version}."
                )
            norm_prop_start = normalize_to_utc(
                datetime.fromisoformat(step["proposed_start"])
            )
            norm_prop_end = normalize_to_utc(
                datetime.fromisoformat(step["proposed_end"])
            )
            resolved_plan_version = int(target_plan.plan_version)

        if norm_prop_end <= norm_prop_start:
            raise DisruptionValidationError(
                "proposed_end must be strictly after proposed_start."
            )

        pushback_minutes = int(
            (norm_prop_start - normalize_to_utc(booking.start_time)).total_seconds() // 60
        )
        if (
            not operator_triggered
            and pushback_minutes > int(policy.max_auto_pushback_minutes)
        ):
            raise DisruptionAuthorityError(
                f"Pushback of {pushback_minutes} minutes exceeds max_auto_pushback_minutes "
                f"({policy.max_auto_pushback_minutes})."
            )

        prior_pending = (
            db.query(ClientCommitment)
            .filter(
                ClientCommitment.tenant_id == tenant_id,
                ClientCommitment.disruption_case_id == case.id,
                ClientCommitment.booking_id == booking.id,
                ClientCommitment.commitment_type == "pushback_offer",
                ClientCommitment.status == "pending",
            )
            .with_for_update()
            .all()
        )
        for prior in prior_pending:
            prior.status = "superseded"
            prior.updated_at = now_utc

        proposed_value_json = {
            "proposed_start": norm_prop_start.isoformat(),
            "proposed_end": norm_prop_end.isoformat(),
            "pushback_minutes": pushback_minutes,
        }

    client = (
        db.query(Client)
        .filter(Client.id == booking.client_id, Client.tenant_id == tenant_id)
        .first()
    )
    service = (
        db.query(Service)
        .filter(Service.id == booking.service_id, Service.tenant_id == tenant_id)
        .first()
    )
    first_name = (
        client.name.strip().split()[0]
        if client is not None and client.name and client.name.strip()
        else "there"
    )
    service_name = (
        service.name.strip()
        if service is not None and service.name and service.name.strip()
        else "scheduled"
    )
    tenant_tz = _resolve_tz_for_provider(db, provider)
    orig_local_start = _format_local_time(booking.start_time, tenant_tz)
    prop_local_start = (
        _format_local_time(norm_prop_start, tenant_tz)
        if norm_prop_start is not None
        else None
    )

    sms_body = _compose_negotiation_sms_body(
        negotiation_type=negotiation_type,
        first_name=first_name,
        service_name=service_name,
        orig_local_start=orig_local_start,
        prop_local_start=prop_local_start,
    )

    account, conversation = _resolve_active_sms_channel(
        db,
        tenant_id=tenant_id,
        provider_id=case.provider_id,
        client_id=booking.client_id,
    )

    booking_status_str = (
        booking.status.value
        if isinstance(booking.status, BookingStatus)
        else str(booking.status)
    )
    intent_type = (
        "disruption_eta_request"
        if negotiation_type == "eta_request"
        else "disruption_pushback_offer"
    )
    booking_ver = int(booking.version or 1)
    client_request_id = (
        f"disruption:{case.id}:b:{booking.id}:{negotiation_type}:"
        f"v{booking_ver}:{int(now_utc.timestamp())}"
    )

    try:
        sms_message = enqueue_outbound_message_transactional(
            db,
            account=account,
            conversation=conversation,
            body=sms_body,
            author_type="staff" if operator_triggered else "ai",
            author_id=actor_user_id,
            status="queued",
            client_request_id=client_request_id,
            ai_metadata={
                "disruption_case_id": case.id,
                "negotiation_type": negotiation_type,
                "plan_version": resolved_plan_version,
            },
            commit_metering=False,
            correlation_id=correlation_id or case.correlation_id,
            intent_type=intent_type,
            expected_booking_id=booking.id,
            expected_booking_version=booking_ver,
            expected_booking_status=booking_status_str,
            expected_booking_start_at=booking.start_time,
        )
    except ValueError as exc:
        raise DisruptionConflictError(str(exc)) from exc

    norm_expires_at = normalize_to_utc(expires_at) if expires_at is not None else None
    commitment = ClientCommitment(
        tenant_id=tenant_id,
        provider_id=case.provider_id,
        client_id=booking.client_id,
        booking_id=booking.id,
        disruption_case_id=case.id,
        commitment_type=negotiation_type,
        proposed_value_json=proposed_value_json,
        status="pending",
        booking_version=booking_ver,
        plan_version=resolved_plan_version,
        source_channel="admin" if operator_triggered else "sms",
        source_message_id=sms_message.id,
        expires_at=norm_expires_at,
        recorded_at=now_utc,
        updated_at=now_utc,
    )
    db.add(commitment)

    if negotiation_type == "pushback_offer":
        participant.consent_status = "pending"
        participant.proposed_start_time = norm_prop_start
        participant.proposed_end_time = norm_prop_end
        if case.state in {"open", "proposed"}:
            case.state = "awaiting_consent"
            case.updated_at = now_utc

    db.flush()
    create_outbox_event(
        db,
        "disruption.negotiation_requested",
        {
            "case_id": case.id,
            "commitment_id": commitment.id,
            "booking_id": booking.id,
            "commitment_type": negotiation_type,
            "plan_version": resolved_plan_version,
        },
        tenant_id=tenant_id,
    )
    db.flush()
    return commitment


def record_client_negotiation_response(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    commitment_id: int,
    outcome: Literal["accept", "decline", "eta_report"],
    eta_minutes: Optional[int] = None,
    reported_eta_at: Optional[datetime] = None,
    source_channel: str = "sms",
    source_message_id: Optional[int] = None,
    evidence_ref: Optional[str] = None,
    now: Optional[datetime] = None,
) -> NegotiationResponseResult:
    """Record a client negotiation response under canonical lock order with stale-offer & post-cancel guards."""
    if outcome not in {"accept", "decline", "eta_report"}:
        raise DisruptionValidationError(f"Unsupported negotiation outcome '{outcome}'.")

    # Unlocked metadata reads so canonical lock order is strictly preserved:
    # Provider -> Resource(s) -> DisruptionCase -> Booking -> ClientCommitment -> DisruptionParticipant
    case_meta = (
        db.query(DisruptionCase.provider_id)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .first()
    )
    if case_meta is None:
        raise DisruptionNotFoundError("Disruption case not found.")
    target_provider_id = int(case_meta[0])

    commitment_meta = (
        db.query(ClientCommitment.booking_id, ClientCommitment.plan_version)
        .filter(
            ClientCommitment.id == commitment_id,
            ClientCommitment.disruption_case_id == case_id,
            ClientCommitment.tenant_id == tenant_id,
        )
        .first()
    )
    if commitment_meta is None:
        raise DisruptionNotFoundError("Client commitment not found for disruption case.")
    target_booking_id = int(commitment_meta[0])
    meta_plan_version = commitment_meta[1]

    provider = (
        db.query(Provider)
        .filter(
            Provider.id == target_provider_id,
            Provider.tenant_id == tenant_id,
            Provider.deleted_at.is_(None),
        )
        .order_by(Provider.id.asc())
        .with_for_update()
        .first()
    )
    if provider is None:
        raise DisruptionNotFoundError("Provider not found for tenant.")

    if outcome == "accept":
        # Pre-lock Resource(s) after Provider and before DisruptionCase/Booking
        # so autonomous commit_disruption_plan cannot invert lock order.
        plan_booking_ids = {target_booking_id}
        if meta_plan_version is not None:
            meta_plan = (
                db.query(DisruptionPlan.steps_json)
                .filter(
                    DisruptionPlan.case_id == case_id,
                    DisruptionPlan.plan_version == meta_plan_version,
                )
                .first()
            )
            if meta_plan is not None:
                for step in meta_plan[0] or []:
                    if step.get("booking_id") is not None:
                        plan_booking_ids.add(int(step["booking_id"]))
        pre_bookings = (
            db.query(Booking)
            .filter(
                Booking.id.in_(sorted(plan_booking_ids)),
                Booking.tenant_id == tenant_id,
            )
            .order_by(Booking.id.asc())
            .all()
        )
        _lock_resources_for_bookings(db, tenant_id=tenant_id, bookings=pre_bookings)

    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if case is None:
        raise DisruptionNotFoundError("Disruption case not found.")

    booking = (
        db.query(Booking)
        .filter(Booking.id == target_booking_id, Booking.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if booking is None:
        raise DisruptionNotFoundError("Booking not found for tenant.")

    commitment = (
        db.query(ClientCommitment)
        .filter(
            ClientCommitment.id == commitment_id,
            ClientCommitment.disruption_case_id == case.id,
            ClientCommitment.tenant_id == tenant_id,
        )
        .with_for_update()
        .first()
    )
    if commitment is None:
        raise DisruptionNotFoundError("Client commitment not found.")

    participant = (
        db.query(DisruptionParticipant)
        .filter(
            DisruptionParticipant.case_id == case.id,
            DisruptionParticipant.booking_id == booking.id,
        )
        .with_for_update()
        .first()
    )

    if case.state in TERMINAL_CASE_STATES:
        raise DisruptionConflictError(
            f"Cannot record negotiation response while disruption case is in state '{case.state}'."
        )

    # T-06: commitment_type vs outcome validation
    if commitment.commitment_type == "eta_request" and outcome in {"accept", "decline"}:
        raise DisruptionValidationError(
            "ETA request commitments only accept 'eta_report' outcomes."
        )
    if commitment.commitment_type == "pushback_offer" and outcome == "eta_report":
        raise DisruptionValidationError(
            "Pushback offer commitments require 'accept' or 'decline' outcomes."
        )

    now_utc = normalize_to_utc(now) if now is not None else tenant_now(tenant_id, db)

    # T-26: Post-cancellation reply must never resurrect booking
    if booking.status == BookingStatus.CANCELLED:
        commitment.status = "cancelled"
        commitment.agreed_value_json = {
            "post_cancellation_reply": True,
            "outcome": outcome,
        }
        commitment.source_channel = source_channel
        commitment.source_message_id = source_message_id
        commitment.updated_at = now_utc
        if case.state not in {"resolved", "closed"}:
            case.state = "escalated"
            case.escalation_reason = "post_cancellation_client_reply"
            case.updated_at = now_utc
        create_outbox_event(
            db,
            "disruption.post_cancellation_reply_escalated",
            {
                "case_id": case.id,
                "commitment_id": commitment.id,
                "booking_id": booking.id,
                "outcome": outcome,
            },
            tenant_id=tenant_id,
        )
        db.flush()
        return NegotiationResponseResult(
            commitment=commitment,
            outcome="post_cancellation_escalated",
            re_evaluated_case_id=case.id,
            detail="Booking was already cancelled; reply escalated to staff without restoring booking.",
        )

    # T-10 / T-11: Early arrival, in-progress, expired, or non-pending commitment invalidation
    arrived_session = (
        db.query(SmsArrivalSession.id)
        .filter(
            SmsArrivalSession.booking_id == booking.id,
            SmsArrivalSession.arrived_at.isnot(None),
        )
        .first()
    )
    is_expired = (
        commitment.expires_at is not None
        and normalize_to_utc(commitment.expires_at) <= now_utc
    )
    if (
        arrived_session is not None
        or booking.status == BookingStatus.IN_PROGRESS
        or commitment.status != "pending"
        or is_expired
    ):
        if commitment.status == "pending":
            commitment.status = "expired" if is_expired else "superseded"
            invalidation_reason = (
                "expired"
                if is_expired
                else (
                    "client_arrived"
                    if arrived_session is not None
                    or booking.status == BookingStatus.IN_PROGRESS
                    else "not_pending"
                )
            )
            commitment.agreed_value_json = {"invalidation_reason": invalidation_reason}
            commitment.updated_at = now_utc
        if participant is not None and participant.consent_status == "pending":
            participant.consent_status = "not_requested"
            participant.proposed_start_time = None
            participant.proposed_end_time = None
        if arrived_session is not None or booking.status == BookingStatus.IN_PROGRESS:
            detect_or_update_disruption(
                db,
                tenant_id=tenant_id,
                provider_id=case.provider_id,
                target_local_date=case.target_local_date,
                trigger_source="client_arrived_invalidation",
                correlation_id=case.correlation_id,
                now=now_utc,
            )
        db.flush()
        raise DisruptionConflictError(
            "Negotiation commitment is no longer valid (client arrived, expired, or superseded)."
        )

    if outcome == "accept":
        booking_ver = int(booking.version or 1)
        target_plan: Optional[DisruptionPlan] = None
        plan_version_matches = True
        if commitment.plan_version is not None:
            active_plan = (
                db.query(DisruptionPlan)
                .filter(
                    DisruptionPlan.case_id == case.id,
                    DisruptionPlan.status.in_(["candidate", "selected", "approved"]),
                )
                .order_by(DisruptionPlan.plan_version.desc())
                .first()
            )
            if (
                active_plan is None
                or int(active_plan.plan_version) != int(commitment.plan_version)
            ):
                plan_version_matches = False
            else:
                target_plan = active_plan

        # T-28: Stale-offer guard (return result so router commits supersession + replan before 409)
        if booking_ver != int(commitment.booking_version) or not plan_version_matches:
            commitment.status = "superseded"
            commitment.agreed_value_json = {
                "stale_rejected": True,
                "booking_version": booking_ver,
            }
            commitment.updated_at = now_utc
            if participant is not None and participant.consent_status == "pending":
                participant.consent_status = "not_requested"
                participant.proposed_start_time = None
                participant.proposed_end_time = None
            detect_or_update_disruption(
                db,
                tenant_id=tenant_id,
                provider_id=case.provider_id,
                target_local_date=case.target_local_date,
                trigger_source="stale_negotiation_reply",
                correlation_id=case.correlation_id,
                now=now_utc,
            )
            db.flush()
            return NegotiationResponseResult(
                commitment=commitment,
                outcome="stale_superseded",
                re_evaluated_case_id=case.id,
                detail="Negotiation offer is stale; schedule has changed and case was re-evaluated.",
            )

        commitment.status = "accepted"
        commitment.agreed_value_json = commitment.proposed_value_json
        commitment.source_channel = source_channel
        commitment.source_message_id = source_message_id
        commitment.updated_at = now_utc

        if participant is not None:
            participant.consent_status = "granted"
            participant.consent_recorded_at = now_utc
            participant.consent_evidence_ref = (
                evidence_ref or f"commitment:{commitment.id}"
            )
        db.flush()

        if target_plan is not None and not target_plan.feasible:
            remaining = [
                v
                for v in (target_plan.hard_constraint_violations_json or [])
                if v != "MISSING_CLIENT_CONSENT"
            ]
            if not remaining:
                parts_by_booking = {
                    p.booking_id: p
                    for p in (
                        db.query(DisruptionParticipant)
                        .filter(DisruptionParticipant.case_id == case.id)
                        .all()
                    )
                }
                step_ids = [
                    int(s["booking_id"]) for s in (target_plan.steps_json or [])
                ]
                if all(
                    parts_by_booking.get(bid) is not None
                    and parts_by_booking[bid].consent_status == "granted"
                    for bid in step_ids
                ):
                    target_plan.hard_constraint_violations_json = []
                    target_plan.feasible = True
                    db.flush()

        create_outbox_event(
            db,
            "disruption.consent_granted",
            {
                "case_id": case.id,
                "commitment_id": commitment.id,
                "booking_id": booking.id,
                "plan_version": commitment.plan_version,
            },
            tenant_id=tenant_id,
        )

        policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=case.provider_id)
        if (
            policy.autonomy_level == "auto_reschedule_with_consent"
            and target_plan is not None
            and target_plan.feasible
        ):
            commit_disruption_plan(
                db,
                tenant_id=tenant_id,
                case_id=case.id,
                expected_plan_version=int(target_plan.plan_version),
                plan_id=target_plan.id,
                is_autonomous=True,
            )

        db.flush()
        return NegotiationResponseResult(
            commitment=commitment,
            outcome="accepted",
            re_evaluated_case_id=case.id,
        )

    if outcome == "decline":
        # T-05: Punctual client protected; slot never mutated on decline
        commitment.status = "declined"
        commitment.agreed_value_json = {"declined": True}
        commitment.source_channel = source_channel
        commitment.source_message_id = source_message_id
        commitment.updated_at = now_utc

        if participant is not None:
            participant.consent_status = "declined"
            participant.consent_recorded_at = now_utc
            participant.consent_evidence_ref = (
                evidence_ref or f"commitment:{commitment.id}"
            )
            participant.proposed_start_time = None
            participant.proposed_end_time = None
        db.flush()

        detect_or_update_disruption(
            db,
            tenant_id=tenant_id,
            provider_id=case.provider_id,
            target_local_date=case.target_local_date,
            trigger_source="client_declined_pushback",
            correlation_id=case.correlation_id,
            now=now_utc,
        )
        latest_plan = (
            db.query(DisruptionPlan)
            .filter(
                DisruptionPlan.case_id == case.id,
                DisruptionPlan.status.in_(["selected", "candidate"]),
            )
            .order_by(DisruptionPlan.plan_version.desc())
            .first()
        )
        if case.state not in {"resolved", "closed"} and (
            latest_plan is None or not latest_plan.feasible
        ):
            case.state = "escalated"
            case.escalation_reason = "client_declined_pushback"
            case.updated_at = now_utc

        create_outbox_event(
            db,
            "disruption.consent_declined",
            {
                "case_id": case.id,
                "commitment_id": commitment.id,
                "booking_id": booking.id,
            },
            tenant_id=tenant_id,
        )
        db.flush()
        return NegotiationResponseResult(
            commitment=commitment,
            outcome="declined",
            re_evaluated_case_id=case.id,
        )

    # T-06: outcome == "eta_report"
    if eta_minutes is None and reported_eta_at is None:
        raise DisruptionValidationError(
            "eta_minutes or reported_eta_at is required for 'eta_report'."
        )

    reported_iso = (
        normalize_to_utc(reported_eta_at).isoformat()
        if reported_eta_at is not None
        else None
    )
    agreed_payload: Dict[str, Any] = {
        "eta_minutes": eta_minutes,
        "reported_eta_at": reported_iso,
    }

    commitment.status = "accepted"
    commitment.agreed_value_json = agreed_payload
    commitment.source_channel = source_channel
    commitment.source_message_id = source_message_id
    commitment.updated_at = now_utc

    eta_ledger_row = ClientCommitment(
        tenant_id=tenant_id,
        provider_id=case.provider_id,
        client_id=booking.client_id,
        booking_id=booking.id,
        disruption_case_id=case.id,
        commitment_type="eta_reported",
        proposed_value_json=commitment.proposed_value_json,
        agreed_value_json=agreed_payload,
        status="accepted",
        booking_version=int(booking.version or 1),
        plan_version=commitment.plan_version,
        source_channel=source_channel,
        source_message_id=source_message_id,
        recorded_at=now_utc,
        updated_at=now_utc,
    )
    db.add(eta_ledger_row)

    create_outbox_event(
        db,
        "disruption.eta_reported",
        {
            "case_id": case.id,
            "commitment_id": commitment.id,
            "booking_id": booking.id,
            "eta_minutes": eta_minutes,
        },
        tenant_id=tenant_id,
    )
    db.flush()
    return NegotiationResponseResult(
        commitment=commitment,
        outcome="eta_recorded",
        re_evaluated_case_id=case.id,
    )


def handle_no_show_threshold_breach(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    booking_id: int,
    now: Optional[datetime] = None,
) -> DisruptionCase:
    """Enforce R-15 conservative no-show default: staff escalation instead of auto-cancel."""
    case_meta = (
        db.query(DisruptionCase.provider_id)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .first()
    )
    if case_meta is None:
        raise DisruptionNotFoundError("Disruption case not found.")
    target_provider_id = int(case_meta[0])

    provider = (
        db.query(Provider)
        .filter(
            Provider.id == target_provider_id,
            Provider.tenant_id == tenant_id,
            Provider.deleted_at.is_(None),
        )
        .order_by(Provider.id.asc())
        .with_for_update()
        .first()
    )
    if provider is None:
        raise DisruptionNotFoundError("Provider not found for tenant.")

    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if case is None:
        raise DisruptionNotFoundError("Disruption case not found.")

    booking = (
        db.query(Booking)
        .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if booking is None:
        raise DisruptionNotFoundError("Booking not found for tenant.")

    now_utc = normalize_to_utc(now) if now is not None else tenant_now(tenant_id, db)
    policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=case.provider_id)

    if not policy.allow_no_show_auto_cancel:
        if case.state not in {"resolved", "closed"}:
            case.state = "escalated"
            case.escalation_reason = "no_show_threshold_exceeded_staff_review"
            case.updated_at = now_utc
        create_outbox_event(
            db,
            "disruption.no_show_staff_escalation",
            {
                "case_id": case.id,
                "booking_id": booking.id,
                "no_show_threshold_minutes": int(policy.no_show_threshold_minutes),
            },
            tenant_id=tenant_id,
        )
        db.flush()

    return case
