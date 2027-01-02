"""Durable scheduled actions with lease-based worker claims & precondition checks."""

from __future__ import annotations

import logging
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError
from sqlalchemy import and_, or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...core.state_machine import BookingStatus
from ...models.booking import Booking
from ...models.disruption import (
    ClientCommitment,
    DisruptionCase,
    OperatorScheduledAction,
)
from ...models.provider import Provider
from ...models.sms_arrival import SmsArrivalSession
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.booking_operations import ScheduledActionPreconditions
from .. import resource_service
from ..outbox_service import create_outbox_event
from ..sms.arrival_event_broker import arrival_event_broker
from ..sms.outbound_service import enqueue_outbound_message_transactional
from .booking_command_service import BookingCommandService, _lock_providers
from .disruption_engine import (
    DisruptionAuthorityError,
    DisruptionConflictError,
    DisruptionNotFoundError,
    DisruptionValidationError,
    detect_or_update_disruption,
)
from .itinerary_service import resolve_tenant_local_date
from .negotiation_service import (
    _resolve_active_sms_channel,
    request_downstream_eta_or_pushback,
)
from .operational_window import normalize_to_utc
from .operations_policy_service import get_effective_policy

logger = logging.getLogger(__name__)

ALLOWED_SCHEDULED_ACTION_TYPES = frozenset(
    {
        "send_eta_request",
        "send_booking_message",
        "reevaluate_disruption",
        "remind_operator",
        "cancel_booking",
        "reschedule_booking",
    }
)
TERMINAL_SCHEDULED_ACTION_STATUSES = frozenset(
    {"executed", "skipped", "cancelled", "failed"}
)
STAFF_CANCEL_ROLES = frozenset({"owner", "admin", "manager"})


def _parse_iso_datetime(value: Any, field_name: str) -> datetime:
    if isinstance(value, datetime):
        return normalize_to_utc(value)
    if isinstance(value, str) and value.strip():
        try:
            return normalize_to_utc(datetime.fromisoformat(value.strip()))
        except ValueError as exc:
            raise DisruptionValidationError(
                f"Invalid ISO datetime for '{field_name}'."
            ) from exc
    raise DisruptionValidationError(f"Missing or invalid '{field_name}'.")


def create_scheduled_action(
    db: Session,
    *,
    tenant_id: int,
    action_type: str,
    due_at: datetime,
    idempotency_key: str,
    provider_id: Optional[int] = None,
    booking_id: Optional[int] = None,
    disruption_case_id: Optional[int] = None,
    expires_at: Optional[datetime] = None,
    preconditions: Optional[Dict[str, Any]] = None,
    payload: Optional[Dict[str, Any]] = None,
    expected_booking_version: Optional[int] = None,
    created_by_user_id: Optional[int] = None,
    actor_role: Optional[str] = None,
    now: Optional[datetime] = None,
) -> OperatorScheduledAction:
    """Validate and persist a durable OperatorScheduledAction (flush-only)."""
    if action_type not in ALLOWED_SCHEDULED_ACTION_TYPES:
        raise DisruptionValidationError(
            f"Unsupported scheduled action_type '{action_type}'."
        )
    cleaned_key = (idempotency_key or "").strip()
    if not cleaned_key:
        raise DisruptionValidationError("idempotency_key must not be empty.")

    existing = (
        db.query(OperatorScheduledAction)
        .filter(
            OperatorScheduledAction.tenant_id == tenant_id,
            OperatorScheduledAction.idempotency_key == cleaned_key,
        )
        .first()
    )
    if existing is not None:
        if existing.action_type != action_type:
            raise DisruptionConflictError(
                "idempotency_key was already used for a different action_type."
            )
        return existing

    resolved_provider_id = provider_id
    booking: Optional[Booking] = None
    if booking_id is not None:
        booking = (
            db.query(Booking)
            .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .first()
        )
        if booking is None:
            raise DisruptionNotFoundError("Booking not found for tenant.")
        if resolved_provider_id is None:
            resolved_provider_id = booking.provider_id
        elif booking.provider_id is not None and booking.provider_id != resolved_provider_id:
            raise DisruptionValidationError(
                "provider_id does not match the target booking's provider."
            )

    if resolved_provider_id is not None:
        provider_exists = (
            db.query(Provider.id)
            .filter(
                Provider.id == resolved_provider_id,
                Provider.tenant_id == tenant_id,
                Provider.deleted_at.is_(None),
            )
            .first()
        )
        if provider_exists is None:
            raise DisruptionNotFoundError("Provider not found for tenant.")

    if disruption_case_id is not None:
        case = (
            db.query(DisruptionCase)
            .filter(
                DisruptionCase.id == disruption_case_id,
                DisruptionCase.tenant_id == tenant_id,
            )
            .first()
        )
        if case is None:
            raise DisruptionNotFoundError("DisruptionCase not found for tenant.")
        if resolved_provider_id is None:
            resolved_provider_id = case.provider_id

    policy = get_effective_policy(
        db,
        tenant_id=tenant_id,
        provider_id=resolved_provider_id,
    )

    now_utc = normalize_to_utc(now) if now is not None else datetime.now(timezone.utc)
    due_at_utc = normalize_to_utc(due_at)
    lead_seconds = (due_at_utc - now_utc).total_seconds()
    max_seconds = float(policy.scheduled_action_max_days) * 86400.0
    if lead_seconds < float(policy.scheduled_action_min_seconds) or lead_seconds > max_seconds:
        raise DisruptionValidationError(
            f"due_at must be between {policy.scheduled_action_min_seconds}s and "
            f"{policy.scheduled_action_max_days}d from now."
        )

    expires_at_utc: Optional[datetime] = None
    if expires_at is not None:
        expires_at_utc = normalize_to_utc(expires_at)
        if expires_at_utc <= due_at_utc:
            raise DisruptionValidationError("expires_at must be after due_at.")

    try:
        validated_preconditions = ScheduledActionPreconditions(**(preconditions or {}))
    except ValidationError as exc:
        raise DisruptionValidationError(f"Invalid preconditions: {exc}") from exc

    resolved_expected_version = expected_booking_version
    if validated_preconditions.require_booking_version_match:
        if booking is None:
            raise DisruptionValidationError(
                "require_booking_version_match requires booking_id."
            )
        if resolved_expected_version is None:
            resolved_expected_version = int(booking.version or 1)

    payload_dict = dict(payload or {})
    if action_type == "send_booking_message":
        if booking is None:
            raise DisruptionValidationError("send_booking_message requires booking_id.")
        if not isinstance(payload_dict.get("body"), str) or not payload_dict["body"].strip():
            raise DisruptionValidationError(
                "send_booking_message requires a non-empty 'body' in payload."
            )
    elif action_type == "reschedule_booking":
        if booking is None:
            raise DisruptionValidationError("reschedule_booking requires booking_id.")
        new_start_dt = _parse_iso_datetime(payload_dict.get("new_start"), "new_start")
        new_end_dt = _parse_iso_datetime(payload_dict.get("new_end"), "new_end")
        if new_end_dt <= new_start_dt:
            raise DisruptionValidationError("reschedule_booking requires new_end > new_start.")
    elif action_type in {"send_eta_request", "cancel_booking"}:
        if booking is None:
            raise DisruptionValidationError(f"{action_type} requires booking_id.")

    if action_type == "cancel_booking":
        has_staff_auth = (
            actor_role in STAFF_CANCEL_ROLES and created_by_user_id is not None
        )
        if not policy.allow_no_show_auto_cancel and not has_staff_auth:
            raise DisruptionAuthorityError(
                "cancel_booking requires allow_no_show_auto_cancel=True or "
                "owner/admin/manager authorization."
            )

    action = OperatorScheduledAction(
        tenant_id=tenant_id,
        provider_id=resolved_provider_id,
        booking_id=booking_id,
        disruption_case_id=disruption_case_id,
        action_type=action_type,
        due_at=due_at_utc,
        expires_at=expires_at_utc,
        preconditions_json=validated_preconditions.model_dump(),
        payload_json=payload_dict,
        status="pending",
        expected_booking_version=resolved_expected_version,
        idempotency_key=cleaned_key,
        created_by_user_id=created_by_user_id,
        created_at=now_utc,
    )
    try:
        with db.begin_nested():
            db.add(action)
            db.flush()
    except IntegrityError:
        existing = (
            db.query(OperatorScheduledAction)
            .filter(
                OperatorScheduledAction.tenant_id == tenant_id,
                OperatorScheduledAction.idempotency_key == cleaned_key,
            )
            .first()
        )
        if existing is not None:
            if existing.action_type != action_type:
                raise DisruptionConflictError(
                    "idempotency_key was already used for a different action_type."
                )
            return existing
        raise

    return action


def list_scheduled_actions(
    db: Session,
    *,
    tenant_id: int,
    status: Optional[str] = None,
    booking_id: Optional[int] = None,
    disruption_case_id: Optional[int] = None,
    limit: int = 100,
    offset: int = 0,
) -> Tuple[List[OperatorScheduledAction], int]:
    """List tenant-scoped scheduled actions ordered by due_at, id."""
    query = db.query(OperatorScheduledAction).filter(
        OperatorScheduledAction.tenant_id == tenant_id
    )
    if status is not None:
        query = query.filter(OperatorScheduledAction.status == status)
    if booking_id is not None:
        query = query.filter(OperatorScheduledAction.booking_id == booking_id)
    if disruption_case_id is not None:
        query = query.filter(
            OperatorScheduledAction.disruption_case_id == disruption_case_id
        )

    total = query.count()
    items = (
        query.order_by(OperatorScheduledAction.due_at.asc(), OperatorScheduledAction.id.asc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return items, total


def cancel_scheduled_action(
    db: Session,
    *,
    tenant_id: int,
    action_id: int,
    actor_user_id: Optional[int] = None,
) -> OperatorScheduledAction:
    """Cancel a pending OperatorScheduledAction (flush-only)."""
    action = (
        db.query(OperatorScheduledAction)
        .filter(
            OperatorScheduledAction.id == action_id,
            OperatorScheduledAction.tenant_id == tenant_id,
        )
        .with_for_update()
        .first()
    )
    if action is None:
        raise DisruptionNotFoundError("Scheduled action not found for tenant.")
    if action.status != "pending":
        raise DisruptionConflictError(
            f"Cannot cancel scheduled action in status '{action.status}'."
        )
    action.status = "cancelled"
    action.skip_or_error_reason = "cancelled_by_operator"
    action.lease_owner = None
    action.lease_token = None
    action.lease_expires_at = None
    db.flush()
    return action


def _clear_lease(action: OperatorScheduledAction) -> None:
    action.lease_owner = None
    action.lease_token = None
    action.lease_expires_at = None


def _evaluate_preconditions(
    db: Session,
    *,
    action: OperatorScheduledAction,
    booking: Optional[Booking],
    now_utc: datetime,
) -> Optional[str]:
    """Return a skip reason string if any precondition fails, else None."""
    pre = ScheduledActionPreconditions(**(action.preconditions_json or {}))

    if pre.require_booking_version_match:
        if booking is None or booking.version != action.expected_booking_version:
            return "booking_version_mismatch"

    if pre.require_booking_status_in is not None:
        if booking is None or booking.status.value not in pre.require_booking_status_in:
            return "booking_status_mismatch"

    if pre.require_not_arrived and booking is not None:
        if booking.actual_arrival_time is not None:
            return "client_already_arrived"
        arrived_sess = (
            db.query(SmsArrivalSession.id)
            .filter(
                SmsArrivalSession.booking_id == booking.id,
                SmsArrivalSession.status.notin_(["closed", "expired"]),
                SmsArrivalSession.closed_at.is_(None),
                SmsArrivalSession.arrived_at.isnot(None),
            )
            .first()
        )
        if arrived_sess is not None:
            return "client_already_arrived"

    if pre.require_no_fresh_eta and booking is not None:
        policy = get_effective_policy(
            db,
            tenant_id=action.tenant_id,
            provider_id=action.provider_id or booking.provider_id,
        )
        cutoff = now_utc - timedelta(minutes=int(policy.eta_cooldown_minutes))
        fresh_eta = (
            db.query(ClientCommitment.id)
            .filter(
                ClientCommitment.booking_id == booking.id,
                ClientCommitment.commitment_type == "eta_reported",
                ClientCommitment.status == "accepted",
                ClientCommitment.recorded_at >= cutoff,
            )
            .first()
        )
        if fresh_eta is not None:
            return "fresh_eta_present"

    if pre.require_no_active_negotiation and booking is not None:
        active_neg = (
            db.query(ClientCommitment.id)
            .filter(
                ClientCommitment.booking_id == booking.id,
                ClientCommitment.status == "pending",
                or_(
                    ClientCommitment.expires_at.is_(None),
                    ClientCommitment.expires_at > now_utc,
                ),
            )
            .first()
        )
        if active_neg is not None:
            return "active_negotiation_present"

    return None


def process_due_scheduled_actions(
    db: Session,
    *,
    now: Optional[datetime] = None,
    worker_id: Optional[str] = None,
    tenant_id: Optional[int] = None,
    exclude_sandbox: bool = False,
    batch_size: int = 50,
    lease_seconds: int = 60,
) -> Dict[str, int]:
    """Claim and execute due OperatorScheduledAction rows with lease fencing."""
    now_utc = normalize_to_utc(now) if now is not None else datetime.now(timezone.utc)
    effective_worker_id = worker_id or f"scheduled-action-worker:{uuid.uuid4().hex[:8]}"
    stats: Dict[str, int] = {
        "claimed": 0,
        "executed": 0,
        "skipped": 0,
        "failed": 0,
        "fenced": 0,
    }

    candidate_q = db.query(OperatorScheduledAction.id).filter(
        or_(
            and_(
                OperatorScheduledAction.status == "pending",
                OperatorScheduledAction.due_at <= now_utc,
            ),
            and_(
                OperatorScheduledAction.status == "processing",
                OperatorScheduledAction.lease_expires_at.isnot(None),
                OperatorScheduledAction.lease_expires_at <= now_utc,
            ),
        )
    )
    if tenant_id is not None:
        candidate_q = candidate_q.filter(OperatorScheduledAction.tenant_id == tenant_id)
    elif exclude_sandbox:
        candidate_q = candidate_q.join(
            Tenant, Tenant.id == OperatorScheduledAction.tenant_id
        ).filter(Tenant.is_sandbox.is_(False))

    candidate_ids = [
        row[0]
        for row in candidate_q.order_by(
            OperatorScheduledAction.due_at.asc(),
            OperatorScheduledAction.id.asc(),
        )
        .limit(batch_size)
        .all()
    ]

    claimed_leases: List[Tuple[int, str]] = []
    for action_id in candidate_ids:
        lease_token = uuid.uuid4().hex
        lease_expires_at = now_utc + timedelta(seconds=lease_seconds)
        updated = (
            db.query(OperatorScheduledAction)
            .filter(
                OperatorScheduledAction.id == action_id,
                or_(
                    and_(
                        OperatorScheduledAction.status == "pending",
                        OperatorScheduledAction.due_at <= now_utc,
                    ),
                    and_(
                        OperatorScheduledAction.status == "processing",
                        OperatorScheduledAction.lease_expires_at.isnot(None),
                        OperatorScheduledAction.lease_expires_at <= now_utc,
                    ),
                ),
            )
            .update(
                {
                    "status": "processing",
                    "lease_owner": effective_worker_id,
                    "lease_token": lease_token,
                    "lease_expires_at": lease_expires_at,
                },
                synchronize_session=False,
            )
        )
        if updated == 1:
            db.commit()
            claimed_leases.append((action_id, lease_token))
            stats["claimed"] += 1
        else:
            db.rollback()

    for action_id, lease_token in claimed_leases:
        staged_sse: Optional[Tuple[int, str, Dict[str, Any]]] = None
        try:
            action = (
                db.query(OperatorScheduledAction)
                .filter(OperatorScheduledAction.id == action_id)
                .first()
            )
            if (
                action is None
                or action.status != "processing"
                or action.lease_token != lease_token
            ):
                db.rollback()
                stats["fenced"] += 1
                continue

            if action.expires_at is not None and normalize_to_utc(action.expires_at) <= now_utc:
                action.status = "skipped"
                action.skip_or_error_reason = "action_expired"
                action.executed_at = now_utc
                _clear_lease(action)
                db.commit()
                stats["skipped"] += 1
                continue

            initial_booking: Optional[Booking] = None
            if action.booking_id is not None:
                initial_booking = (
                    db.query(Booking)
                    .filter(
                        Booking.id == action.booking_id,
                        Booking.tenant_id == action.tenant_id,
                    )
                    .first()
                )

            # Canonical lock order: Provider -> Resource -> DisruptionCase -> Booking -> OperatorScheduledAction
            lock_provider_id = action.provider_id or (
                initial_booking.provider_id if initial_booking is not None else None
            )
            if lock_provider_id is not None:
                _lock_providers(
                    db,
                    tenant_id=action.tenant_id,
                    provider_ids=[int(lock_provider_id)],
                )

            if initial_booking is not None:
                resource_service.lock_resources_for_service(
                    db,
                    tenant_id=action.tenant_id,
                    service_id=initial_booking.service_id,
                    location_id=initial_booking.location_id,
                )

            locked_case: Optional[DisruptionCase] = None
            if action.disruption_case_id is not None:
                locked_case = (
                    db.query(DisruptionCase)
                    .filter(
                        DisruptionCase.id == action.disruption_case_id,
                        DisruptionCase.tenant_id == action.tenant_id,
                    )
                    .with_for_update()
                    .first()
                )

            booking: Optional[Booking] = None
            if action.booking_id is not None:
                booking = (
                    db.query(Booking)
                    .filter(
                        Booking.id == action.booking_id,
                        Booking.tenant_id == action.tenant_id,
                    )
                    .with_for_update()
                    .first()
                )

            action = (
                db.query(OperatorScheduledAction)
                .filter(
                    OperatorScheduledAction.id == action_id,
                    OperatorScheduledAction.lease_token == lease_token,
                    OperatorScheduledAction.status == "processing",
                )
                .with_for_update()
                .first()
            )
            if action is None:
                db.rollback()
                stats["fenced"] += 1
                continue

            skip_reason = _evaluate_preconditions(
                db,
                action=action,
                booking=booking,
                now_utc=now_utc,
            )
            if skip_reason is not None:
                action.status = "skipped"
                action.skip_or_error_reason = skip_reason
                action.executed_at = now_utc
                _clear_lease(action)
                db.commit()
                stats["skipped"] += 1
                continue

            payload = dict(action.payload_json or {})

            if action.action_type == "reevaluate_disruption":
                resolved_pid = (
                    action.provider_id
                    or (booking.provider_id if booking is not None else None)
                    or (locked_case.provider_id if locked_case is not None else None)
                )
                if resolved_pid is None:
                    raise DisruptionValidationError(
                        "reevaluate_disruption requires a resolved provider_id."
                    )
                raw_date = payload.get("target_local_date")
                if isinstance(raw_date, str) and raw_date.strip():
                    target_date = date.fromisoformat(raw_date.strip())
                elif locked_case is not None:
                    target_date = locked_case.target_local_date
                else:
                    target_date = resolve_tenant_local_date(
                        db,
                        tenant_id=action.tenant_id,
                        at_utc=now_utc,
                    )
                detect_or_update_disruption(
                    db,
                    tenant_id=action.tenant_id,
                    provider_id=int(resolved_pid),
                    target_local_date=target_date,
                    trigger_source="scheduled_action",
                    now=now_utc,
                )

            elif action.action_type == "send_eta_request":
                if action.booking_id is None:
                    raise DisruptionValidationError("send_eta_request requires booking_id.")
                request_downstream_eta_or_pushback(
                    db,
                    tenant_id=action.tenant_id,
                    case_id=action.disruption_case_id,
                    booking_id=action.booking_id,
                    negotiation_type="eta_request",
                    operator_triggered=bool(action.created_by_user_id),
                    actor_user_id=action.created_by_user_id,
                    now=now_utc,
                )

            elif action.action_type == "send_booking_message":
                if booking is None:
                    raise DisruptionNotFoundError("Target booking not found.")
                if booking.provider_id is None or booking.client_id is None:
                    raise DisruptionValidationError(
                        "Booking must have provider_id and client_id for SMS."
                    )
                account, conversation = _resolve_active_sms_channel(
                    db,
                    tenant_id=action.tenant_id,
                    provider_id=int(booking.provider_id),
                    client_id=int(booking.client_id),
                )
                enqueue_outbound_message_transactional(
                    db=db,
                    account=account,
                    conversation=conversation,
                    body=str(payload.get("body", "")),
                    author_type="staff" if action.created_by_user_id else "system",
                    author_id=action.created_by_user_id,
                    status="queued",
                    client_request_id=f"sched-action:{action.id}",
                    commit_metering=False,
                    expected_booking_id=booking.id,
                    expected_booking_version=booking.version,
                    expected_booking_status=booking.status.value,
                    expected_booking_start_at=booking.start_time,
                )

            elif action.action_type == "remind_operator":
                reminder_payload = {
                    "scheduled_action_id": action.id,
                    "tenant_id": action.tenant_id,
                    "provider_id": action.provider_id,
                    "booking_id": action.booking_id,
                    "disruption_case_id": action.disruption_case_id,
                    "message": payload.get("message") or "Scheduled operator reminder.",
                }
                create_outbox_event(
                    db,
                    event_type="operations.operator_reminder",
                    payload=reminder_payload,
                    tenant_id=action.tenant_id,
                )
                staged_sse = (
                    action.tenant_id,
                    "operator_reminder",
                    reminder_payload,
                )

            elif action.action_type == "cancel_booking":
                if booking is None:
                    raise DisruptionNotFoundError("Target booking not found.")
                policy = get_effective_policy(
                    db,
                    tenant_id=action.tenant_id,
                    provider_id=action.provider_id or booking.provider_id,
                )
                if not policy.allow_no_show_auto_cancel:
                    if action.created_by_user_id is None:
                        raise DisruptionAuthorityError(
                            "cancel_booking denied: no-show auto-cancel disabled and no creator."
                        )
                    creator = (
                        db.query(User)
                        .filter(
                            User.id == action.created_by_user_id,
                            User.tenant_id == action.tenant_id,
                        )
                        .first()
                    )
                    if creator is None or creator.role not in STAFF_CANCEL_ROLES:
                        raise DisruptionAuthorityError(
                            "cancel_booking denied: creator missing or staff role revoked."
                        )

                BookingCommandService.transition_status(
                    db,
                    tenant_id=action.tenant_id,
                    booking_id=booking.id,
                    target_status=BookingStatus.CANCELLED,
                    expected_version=action.expected_booking_version,
                    reason=str(payload.get("reason") or "scheduled_action_cancel"),
                    actor_user_id=action.created_by_user_id,
                    source="scheduled_action",
                )

            elif action.action_type == "reschedule_booking":
                if booking is None:
                    raise DisruptionNotFoundError("Target booking not found.")
                new_start_dt = _parse_iso_datetime(payload.get("new_start"), "new_start")
                new_end_dt = _parse_iso_datetime(payload.get("new_end"), "new_end")
                BookingCommandService.reschedule_booking(
                    db,
                    tenant_id=action.tenant_id,
                    booking_id=booking.id,
                    new_start=new_start_dt,
                    new_end=new_end_dt,
                    expected_version=action.expected_booking_version,
                    actor_user_id=action.created_by_user_id,
                    source="scheduled_action",
                )

            # Stale-worker lease fence before commit (T-37)
            fenced_action = (
                db.query(OperatorScheduledAction)
                .filter(
                    OperatorScheduledAction.id == action_id,
                    OperatorScheduledAction.lease_token == lease_token,
                    OperatorScheduledAction.status == "processing",
                )
                .with_for_update()
                .first()
            )
            if fenced_action is None:
                db.rollback()
                stats["fenced"] += 1
                continue

            fenced_action.status = "executed"
            fenced_action.executed_at = now_utc
            _clear_lease(fenced_action)
            db.commit()
            stats["executed"] += 1

            if staged_sse is not None:
                sse_tenant_id, sse_event, sse_data = staged_sse
                arrival_event_broker.publish_tenant_event(
                    sse_tenant_id,
                    sse_event,
                    sse_data,
                )

        except Exception as exc:
            db.rollback()
            logger.error(
                "scheduled_action_execution_failed action_id=%s error=%s",
                action_id,
                type(exc).__name__,
            )
            failed_action = (
                db.query(OperatorScheduledAction)
                .filter(
                    OperatorScheduledAction.id == action_id,
                    OperatorScheduledAction.lease_token == lease_token,
                    OperatorScheduledAction.status == "processing",
                )
                .first()
            )
            if failed_action is not None:
                failed_action.status = "failed"
                failed_action.skip_or_error_reason = f"{type(exc).__name__}: {str(exc)[:500]}"
                failed_action.executed_at = now_utc
                _clear_lease(failed_action)
                db.commit()
                stats["failed"] += 1
            else:
                stats["fenced"] += 1

    return stats
