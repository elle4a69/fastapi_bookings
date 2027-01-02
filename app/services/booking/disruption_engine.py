"""Multi-Booking Disruption Engine (R-03, R-11, R-16, Spec §§6 & 9).

Provides:
- detect_or_update_disruption: single active DisruptionCase per (tenant_id, provider_id, target_local_date)
- evaluate_and_rank_candidate_plans: deterministic candidate generation + lexicographic scoring
- preview_disruption_impact: strictly read-only simulation on detached copies
- commit_disruption_plan: atomic swap-safe Release-All -> Reallocate-All with sorted locks
- pause_disruption_case, resume_disruption_case, escalate_disruption_case, close_disruption_case
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import HTTPException
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...core.state_machine import BookingStatus
from ...models.booking import Booking, ServiceMode
from ...models.booking_slot_allocation import BookingSlotAllocation
from ...models.disruption import (
    DisruptionCase,
    DisruptionParticipant,
    DisruptionPlan,
)
from ...models.outbox import BookingEvent, BookingEventType
from ...models.provider import Provider
from ...models.resource import Resource, ServiceResourceRequirement
from ...models.schedule import BlockedTime
from ...models.service import Service
from .. import resource_service
from ..outbox_service import create_outbox_event
from ..scheduling_utils import resolve_effective_buffers
from . import itinerary_service, slot_allocation_service
from .booking_command_service import (
    TERMINAL_BOOKING_STATUSES,
    _reconcile_reschedule_side_effects,
    tenant_now,
)
from .itinerary_service import (
    recalculate_provider_itinerary,
    resolve_provider_base_location,
    resolve_provider_shift,
)
from .operational_window import get_operational_window_calculator, normalize_to_utc
from .operations_policy_service import (
    EffectiveOperationsPolicy,
    get_effective_policy,
)
from .schedule_projection_service import (
    ProjectedAppointment,
    ScheduleProjection,
    _evaluate_timeline,
    _resolve_tz_for_provider,
    project_provider_schedule,
)


class DisruptionError(Exception):
    """Base error for disruption engine operations."""


class DisruptionNotFoundError(DisruptionError):
    """Raised when a disruption case, plan, or provider is not found (HTTP 404)."""


class DisruptionValidationError(DisruptionError):
    """Raised on invalid disruption action or payload (HTTP 422)."""


class DisruptionConflictError(DisruptionError):
    """Raised on version mismatch, policy drift, or scheduling collision (HTTP 409)."""


class DisruptionAuthorityError(DisruptionError):
    """Raised when policy autonomy_level forbids autonomous execution (HTTP 403)."""


@dataclass
class CandidatePlanEvaluation:
    plan_key: str
    feasible: bool
    hard_constraint_violations: List[str]
    score_tuple: List[int]
    rationale: str
    steps: List[Dict[str, Any]]


def _is_threshold_exceeded(
    appt: ProjectedAppointment,
    policy: EffectiveOperationsPolicy,
) -> bool:
    if appt.overlaps_shift:
        return True
    if policy.delay_threshold_strict_gt:
        return appt.predicted_wait_minutes > policy.delay_intervention_threshold_minutes
    return appt.predicted_wait_minutes >= policy.delay_intervention_threshold_minutes


def _compute_schedule_version_snapshot(bookings: List[Booking]) -> str:
    rows = sorted(
        (
            int(b.id),
            int(b.version or 1),
            normalize_to_utc(b.start_time).isoformat() if b.start_time else "",
            normalize_to_utc(b.end_time).isoformat() if b.end_time else "",
            b.status.value if isinstance(b.status, BookingStatus) else str(b.status),
        )
        for b in bookings
    )
    digest = hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode("utf-8")).hexdigest()
    return digest[:32]


def _load_day_bookings_and_blocks(
    db: Session,
    *,
    tenant_id: int,
    provider: Provider,
    target_local_date: date,
) -> Tuple[List[Booking], List[BlockedTime], datetime, datetime]:
    tenant_tz = _resolve_tz_for_provider(db, provider)
    day_start = datetime.combine(target_local_date, time.min, tzinfo=tenant_tz).astimezone(
        timezone.utc
    )
    day_end = datetime.combine(target_local_date, time.max, tzinfo=tenant_tz).astimezone(
        timezone.utc
    )
    bookings = (
        db.query(Booking)
        .filter(
            Booking.tenant_id == tenant_id,
            Booking.provider_id == provider.id,
            Booking.status.notin_([BookingStatus.CANCELLED, BookingStatus.NO_SHOW]),
            Booking.start_time >= day_start,
            Booking.start_time <= day_end,
        )
        .order_by(Booking.start_time.asc(), Booking.id.asc())
        .all()
    )
    blocked_times = (
        db.query(BlockedTime)
        .filter(
            BlockedTime.tenant_id == tenant_id,
            BlockedTime.active.is_(True),
            (BlockedTime.provider_id == provider.id) | (BlockedTime.provider_id.is_(None)),
            BlockedTime.start_time < day_end,
            BlockedTime.end_time > day_start,
        )
        .all()
    )
    return bookings, blocked_times, day_start, day_end


def _evaluate_move_candidate(
    *,
    plan_key: str,
    candidate_kind_rank: int,
    ignore_in_call_buffers: bool,
    projection: ScheduleProjection,
    bookings_by_id: Dict[int, Any],
    policy: EffectiveOperationsPolicy,
    consent_by_booking_id: Dict[int, str],
    blocked_times: List[BlockedTime],
    existing_slots: List[BookingSlotAllocation],
) -> CandidatePlanEvaluation:
    steps: List[Dict[str, Any]] = []
    violations: List[str] = []
    moved_ids: Set[int] = set()
    moved_windows: List[Tuple[int, datetime, datetime, datetime, datetime]] = []

    prev_free_time: Optional[datetime] = None
    max_pushback = 0
    total_shift = 0
    remaining_wait = 0

    for idx, appt in enumerate(projection.appointments):
        b_id = appt.booking_id
        is_outcall = appt.service_mode == ServiceMode.OUT_CALL.value
        if ignore_in_call_buffers and not is_outcall:
            pre_buf = 0
            post_buf = 0
            step_ignore_buffers = True
        else:
            pre_buf = appt.pre_buffer_minutes
            post_buf = appt.post_buffer_minutes
            step_ignore_buffers = appt.ignore_buffers

        required_prep = timedelta(minutes=(pre_buf + appt.inbound_travel_minutes))
        onward_td = timedelta(minutes=(post_buf + appt.onward_travel_minutes))

        proposed_start = appt.client_start
        proposed_end = appt.client_end
        pushback_mins = 0

        if idx > 0 and prev_free_time is not None:
            needed_start = prev_free_time + required_prep
            if needed_start > appt.client_start:
                diff_secs = (needed_start - appt.client_start).total_seconds()
                pushback_mins = int(math.ceil(diff_secs / 60.0))
                proposed_start = appt.client_start + timedelta(minutes=pushback_mins)
                proposed_end = appt.client_end + timedelta(minutes=pushback_mins)

        needs_move = pushback_mins > 0 or (
            ignore_in_call_buffers
            and not is_outcall
            and not appt.ignore_buffers
            and (appt.overlaps_previous or appt.predicted_wait_minutes > 0)
        )

        if needs_move and b_id is not None:
            moved_ids.add(b_id)
            max_pushback = max(max_pushback, pushback_mins)
            total_shift += pushback_mins
            steps.append(
                {
                    "booking_id": b_id,
                    "action": "reschedule",
                    "original_start": appt.client_start.isoformat(),
                    "original_end": appt.client_end.isoformat(),
                    "proposed_start": proposed_start.isoformat(),
                    "proposed_end": proposed_end.isoformat(),
                    "pushback_minutes": pushback_mins,
                    "ignore_buffers": step_ignore_buffers,
                }
            )
            op_start = proposed_start - required_prep
            op_end = proposed_end + onward_td
            moved_windows.append((b_id, proposed_start, proposed_end, op_start, op_end))

            if pushback_mins > policy.max_auto_pushback_minutes:
                if "EXCEEDS_MAX_PUSHBACK" not in violations:
                    violations.append("EXCEEDS_MAX_PUSHBACK")

            if not projection.is_working_day:
                if "OUTSIDE_PROVIDER_SHIFT" not in violations:
                    violations.append("OUTSIDE_PROVIDER_SHIFT")
            else:
                if projection.shift_start is not None and op_start < projection.shift_start:
                    if "OUTSIDE_PROVIDER_SHIFT" not in violations:
                        violations.append("OUTSIDE_PROVIDER_SHIFT")
                if projection.shift_end is not None and op_end > projection.shift_end:
                    if "OUTSIDE_PROVIDER_SHIFT" not in violations:
                        violations.append("OUTSIDE_PROVIDER_SHIFT")

            for bt in blocked_times:
                bt_start = normalize_to_utc(bt.start_time)
                bt_end = normalize_to_utc(bt.end_time)
                if bt_start < op_end and bt_end > op_start:
                    if "BLOCKED_TIME_CONFLICT" not in violations:
                        violations.append("BLOCKED_TIME_CONFLICT")

            b_obj = bookings_by_id.get(b_id)
            if b_obj is not None:
                orig_dur = normalize_to_utc(b_obj.end_time) - normalize_to_utc(b_obj.start_time)
                new_dur = proposed_end - proposed_start
                if new_dur < orig_dur and not policy.allow_shortened_service:
                    if "SHORTENED_SERVICE_FORBIDDEN" not in violations:
                        violations.append("SHORTENED_SERVICE_FORBIDDEN")

            if policy.require_explicit_client_consent:
                if consent_by_booking_id.get(b_id, "not_requested") != "granted":
                    if "MISSING_CLIENT_CONSENT" not in violations:
                        violations.append("MISSING_CLIENT_CONSENT")

            prev_free_time = proposed_end + timedelta(minutes=post_buf)
        else:
            effective_end = max(appt.forecast_end, appt.client_end)
            prev_free_time = effective_end + timedelta(minutes=post_buf)
            if idx == 0 and appt.overlaps_shift:
                if "OUTSIDE_PROVIDER_SHIFT" not in violations:
                    violations.append("OUTSIDE_PROVIDER_SHIFT")

    if len(moved_ids) > policy.max_affected_bookings:
        violations.append("EXCEEDS_MAX_AFFECTED_BOOKINGS")

    # Check non-moved slot allocation collisions
    non_moved_slots = [
        normalize_to_utc(s.slot_start)
        for s in existing_slots
        if s.booking_id not in moved_ids
    ]
    for b_id, _ps, _pe, op_start, op_end in moved_windows:
        for slot_dt in non_moved_slots:
            slot_end = slot_dt + timedelta(minutes=slot_allocation_service.SLOT_GRANULARITY_MINUTES)
            if slot_dt < op_end and slot_end > op_start:
                if "SLOT_CAPACITY_CONFLICT" not in violations:
                    violations.append("SLOT_CAPACITY_CONFLICT")
                break

    feasible = len(violations) == 0
    score_tuple = [
        0 if feasible else 1,
        remaining_wait,
        len(steps),
        max_pushback,
        total_shift,
        candidate_kind_rank,
    ]
    rationale = (
        f"{plan_key}: moves {len(steps)} booking(s), max pushback {max_pushback}m"
        if steps
        else f"{plan_key}: no schedule moves required"
    )
    return CandidatePlanEvaluation(
        plan_key=plan_key,
        feasible=feasible,
        hard_constraint_violations=violations,
        score_tuple=score_tuple,
        rationale=rationale,
        steps=steps,
    )


def evaluate_and_rank_candidate_plans(
    *,
    projection: ScheduleProjection,
    bookings_by_id: Dict[int, Any],
    policy: EffectiveOperationsPolicy,
    consent_by_booking_id: Optional[Dict[int, str]] = None,
    blocked_times: Optional[List[BlockedTime]] = None,
    existing_slots: Optional[List[BookingSlotAllocation]] = None,
) -> List[CandidatePlanEvaluation]:
    """Deterministically generate and lexicographically rank candidate disruption plans."""
    consents = consent_by_booking_id or {}
    blocks = blocked_times or []
    slots = existing_slots or []

    candidates: List[CandidatePlanEvaluation] = []

    cascade_eval = _evaluate_move_candidate(
        plan_key="push_downstream_cascade",
        candidate_kind_rank=0,
        ignore_in_call_buffers=False,
        projection=projection,
        bookings_by_id=bookings_by_id,
        policy=policy,
        consent_by_booking_id=consents,
        blocked_times=blocks,
        existing_slots=slots,
    )
    candidates.append(cascade_eval)

    has_in_call_with_buffers = any(
        a.service_mode != ServiceMode.OUT_CALL.value
        and not a.ignore_buffers
        and (a.pre_buffer_minutes > 0 or a.post_buffer_minutes > 0)
        for a in projection.appointments
    )
    if has_in_call_with_buffers:
        trim_eval = _evaluate_move_candidate(
            plan_key="push_with_in_call_buffer_trim",
            candidate_kind_rank=1,
            ignore_in_call_buffers=True,
            projection=projection,
            bookings_by_id=bookings_by_id,
            policy=policy,
            consent_by_booking_id=consents,
            blocked_times=blocks,
            existing_slots=slots,
        )
        candidates.append(trim_eval)

    observe_eval = CandidatePlanEvaluation(
        plan_key="observe_only",
        feasible=True,
        hard_constraint_violations=[],
        score_tuple=[
            0,
            projection.total_predicted_wait_minutes,
            0,
            0,
            0,
            2,
        ],
        rationale=(
            f"observe_only: no schedule moves; total predicted wait "
            f"{projection.total_predicted_wait_minutes}m"
        ),
        steps=[],
    )
    candidates.append(observe_eval)

    candidates.sort(key=lambda c: tuple(c.score_tuple))
    return candidates


def _detached_booking_copy(booking: Booking, simulated_end: Optional[datetime] = None) -> SimpleNamespace:
    return SimpleNamespace(
        id=booking.id,
        start_time=booking.start_time,
        end_time=booking.end_time,
        service_mode=booking.service_mode,
        ignore_buffers=bool(getattr(booking, "ignore_buffers", False)),
        service=booking.service,
        service_address=booking.service_address,
        client_suburb=booking.client_suburb,
        actual_arrival_time=booking.actual_arrival_time,
        actual_start_time=booking.actual_start_time,
        actual_end_time=simulated_end if simulated_end is not None else booking.actual_end_time,
        status=booking.status,
    )


def preview_disruption_impact(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    target_local_date: date,
    trigger_booking_id: Optional[int] = None,
    simulated_delay_minutes: Optional[int] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Strictly read-only simulation of disruption impact and ranked candidate plans."""
    provider = (
        db.query(Provider)
        .filter(
            Provider.id == provider_id,
            Provider.tenant_id == tenant_id,
            Provider.deleted_at.is_(None),
        )
        .first()
    )
    if provider is None:
        raise DisruptionNotFoundError("Provider not found for tenant.")

    if trigger_booking_id is not None:
        trigger_booking = (
            db.query(Booking)
            .filter(
                Booking.id == trigger_booking_id,
                Booking.tenant_id == tenant_id,
                Booking.provider_id == provider_id,
            )
            .first()
        )
        if trigger_booking is None:
            raise DisruptionNotFoundError("Trigger booking not found for provider and tenant.")

    policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=provider_id)
    bookings, blocked_times, day_start, day_end = _load_day_bookings_and_blocks(
        db,
        tenant_id=tenant_id,
        provider=provider,
        target_local_date=target_local_date,
    )
    bookings_by_id = {b.id: b for b in bookings}

    if simulated_delay_minutes is not None and trigger_booking_id is not None:
        tenant_tz = _resolve_tz_for_provider(db, provider)
        is_working_day, shift_start, shift_end = resolve_provider_shift(
            db, provider, target_local_date, tenant_tz=tenant_tz
        )
        t_calc = get_operational_window_calculator().travel_calc
        base_loc = resolve_provider_base_location(provider)
        in_call_loc = getattr(provider, "in_call_address", None) or str(base_loc)
        now_utc = normalize_to_utc(now) if now is not None else None

        detached_items = []
        for b in bookings:
            sim_end = None
            if b.id == trigger_booking_id:
                base_end = normalize_to_utc(b.actual_end_time or b.end_time)
                sim_end = base_end + timedelta(minutes=int(simulated_delay_minutes))
            detached_items.append(_detached_booking_copy(b, simulated_end=sim_end))

        appts, overlaps, total_wait = _evaluate_timeline(
            items=detached_items,
            base_loc=base_loc,
            in_call_loc=in_call_loc,
            is_working_day=is_working_day,
            shift_start=shift_start,
            shift_end=shift_end,
            day_start=day_start,
            now_utc=now_utc,
            t_calc=t_calc,
        )
        projection = ScheduleProjection(
            provider_id=provider.id,
            target_date=target_local_date.isoformat(),
            is_working_day=is_working_day,
            shift_start=shift_start,
            shift_end=shift_end,
            appointments=appts,
            forecast_overlaps=overlaps,
            total_predicted_wait_minutes=total_wait,
        )
    else:
        projection = project_provider_schedule(
            db,
            provider_id=provider_id,
            target_date=target_local_date,
            now=now,
        )

    existing_slots = (
        db.query(BookingSlotAllocation)
        .filter(
            BookingSlotAllocation.provider_id == provider_id,
            BookingSlotAllocation.slot_start >= day_start - timedelta(hours=4),
            BookingSlotAllocation.slot_start <= day_end + timedelta(hours=4),
        )
        .all()
    )

    candidates = evaluate_and_rank_candidate_plans(
        projection=projection,
        bookings_by_id=bookings_by_id,
        policy=policy,
        consent_by_booking_id={},
        blocked_times=blocked_times,
        existing_slots=existing_slots,
    )

    disrupted_ids = [
        a.booking_id
        for a in projection.appointments
        if a.booking_id is not None and _is_threshold_exceeded(a, policy)
    ]

    return {
        "provider_id": provider.id,
        "target_local_date": target_local_date,
        "policy_version": policy.policy_version,
        "autonomy_level": policy.autonomy_level,
        "is_working_day": projection.is_working_day,
        "shift_start": projection.shift_start,
        "shift_end": projection.shift_end,
        "total_predicted_wait_minutes": projection.total_predicted_wait_minutes,
        "disrupted_booking_ids": disrupted_ids,
        "appointments": projection.appointments,
        "candidate_plans": candidates,
    }


def _select_primary_plan(candidates: List[CandidatePlanEvaluation]) -> CandidatePlanEvaluation:
    move_candidates = [c for c in candidates if c.plan_key != "observe_only"]
    feasible_moves = [c for c in move_candidates if c.feasible]
    if feasible_moves:
        return feasible_moves[0]

    # Check if any move candidate is physically/schedule-feasible (only missing consent)
    consent_only_moves = [
        c
        for c in move_candidates
        if c.hard_constraint_violations == ["MISSING_CLIENT_CONSENT"]
    ]
    if consent_only_moves:
        return consent_only_moves[0]

    if move_candidates:
        return move_candidates[0]
    return candidates[0]


def detect_or_update_disruption(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    target_local_date: date,
    trigger_source: str,
    correlation_id: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Optional[DisruptionCase]:
    """Detect or converge disruptions into the single active DisruptionCase for provider/day."""
    provider = (
        db.query(Provider)
        .filter(
            Provider.id == provider_id,
            Provider.tenant_id == tenant_id,
            Provider.deleted_at.is_(None),
        )
        .first()
    )
    if provider is None:
        raise DisruptionNotFoundError("Provider not found for tenant.")

    now_utc = normalize_to_utc(now) if now is not None else tenant_now(tenant_id, db)
    policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=provider_id)
    projection = project_provider_schedule(
        db,
        provider_id=provider_id,
        target_date=target_local_date,
        now=now_utc,
    )

    disrupted_appts = [
        a for a in projection.appointments if _is_threshold_exceeded(a, policy)
    ]

    active_case = (
        db.query(DisruptionCase)
        .filter(
            DisruptionCase.tenant_id == tenant_id,
            DisruptionCase.provider_id == provider_id,
            DisruptionCase.target_local_date == target_local_date,
            DisruptionCase.state.notin_(["resolved", "closed"]),
        )
        .with_for_update()
        .first()
    )

    if not disrupted_appts:
        if active_case is None:
            return None
        active_case.state = "resolved"
        active_case.resolved_at = now_utc
        active_case.next_evaluation_at = None
        active_case.updated_at = now_utc
        db.flush()
        return active_case

    bookings, blocked_times, day_start, day_end = _load_day_bookings_and_blocks(
        db,
        tenant_id=tenant_id,
        provider=provider,
        target_local_date=target_local_date,
    )
    bookings_by_id = {b.id: b for b in bookings}
    schedule_snapshot = _compute_schedule_version_snapshot(bookings)

    if active_case is None:
        new_case = DisruptionCase(
            tenant_id=tenant_id,
            provider_id=provider_id,
            target_local_date=target_local_date,
            state="open",
            trigger_source=trigger_source,
            correlation_id=correlation_id,
            policy_version=policy.policy_version,
            schedule_version_snapshot=schedule_snapshot,
            created_at=now_utc,
            updated_at=now_utc,
        )
        try:
            with db.begin_nested():
                db.add(new_case)
                db.flush()
            active_case = new_case
        except IntegrityError:
            active_case = (
                db.query(DisruptionCase)
                .filter(
                    DisruptionCase.tenant_id == tenant_id,
                    DisruptionCase.provider_id == provider_id,
                    DisruptionCase.target_local_date == target_local_date,
                    DisruptionCase.state.notin_(["resolved", "closed"]),
                )
                .with_for_update()
                .first()
            )
            if active_case is None:
                raise
    else:
        active_case.policy_version = policy.policy_version
        active_case.schedule_version_snapshot = schedule_snapshot
        if correlation_id:
            active_case.correlation_id = correlation_id
        active_case.updated_at = now_utc

    existing_participants = {
        p.booking_id: p
        for p in (
            db.query(DisruptionParticipant)
            .filter(DisruptionParticipant.case_id == active_case.id)
            .all()
        )
    }

    # Determine roles: trigger vs downstream
    disrupted_ids = {a.booking_id for a in disrupted_appts if a.booking_id is not None}
    participant_appts: List[Tuple[ProjectedAppointment, str]] = []
    for idx, appt in enumerate(projection.appointments):
        if appt.booking_id is None:
            continue
        is_disrupted = appt.booking_id in disrupted_ids
        next_is_disrupted = (
            idx + 1 < len(projection.appointments)
            and projection.appointments[idx + 1].booking_id in disrupted_ids
            and projection.appointments[idx + 1].overlaps_previous
        )
        if is_disrupted and idx == 0:
            participant_appts.append((appt, "trigger"))
        elif next_is_disrupted and not is_disrupted:
            participant_appts.append((appt, "trigger"))
        elif is_disrupted:
            participant_appts.append((appt, "downstream"))

    consent_by_booking_id: Dict[int, str] = {}
    for appt, role in participant_appts:
        b_id = appt.booking_id
        b_obj = bookings_by_id.get(b_id)
        if b_obj is None:
            continue
        b_ver = int(b_obj.version or 1)
        part = existing_participants.get(b_id)
        if part is None:
            part = DisruptionParticipant(
                case_id=active_case.id,
                booking_id=b_id,
                booking_version_snapshot=b_ver,
                role=role,
                original_start_time=appt.client_start,
                original_end_time=appt.client_end,
                projected_start_time=appt.forecast_start,
                projected_end_time=appt.forecast_end,
                predicted_wait_minutes=appt.predicted_wait_minutes,
                consent_status="not_requested",
            )
            db.add(part)
            existing_participants[b_id] = part
        else:
            if int(part.booking_version_snapshot) != b_ver:
                part.consent_status = "not_requested"
                part.consent_recorded_at = None
                part.consent_evidence_ref = None
            part.booking_version_snapshot = b_ver
            part.role = role
            part.original_start_time = appt.client_start
            part.original_end_time = appt.client_end
            part.projected_start_time = appt.forecast_start
            part.projected_end_time = appt.forecast_end
            part.predicted_wait_minutes = appt.predicted_wait_minutes

        consent_by_booking_id[b_id] = part.consent_status

    db.flush()

    if active_case.state == "paused":
        return active_case

    existing_slots = (
        db.query(BookingSlotAllocation)
        .filter(
            BookingSlotAllocation.provider_id == provider_id,
            BookingSlotAllocation.slot_start >= day_start - timedelta(hours=4),
            BookingSlotAllocation.slot_start <= day_end + timedelta(hours=4),
        )
        .all()
    )

    candidates = evaluate_and_rank_candidate_plans(
        projection=projection,
        bookings_by_id=bookings_by_id,
        policy=policy,
        consent_by_booking_id=consent_by_booking_id,
        blocked_times=blocked_times,
        existing_slots=existing_slots,
    )
    primary = _select_primary_plan(candidates)

    # Supersede prior candidate/selected plans
    prior_plans = (
        db.query(DisruptionPlan)
        .filter(
            DisruptionPlan.case_id == active_case.id,
            DisruptionPlan.status.in_(["candidate", "selected"]),
        )
        .all()
    )
    for pp in prior_plans:
        pp.status = "superseded"

    max_ver = (
        db.query(func.max(DisruptionPlan.plan_version))
        .filter(DisruptionPlan.case_id == active_case.id)
        .scalar()
        or 0
    )

    # Determine escalation vs proposal state
    non_consent_violations = [
        v for v in primary.hard_constraint_violations if v != "MISSING_CLIENT_CONSENT"
    ]
    exceeds_affected = len(disrupted_appts) > policy.max_affected_bookings

    if exceeds_affected or (primary.plan_key != "observe_only" and non_consent_violations):
        if exceeds_affected and "EXCEEDS_MAX_AFFECTED_BOOKINGS" not in primary.hard_constraint_violations:
            primary.hard_constraint_violations.append("EXCEEDS_MAX_AFFECTED_BOOKINGS")
            primary.feasible = False
        plan_status = "candidate"
        active_case.state = "escalated"
        active_case.escalation_reason = (
            "exceeds_max_affected_bookings"
            if exceeds_affected
            else ",".join(non_consent_violations)
        )
    else:
        plan_status = "selected" if primary.feasible or primary.hard_constraint_violations == ["MISSING_CLIENT_CONSENT"] else "candidate"
        if policy.autonomy_level == "observe":
            active_case.state = "open"
        elif primary.hard_constraint_violations == ["MISSING_CLIENT_CONSENT"] and primary.steps:
            active_case.state = "awaiting_consent"
        else:
            active_case.state = "proposed"
        active_case.escalation_reason = None

    new_plan = DisruptionPlan(
        case_id=active_case.id,
        plan_version=int(max_ver) + 1,
        feasible=primary.feasible,
        hard_constraint_violations_json=list(primary.hard_constraint_violations),
        score_tuple_json=list(primary.score_tuple),
        rationale=primary.rationale,
        steps_json=list(primary.steps),
        status=plan_status,
        created_at=now_utc,
    )
    db.add(new_plan)

    steps_by_booking = {int(s["booking_id"]): s for s in primary.steps}
    for b_id, part in existing_participants.items():
        step = steps_by_booking.get(b_id)
        if step is not None:
            part.proposed_start_time = datetime.fromisoformat(step["proposed_start"])
            part.proposed_end_time = datetime.fromisoformat(step["proposed_end"])
        else:
            part.proposed_start_time = None
            part.proposed_end_time = None

    db.flush()
    return active_case


def _lock_resources_for_bookings(
    db: Session,
    *,
    tenant_id: int,
    bookings: List[Booking],
) -> List[Resource]:
    """Acquire a single deterministic sorted Resource.id.asc() FOR UPDATE lock across all moved bookings."""
    service_ids = sorted({int(b.service_id) for b in bookings if b.service_id is not None})
    if not service_ids:
        return []

    required_types = sorted(
        {
            row[0]
            for row in (
                db.query(ServiceResourceRequirement.resource_type)
                .filter(ServiceResourceRequirement.service_id.in_(service_ids))
                .all()
            )
            if row[0] is not None
        }
    )
    if not required_types:
        return []

    location_ids = sorted({int(b.location_id) for b in bookings if b.location_id is not None})
    query = db.query(Resource).filter(
        Resource.tenant_id == tenant_id,
        Resource.type.in_(required_types),
        Resource.active.is_(True),
    )
    if location_ids:
        query = query.filter(
            (Resource.location_id.is_(None)) | (Resource.location_id.in_(location_ids))
        )
    return query.order_by(Resource.id.asc()).with_for_update().all()


def commit_disruption_plan(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    expected_plan_version: int,
    plan_id: Optional[int] = None,
    actor_user_id: Optional[int] = None,
    is_autonomous: bool = False,
) -> DisruptionCase:
    """Atomically commit a feasible DisruptionPlan under sorted locks with full rollback on collision."""
    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .first()
    )
    if case is None:
        raise DisruptionNotFoundError("Disruption case not found.")

    if case.state in {"paused", "resolved", "closed"}:
        raise DisruptionConflictError(
            f"Cannot commit plan while disruption case is in state '{case.state}'."
        )

    plan_query = db.query(DisruptionPlan).filter(DisruptionPlan.case_id == case.id)
    if plan_id is not None:
        plan_query = plan_query.filter(DisruptionPlan.id == plan_id)
    else:
        plan_query = plan_query.filter(DisruptionPlan.plan_version == expected_plan_version)
    plan = plan_query.first()
    if plan is None:
        raise DisruptionNotFoundError("Disruption plan not found.")

    if int(plan.plan_version) != int(expected_plan_version):
        raise DisruptionConflictError(
            f"Plan version conflict: expected {expected_plan_version}, found {plan.plan_version}."
        )
    if not plan.feasible:
        raise DisruptionConflictError(
            f"Disruption plan is not feasible: {plan.hard_constraint_violations_json}"
        )

    pre_policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=case.provider_id)
    if is_autonomous and pre_policy.autonomy_level != "auto_reschedule_with_consent":
        raise DisruptionAuthorityError(
            f"Autonomous execution forbidden under autonomy_level='{pre_policy.autonomy_level}'."
        )

    steps = list(plan.steps_json or [])
    moved_booking_ids = sorted({int(s["booking_id"]) for s in steps})

    # Deterministic sorted lock acquisition: Provider -> single Resource.id.asc() -> Case -> Bookings
    provider = (
        db.query(Provider)
        .filter(
            Provider.id == case.provider_id,
            Provider.tenant_id == tenant_id,
            Provider.deleted_at.is_(None),
        )
        .order_by(Provider.id.asc())
        .with_for_update()
        .first()
    )
    if provider is None:
        raise DisruptionNotFoundError("Provider not found for tenant.")

    if moved_booking_ids:
        pre_bookings = (
            db.query(Booking)
            .filter(Booking.id.in_(moved_booking_ids), Booking.tenant_id == tenant_id)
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
    plan = (
        db.query(DisruptionPlan)
        .filter(DisruptionPlan.id == plan.id, DisruptionPlan.case_id == case.id)
        .with_for_update()
        .first()
    )
    locked_bookings: Dict[int, Booking] = {}
    if moved_booking_ids:
        rows = (
            db.query(Booking)
            .filter(Booking.id.in_(moved_booking_ids), Booking.tenant_id == tenant_id)
            .order_by(Booking.id.asc())
            .with_for_update()
            .all()
        )
        locked_bookings = {b.id: b for b in rows}

    # Post-lock re-verification
    fresh_policy = get_effective_policy(db, tenant_id=tenant_id, provider_id=case.provider_id)
    if fresh_policy.policy_version != case.policy_version:
        raise DisruptionConflictError(
            f"Operations policy changed (case version {case.policy_version}, "
            f"effective version {fresh_policy.policy_version}); replan required."
        )
    if is_autonomous and fresh_policy.autonomy_level != "auto_reschedule_with_consent":
        raise DisruptionAuthorityError(
            f"Autonomous execution forbidden under autonomy_level='{fresh_policy.autonomy_level}'."
        )
    if case.state in {"paused", "resolved", "closed"}:
        raise DisruptionConflictError(
            f"Cannot commit plan while disruption case is in state '{case.state}'."
        )
    if int(plan.plan_version) != int(expected_plan_version):
        raise DisruptionConflictError("Plan version changed concurrently.")

    participants_by_booking = {
        p.booking_id: p
        for p in (
            db.query(DisruptionParticipant)
            .filter(DisruptionParticipant.case_id == case.id)
            .all()
        )
    }

    steps_by_booking = {int(s["booking_id"]): s for s in steps}
    for b_id in moved_booking_ids:
        booking = locked_bookings.get(b_id)
        if booking is None:
            raise DisruptionNotFoundError(f"Booking {b_id} not found.")
        part = participants_by_booking.get(b_id)
        if part is not None and int(booking.version or 1) != int(part.booking_version_snapshot):
            raise DisruptionConflictError(
                f"Booking {b_id} version conflict: expected {part.booking_version_snapshot}, "
                f"found {booking.version}."
            )
        if booking.status in TERMINAL_BOOKING_STATUSES:
            raise DisruptionConflictError(
                f"Cannot reschedule booking {b_id} in terminal status '{booking.status.value}'."
            )
        if fresh_policy.require_explicit_client_consent:
            if part is None or part.consent_status != "granted":
                raise DisruptionConflictError(
                    f"Explicit client consent required for booking {b_id} before commit."
                )

        step = steps_by_booking[b_id]
        prop_start = normalize_to_utc(datetime.fromisoformat(step["proposed_start"]))
        prop_end = normalize_to_utc(datetime.fromisoformat(step["proposed_end"]))
        blocked = (
            db.query(BlockedTime)
            .filter(
                BlockedTime.tenant_id == tenant_id,
                BlockedTime.active.is_(True),
                (BlockedTime.provider_id == case.provider_id)
                | (BlockedTime.provider_id.is_(None)),
                BlockedTime.start_time < prop_end,
                BlockedTime.end_time > prop_start,
            )
            .first()
        )
        if blocked is not None:
            raise DisruptionConflictError(
                f"Proposed window for booking {b_id} overlaps an active BlockedTime."
            )

    now_utc = tenant_now(tenant_id, db)

    try:
        with db.begin_nested():
            # Phase A: Release All
            for b_id in moved_booking_ids:
                booking = locked_bookings[b_id]
                resource_service.release_resources(db, booking=booking, commit=False)
                slot_allocation_service.release_allocations_for_booking(db, booking.id)
            db.flush()

            # Phase B: Reallocate & Update All
            for b_id in moved_booking_ids:
                booking = locked_bookings[b_id]
                step = steps_by_booking[b_id]
                prop_start = normalize_to_utc(datetime.fromisoformat(step["proposed_start"]))
                prop_end = normalize_to_utc(datetime.fromisoformat(step["proposed_end"]))

                orig_start = booking.start_time
                orig_end = booking.end_time

                raw_mode = getattr(booking, "service_mode", ServiceMode.IN_CALL.value)
                mode_str = getattr(raw_mode, "value", raw_mode) or ServiceMode.IN_CALL.value
                is_outcall = mode_str == ServiceMode.OUT_CALL.value
                apply_ignore_buffers = bool(step.get("ignore_buffers", False)) and not is_outcall

                is_sqlite = db.bind is not None and db.bind.dialect.name == "sqlite"
                booking.start_time = prop_start.replace(tzinfo=None) if is_sqlite else prop_start
                booking.end_time = prop_end.replace(tzinfo=None) if is_sqlite else prop_end
                booking.ignore_buffers = apply_ignore_buffers
                booking.version = int(booking.version or 1) + 1

                service_obj = (
                    db.query(Service)
                    .filter(Service.id == booking.service_id, Service.tenant_id == tenant_id)
                    .first()
                )
                if apply_ignore_buffers:
                    slot_allocation_service.create_allocations_for_booking(
                        db,
                        booking=booking,
                        buffer_before=0,
                        buffer_after=0,
                        operational_window_start=prop_start,
                        operational_window_end=prop_end,
                    )
                else:
                    buf_before, buf_after = resolve_effective_buffers(service_obj, mode_str)
                    slot_allocation_service.create_allocations_for_booking(
                        db,
                        booking=booking,
                        buffer_before=buf_before,
                        buffer_after=buf_after,
                    )

                try:
                    resource_service.allocate_resources(db, booking=booking, commit=False)
                except HTTPException as exc:
                    if exc.status_code == 409:
                        raise DisruptionConflictError(str(exc.detail)) from None
                    raise

                _reconcile_reschedule_side_effects(
                    db,
                    tenant_id=tenant_id,
                    booking=booking,
                    new_start_utc=prop_start,
                    new_end_utc=prop_end,
                    now_utc=now_utc,
                )

                db.add(
                    BookingEvent(
                        booking_id=booking.id,
                        type=BookingEventType.UPDATED,
                        data=json.dumps(
                            {
                                "source": "disruption_engine",
                                "action": "disruption_plan_committed",
                                "case_id": case.id,
                                "plan_version": plan.plan_version,
                                "old_start_time": orig_start.isoformat() if orig_start else None,
                                "old_end_time": orig_end.isoformat() if orig_end else None,
                                "new_start_time": prop_start.isoformat(),
                                "new_end_time": prop_end.isoformat(),
                                "version": booking.version,
                                **(
                                    {"actor_user_id": actor_user_id}
                                    if actor_user_id is not None
                                    else {}
                                ),
                            }
                        ),
                    )
                )
                create_outbox_event(
                    db,
                    "booking.rescheduled",
                    {
                        "id": booking.id,
                        "client_id": booking.client_id,
                        "provider_id": booking.provider_id,
                        "service_id": booking.service_id,
                        "start_time": prop_start.isoformat(),
                        "end_time": prop_end.isoformat(),
                        "status": booking.status.value
                        if isinstance(booking.status, BookingStatus)
                        else str(booking.status),
                        "version": booking.version,
                        "disruption_case_id": case.id,
                    },
                    tenant_id=tenant_id,
                )
            db.flush()

            # Phase C: Itinerary Recalculation
            if moved_booking_ids:
                res = recalculate_provider_itinerary(
                    db,
                    provider_id=case.provider_id,
                    target_date=case.target_local_date,
                )
                if res.has_conflicts:
                    reasons = "; ".join(c.reason for c in res.conflicts)
                    raise DisruptionConflictError(
                        f"Post-move itinerary conflict detected: {reasons}"
                    )

            # Phase D: Finalize Case & Plan
            plan.status = "executed"
            case.state = "resolved"
            case.resolved_at = now_utc
            case.next_evaluation_at = None
            case.updated_at = now_utc
            db.flush()
    except IntegrityError as exc:
        if slot_allocation_service.is_slot_allocation_conflict(exc):
            raise DisruptionConflictError(
                "Slot allocation collision during multi-booking disruption commit."
            ) from None
        raise

    return case


def pause_disruption_case(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    actor_user_id: Optional[int] = None,
) -> DisruptionCase:
    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if case is None:
        raise DisruptionNotFoundError("Disruption case not found.")
    if case.state in {"resolved", "closed"}:
        raise DisruptionConflictError(
            f"Cannot pause disruption case in terminal state '{case.state}'."
        )

    now_utc = tenant_now(tenant_id, db)
    case.state = "paused"
    case.paused_at = now_utc
    case.paused_by_user_id = actor_user_id
    case.next_evaluation_at = None
    case.updated_at = now_utc
    db.flush()
    return case


def resume_disruption_case(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    now: Optional[datetime] = None,
) -> DisruptionCase:
    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if case is None:
        raise DisruptionNotFoundError("Disruption case not found.")
    if case.state != "paused":
        raise DisruptionConflictError(
            f"Cannot resume disruption case in state '{case.state}'."
        )

    now_utc = normalize_to_utc(now) if now is not None else tenant_now(tenant_id, db)
    case.paused_at = None
    case.paused_by_user_id = None
    case.state = "open"
    case.updated_at = now_utc
    db.flush()

    refreshed = detect_or_update_disruption(
        db,
        tenant_id=tenant_id,
        provider_id=case.provider_id,
        target_local_date=case.target_local_date,
        trigger_source="operator_resume",
        correlation_id=case.correlation_id,
        now=now_utc,
    )
    return refreshed or case


def escalate_disruption_case(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    reason: Optional[str] = None,
) -> DisruptionCase:
    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if case is None:
        raise DisruptionNotFoundError("Disruption case not found.")
    if case.state in {"resolved", "closed"}:
        raise DisruptionConflictError(
            f"Cannot escalate disruption case in terminal state '{case.state}'."
        )

    now_utc = tenant_now(tenant_id, db)
    case.state = "escalated"
    case.escalation_reason = reason or "operator_escalated"
    case.updated_at = now_utc
    db.flush()
    return case


def close_disruption_case(
    db: Session,
    *,
    tenant_id: int,
    case_id: int,
    reason: Optional[str] = None,
) -> DisruptionCase:
    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant_id)
        .with_for_update()
        .first()
    )
    if case is None:
        raise DisruptionNotFoundError("Disruption case not found.")

    now_utc = tenant_now(tenant_id, db)
    case.state = "closed"
    if reason:
        case.escalation_reason = reason
    case.resolved_at = now_utc
    case.next_evaluation_at = None
    case.updated_at = now_utc
    db.flush()
    return case
