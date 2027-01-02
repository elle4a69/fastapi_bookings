"""Minute-level read-only schedule forecast projection & impact solver (R-10).

Strictly read-only:
- Performs ZERO database writes (no db.add, db.delete, db.flush, db.commit, db.rollback).
- Emits ZERO SMS or outbox side effects.
- Evaluates timelines at 1-minute resolution, decoupled from 15-minute BookingSlotAllocation buckets.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from sqlalchemy.orm import Session

from ...core.state_machine import BookingStatus
from ...models.booking import Booking, ServiceMode
from ...models.provider import Provider
from ...models.service import Service
from ...models.tenant import Tenant
from ..routing.travel_service import TravelCalculationService
from ..scheduling_utils import resolve_effective_buffers, resolve_tenant_timezone
from .itinerary_service import resolve_provider_base_location, resolve_provider_shift
from .operational_window import get_operational_window_calculator, normalize_to_utc


@dataclass
class ProjectedAppointment:
    booking_id: Optional[int]
    client_start: datetime
    client_end: datetime
    service_mode: str
    ignore_buffers: bool
    pre_buffer_minutes: int
    post_buffer_minutes: int
    inbound_travel_minutes: float
    onward_travel_minutes: float
    forecast_arrival: datetime
    forecast_start: datetime
    forecast_end: datetime
    predicted_wait_minutes: int
    overlaps_previous: bool
    overlaps_shift: bool


@dataclass
class ScheduleProjection:
    provider_id: int
    target_date: str
    is_working_day: bool
    shift_start: Optional[datetime]
    shift_end: Optional[datetime]
    appointments: List[ProjectedAppointment]
    forecast_overlaps: List[Dict[str, Any]]
    total_predicted_wait_minutes: int


@dataclass
class BookingImpactSimulation:
    feasible: bool
    candidate_projection: ProjectedAppointment
    impacted_bookings: List[ProjectedAppointment]
    forecast_overlaps: List[Dict[str, Any]]
    total_added_wait_minutes: int


def _resolve_tz_for_provider(db: Session, provider: Provider) -> timezone | ZoneInfo:
    tenant = getattr(provider, "tenant", None)
    if tenant is None and getattr(provider, "tenant_id", None) is not None:
        tenant = db.query(Tenant).filter(Tenant.id == provider.tenant_id).first()
    return resolve_tenant_timezone(tenant)


def _evaluate_timeline(
    *,
    items: List[Any],
    base_loc: str,
    in_call_loc: str,
    is_working_day: bool,
    shift_start: Optional[datetime],
    shift_end: Optional[datetime],
    day_start: datetime,
    now_utc: Optional[datetime],
    t_calc: TravelCalculationService,
) -> Tuple[List[ProjectedAppointment], List[Dict[str, Any]], int]:
    """Compute minute-level timeline projections for an ordered list of booking-like items."""
    appointments: List[ProjectedAppointment] = []
    forecast_overlaps: List[Dict[str, Any]] = []
    total_wait_minutes = 0

    prev_waypoint: str = str(base_loc)
    prev_free_time: Optional[datetime] = None

    for idx, item in enumerate(items):
        client_start = normalize_to_utc(item.start_time)
        client_end = normalize_to_utc(item.end_time)
        duration_td = client_end - client_start
        raw_mode = getattr(item, "service_mode", ServiceMode.IN_CALL.value)
        mode_str = getattr(raw_mode, "value", raw_mode) or ServiceMode.IN_CALL.value
        is_outcall = mode_str == ServiceMode.OUT_CALL.value
        ignore_buffers = bool(getattr(item, "ignore_buffers", False)) and not is_outcall

        if is_outcall:
            pre_buf, post_buf = resolve_effective_buffers(getattr(item, "service", None), "out_call")
            dest_waypoint = getattr(item, "service_address", None) or getattr(item, "client_suburb", None) or str(base_loc)
            inbound_transit = t_calc.calculate_operational_travel_sync(prev_waypoint, dest_waypoint)
            inbound_mins = float(inbound_transit.duration_minutes)

            next_item = items[idx + 1] if idx + 1 < len(items) else None
            if next_item is not None:
                onward_mins = 0.0
            else:
                return_transit = t_calc.calculate_operational_travel_sync(dest_waypoint, base_loc)
                onward_mins = float(return_transit.duration_minutes)
        else:
            dest_waypoint = in_call_loc
            if ignore_buffers:
                pre_buf, post_buf = 0, 0
            else:
                pre_buf, post_buf = resolve_effective_buffers(getattr(item, "service", None), "in_call")
            inbound_mins = 0.0
            onward_mins = 0.0

        # Account for actual timestamps / live overrun on active appointments
        actual_arrival = getattr(item, "actual_arrival_time", None)
        actual_start = getattr(item, "actual_start_time", None)
        actual_end = getattr(item, "actual_end_time", None)
        status = getattr(item, "status", None)

        earliest_service_start = client_start
        if actual_start is not None:
            earliest_service_start = max(earliest_service_start, normalize_to_utc(actual_start))

        # Propagation from previous appointment's forecast_free_time
        required_prep_and_travel = timedelta(minutes=(pre_buf + inbound_mins))
        overlaps_previous = False
        predicted_wait_minutes = 0

        if prev_free_time is not None:
            candidate_ready_start = prev_free_time + required_prep_and_travel
            if candidate_ready_start > earliest_service_start:
                overlaps_previous = True
                wait_td = candidate_ready_start - earliest_service_start
                predicted_wait_minutes = int(round(wait_td.total_seconds() / 60.0))
                forecast_start = candidate_ready_start
            else:
                forecast_start = earliest_service_start
        else:
            forecast_start = earliest_service_start

        if actual_arrival is not None:
            forecast_arrival = normalize_to_utc(actual_arrival)
        else:
            forecast_arrival = forecast_start - timedelta(minutes=pre_buf)

        if actual_end is not None:
            forecast_end = normalize_to_utc(actual_end)
        else:
            forecast_end = forecast_start + duration_td
            if (
                now_utc is not None
                and status == BookingStatus.IN_PROGRESS
                and now_utc > forecast_end
            ):
                forecast_end = now_utc

        op_start = forecast_start - required_prep_and_travel
        op_end = forecast_end + timedelta(minutes=(post_buf + onward_mins))

        overlaps_shift = False
        if not is_working_day:
            overlaps_shift = True
        elif shift_start is not None and op_start < shift_start:
            overlaps_shift = True
        elif shift_end is not None and op_end > shift_end:
            overlaps_shift = True

        proj = ProjectedAppointment(
            booking_id=getattr(item, "id", None),
            client_start=client_start,
            client_end=client_end,
            service_mode=mode_str,
            ignore_buffers=ignore_buffers,
            pre_buffer_minutes=pre_buf,
            post_buffer_minutes=post_buf,
            inbound_travel_minutes=inbound_mins,
            onward_travel_minutes=onward_mins,
            forecast_arrival=forecast_arrival,
            forecast_start=forecast_start,
            forecast_end=forecast_end,
            predicted_wait_minutes=predicted_wait_minutes,
            overlaps_previous=overlaps_previous,
            overlaps_shift=overlaps_shift,
        )
        appointments.append(proj)
        total_wait_minutes += predicted_wait_minutes

        if overlaps_previous or overlaps_shift:
            forecast_overlaps.append(
                {
                    "booking_id": proj.booking_id,
                    "overlaps_previous": overlaps_previous,
                    "overlaps_shift": overlaps_shift,
                    "predicted_wait_minutes": predicted_wait_minutes,
                    "forecast_start": forecast_start.isoformat(),
                    "forecast_end": forecast_end.isoformat(),
                }
            )

        prev_waypoint = dest_waypoint
        prev_free_time = forecast_end + timedelta(minutes=post_buf)

    return appointments, forecast_overlaps, total_wait_minutes


def project_provider_schedule(
    db: Session,
    *,
    provider_id: int,
    target_date: date | datetime,
    now: Optional[datetime] = None,
    travel_calc: Optional[TravelCalculationService] = None,
) -> ScheduleProjection:
    """Project a provider's day at 1-minute resolution without mutating database state."""
    provider = (
        db.query(Provider)
        .filter(Provider.id == provider_id, Provider.deleted_at.is_(None))
        .first()
    )
    if not provider:
        fallback_date = target_date.date() if isinstance(target_date, datetime) else target_date
        return ScheduleProjection(
            provider_id=provider_id,
            target_date=fallback_date.isoformat(),
            is_working_day=False,
            shift_start=None,
            shift_end=None,
            appointments=[],
            forecast_overlaps=[],
            total_predicted_wait_minutes=0,
        )

    tenant_tz = _resolve_tz_for_provider(db, provider)
    if isinstance(target_date, datetime):
        d_date = normalize_to_utc(target_date).astimezone(tenant_tz).date()
    else:
        d_date = target_date
    d_date_str = d_date.isoformat()

    is_working_day, shift_start, shift_end = resolve_provider_shift(
        db, provider, d_date, tenant_tz=tenant_tz
    )
    day_start = datetime.combine(d_date, time.min, tzinfo=tenant_tz).astimezone(timezone.utc)
    day_end = datetime.combine(d_date, time.max, tzinfo=tenant_tz).astimezone(timezone.utc)

    active_bookings = (
        db.query(Booking)
        .filter(
            Booking.provider_id == provider_id,
            Booking.status.notin_([BookingStatus.CANCELLED, BookingStatus.NO_SHOW]),
            Booking.start_time >= day_start,
            Booking.start_time <= day_end,
        )
        .order_by(Booking.start_time.asc())
        .all()
    )

    t_calc = travel_calc or get_operational_window_calculator().travel_calc
    base_loc = resolve_provider_base_location(provider)
    in_call_loc = getattr(provider, "in_call_address", None) or str(base_loc)
    now_utc = normalize_to_utc(now) if now is not None else None

    appointments, forecast_overlaps, total_wait = _evaluate_timeline(
        items=active_bookings,
        base_loc=base_loc,
        in_call_loc=in_call_loc,
        is_working_day=is_working_day,
        shift_start=shift_start,
        shift_end=shift_end,
        day_start=day_start,
        now_utc=now_utc,
        t_calc=t_calc,
    )

    return ScheduleProjection(
        provider_id=provider_id,
        target_date=d_date_str,
        is_working_day=is_working_day,
        shift_start=shift_start,
        shift_end=shift_end,
        appointments=appointments,
        forecast_overlaps=forecast_overlaps,
        total_predicted_wait_minutes=total_wait,
    )


def simulate_booking_impact(
    db: Session,
    *,
    tenant_id: int,
    provider_id: int,
    service_id: int,
    candidate_start: datetime,
    candidate_end: datetime,
    service_mode: str = "in_call",
    destination: Optional[str] = None,
    ignore_buffers: bool = False,
    travel_calc: Optional[TravelCalculationService] = None,
) -> BookingImpactSimulation:
    """Simulate inserting a candidate appointment into a provider's day in memory (strictly read-only)."""
    provider = (
        db.query(Provider)
        .filter(
            Provider.id == provider_id,
            Provider.tenant_id == tenant_id,
            Provider.deleted_at.is_(None),
        )
        .first()
    )
    service_obj = (
        db.query(Service)
        .filter(Service.id == service_id, Service.tenant_id == tenant_id)
        .first()
    )
    cand_start_utc = normalize_to_utc(candidate_start)
    cand_end_utc = normalize_to_utc(candidate_end)
    t_calc = travel_calc or get_operational_window_calculator().travel_calc

    if not provider or not service_obj:
        empty_proj = ProjectedAppointment(
            booking_id=None,
            client_start=cand_start_utc,
            client_end=cand_end_utc,
            service_mode=service_mode,
            ignore_buffers=bool(ignore_buffers) and service_mode != ServiceMode.OUT_CALL.value,
            pre_buffer_minutes=0,
            post_buffer_minutes=0,
            inbound_travel_minutes=0.0,
            onward_travel_minutes=0.0,
            forecast_arrival=cand_start_utc,
            forecast_start=cand_start_utc,
            forecast_end=cand_end_utc,
            predicted_wait_minutes=0,
            overlaps_previous=False,
            overlaps_shift=True,
        )
        return BookingImpactSimulation(
            feasible=False,
            candidate_projection=empty_proj,
            impacted_bookings=[],
            forecast_overlaps=[{"booking_id": None, "reason": "Provider or service not found"}],
            total_added_wait_minutes=0,
        )

    tenant_tz = _resolve_tz_for_provider(db, provider)
    d_date = cand_start_utc.astimezone(tenant_tz).date()
    is_working_day, shift_start, shift_end = resolve_provider_shift(
        db, provider, d_date, tenant_tz=tenant_tz
    )
    day_start = datetime.combine(d_date, time.min, tzinfo=tenant_tz).astimezone(timezone.utc)
    day_end = datetime.combine(d_date, time.max, tzinfo=tenant_tz).astimezone(timezone.utc)

    active_bookings = (
        db.query(Booking)
        .filter(
            Booking.provider_id == provider_id,
            Booking.status.notin_([BookingStatus.CANCELLED, BookingStatus.NO_SHOW]),
            Booking.start_time >= day_start,
            Booking.start_time <= day_end,
        )
        .order_by(Booking.start_time.asc())
        .all()
    )

    base_loc = resolve_provider_base_location(provider)
    in_call_loc = getattr(provider, "in_call_address", None) or str(base_loc)

    baseline_appts, baseline_overlaps, baseline_wait = _evaluate_timeline(
        items=active_bookings,
        base_loc=base_loc,
        in_call_loc=in_call_loc,
        is_working_day=is_working_day,
        shift_start=shift_start,
        shift_end=shift_end,
        day_start=day_start,
        now_utc=None,
        t_calc=t_calc,
    )
    baseline_wait_by_id = {
        a.booking_id: a.predicted_wait_minutes for a in baseline_appts if a.booking_id is not None
    }
    baseline_overlap_keys = {
        (o["booking_id"], o["overlaps_previous"], o["overlaps_shift"])
        for o in baseline_overlaps
        if o.get("booking_id") is not None
    }

    candidate_item = SimpleNamespace(
        id=None,
        start_time=cand_start_utc,
        end_time=cand_end_utc,
        service_mode=service_mode,
        ignore_buffers=bool(ignore_buffers) and service_mode != ServiceMode.OUT_CALL.value,
        service=service_obj,
        service_address=destination,
        client_suburb=destination,
        actual_arrival_time=None,
        actual_start_time=None,
        actual_end_time=None,
        status=BookingStatus.PENDING,
    )
    combined_items = sorted(
        [*active_bookings, candidate_item],
        key=lambda x: normalize_to_utc(x.start_time),
    )

    sim_appts, sim_overlaps, sim_wait = _evaluate_timeline(
        items=combined_items,
        base_loc=base_loc,
        in_call_loc=in_call_loc,
        is_working_day=is_working_day,
        shift_start=shift_start,
        shift_end=shift_end,
        day_start=day_start,
        now_utc=None,
        t_calc=t_calc,
    )

    candidate_proj = next(a for a in sim_appts if a.booking_id is None)
    impacted: List[ProjectedAppointment] = []
    for a in sim_appts:
        if a.booking_id is None:
            continue
        prev_wait = baseline_wait_by_id.get(a.booking_id, 0)
        had_overlap = (a.booking_id, a.overlaps_previous, a.overlaps_shift) in baseline_overlap_keys
        if a.predicted_wait_minutes > prev_wait or (
            (a.overlaps_previous or a.overlaps_shift) and not had_overlap
        ):
            impacted.append(a)

    newly_introduced_overlaps = [
        o
        for o in sim_overlaps
        if o.get("booking_id") is None
        or (o["booking_id"], o["overlaps_previous"], o["overlaps_shift"]) not in baseline_overlap_keys
        or o["predicted_wait_minutes"] > baseline_wait_by_id.get(o["booking_id"], 0)
    ]

    added_wait = max(0, sim_wait - baseline_wait)
    feasible = (
        not candidate_proj.overlaps_previous
        and not candidate_proj.overlaps_shift
        and added_wait == 0
        and len(newly_introduced_overlaps) == 0
    )

    return BookingImpactSimulation(
        feasible=feasible,
        candidate_projection=candidate_proj,
        impacted_bookings=impacted,
        forecast_overlaps=newly_introduced_overlaps,
        total_added_wait_minutes=added_wait,
    )
