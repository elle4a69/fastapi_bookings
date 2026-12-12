"""Scheduling service engine.

This is the central scheduling engine. It calculates provider availability and routes
all resource allocation and hold actions to highly cohesive submodule services.
All file sizes are strictly kept under 250 lines to comply with workspace policies.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone, time
from typing import List, Optional

from sqlalchemy.orm import Session

from ..models import (
    Service,
    Provider,
    Location,
    LocationProvider,
    Booking,
    BlockedTime,
    ProviderWorkDay,
    ProviderSpecialDay,
    ReservedTime,
    Tenant,
)
from ..core.state_machine import BookingStatus

# Expose refactored submodule functions for backwards compatibility and clean routing
from .resource_service import (
    find_available_resources,
    allocate_resources,
    release_resources,
)

# Import extracted utility functions to keep file under 250 lines
from .scheduling_utils import parse_working_hours, check_slot_overlaps
from .booking_relationship_resolver import get_valid_providers, pair_allowed


def compute_availability(
    db: Session,
    *,
    service: Service,
    provider: Optional[Provider] = None,
    location: Optional[Location] = None,
    start_time: datetime,
    end_time: datetime,
    desired_duration: Optional[int] = None,
    service_mode: str = "in_call",
    client_suburb: Optional[str] = None,
    service_address: Optional[str] = None,
    client_postcode: Optional[str] = None,
) -> List[dict]:
    """Compute available timezone-aware UTC slots for a service.

    Supports in-call and Phase 3 out-call backward-chaining availability.
    Scans day-by-day in the UTC search window [start_time, end_time] and returns
    all valid time slots matching provider working rules, overrides, and resource availability.
    """
    # Enforce UTC timezone-awareness on search window boundaries
    if start_time.tzinfo is None:
        start_time = start_time.replace(tzinfo=timezone.utc)
    if end_time.tzinfo is None:
        end_time = end_time.replace(tzinfo=timezone.utc)

    # Enforce booking horizon limit (max_advance_days)
    tenant = db.query(Tenant).filter(Tenant.id == service.tenant_id).first()
    max_days = service.max_advance_days if service.max_advance_days is not None else (tenant.max_advance_days if tenant else 60)
    horizon_limit = datetime.now(timezone.utc) + timedelta(days=max_days)
    end_time = min(end_time, horizon_limit)

    # Enforce Location active status
    if location is not None and not getattr(location, "active", True):
        return []

    # Step 1: Gather candidate providers
    providers: List[Provider] = []
    if provider:
        context = {"service": service.id, "location": location.id if location else None}
        providers = [provider] if provider.tenant_id == service.tenant_id and all(
            pair_allowed(db, service.tenant_id, "provider", provider.id, kind, value)
            for kind, value in context.items() if value is not None
        ) else []
    else:
        providers = get_valid_providers(
            db,
            service.tenant_id,
            {"service": service.id, "location": location.id if location else None},
        )

    # When location is supplied, strictly enforce provider assignment via location_providers
    if location is not None:
        loc_provider_ids = {
            lp.provider_id
            for lp in db.query(LocationProvider.provider_id)
            .filter(
                LocationProvider.location_id == location.id,
                LocationProvider.tenant_id == service.tenant_id,
            )
            .all()
        }
        providers = [p for p in providers if p.id in loc_provider_ids]
        if not providers:
            return []

    results: List[dict] = []

    # Step 2: Loop day-by-day from start_time.date() to end_time.date()
    current_date = start_time.date()
    end_date = end_time.date()

    while current_date <= end_date:
        for prov in providers:
            if not prov.active:
                continue

            # Step 3: Check ProviderSpecialDay overrides and ProviderWorkDay weekly schedules
            special_day = (
                db.query(ProviderSpecialDay)
                .filter(
                    ProviderSpecialDay.tenant_id == prov.tenant_id,
                    ProviderSpecialDay.date == current_date,
                    ProviderSpecialDay.provider_id == prov.id,
                    ProviderSpecialDay.location_id.is_(None),
                )
                .first()
            )
            if not special_day and not prov.ignore_company_hours:
                special_day = (
                    db.query(ProviderSpecialDay)
                    .filter(
                        ProviderSpecialDay.tenant_id == prov.tenant_id,
                        ProviderSpecialDay.date == current_date,
                        ProviderSpecialDay.provider_id.is_(None),
                        ProviderSpecialDay.location_id.is_(None),
                    )
                    .first()
                )

            working_start = None
            working_end = None
            is_working_day = False

            if special_day:
                if special_day.is_working:
                    is_working_day = True
                    working_start, working_end = parse_working_hours(
                        current_date, special_day.start_time, special_day.end_time
                    )
            else:
                # Check normal weekly workday rules
                weekday_num = current_date.weekday()
                work_day = (
                    db.query(ProviderWorkDay)
                    .filter(
                        ProviderWorkDay.tenant_id == prov.tenant_id,
                        ProviderWorkDay.weekday == weekday_num,
                        ProviderWorkDay.provider_id == prov.id,
                        ProviderWorkDay.location_id.is_(None),
                    )
                    .first()
                )
                if not work_day and not prov.ignore_company_hours:
                    work_day = (
                        db.query(ProviderWorkDay)
                        .filter(
                            ProviderWorkDay.tenant_id == prov.tenant_id,
                            ProviderWorkDay.weekday == weekday_num,
                            ProviderWorkDay.provider_id.is_(None),
                            ProviderWorkDay.location_id.is_(None),
                        )
                        .first()
                    )

                if work_day and work_day.is_working:
                    is_working_day = True
                    working_start, working_end = parse_working_hours(
                        current_date, work_day.start_time, work_day.end_time
                    )

            if not is_working_day or working_start is None or working_end is None:
                continue

            # Step 3b: Location-specific schedules & holiday overrides
            loc_special_day = None
            loc_work_day = None
            if location is not None:
                loc_special_day = (
                    db.query(ProviderSpecialDay)
                    .filter(
                        ProviderSpecialDay.tenant_id == prov.tenant_id,
                        ProviderSpecialDay.location_id == location.id,
                        ProviderSpecialDay.date == current_date,
                        ProviderSpecialDay.provider_id == prov.id,
                    )
                    .first()
                )
                if not loc_special_day:
                    loc_special_day = (
                        db.query(ProviderSpecialDay)
                        .filter(
                            ProviderSpecialDay.tenant_id == prov.tenant_id,
                            ProviderSpecialDay.location_id == location.id,
                            ProviderSpecialDay.date == current_date,
                            ProviderSpecialDay.provider_id.is_(None),
                        )
                        .first()
                    )
                if loc_special_day and not loc_special_day.is_working:
                    continue

                if not loc_special_day:
                    loc_work_day = (
                        db.query(ProviderWorkDay)
                        .filter(
                            ProviderWorkDay.tenant_id == prov.tenant_id,
                            ProviderWorkDay.location_id == location.id,
                            ProviderWorkDay.weekday == weekday_num,
                            ProviderWorkDay.provider_id == prov.id,
                        )
                        .first()
                    )
                    if not loc_work_day:
                        loc_work_day = (
                            db.query(ProviderWorkDay)
                            .filter(
                                ProviderWorkDay.tenant_id == prov.tenant_id,
                                ProviderWorkDay.location_id == location.id,
                                ProviderWorkDay.weekday == weekday_num,
                                ProviderWorkDay.provider_id.is_(None),
                            )
                            .first()
                        )
                    if loc_work_day and not loc_work_day.is_working:
                        continue

                # Clamp working window by location operating hours
                if loc_special_day and loc_special_day.is_working:
                    l_start, l_end = parse_working_hours(current_date, loc_special_day.start_time, loc_special_day.end_time)
                    if l_start and l_end:
                        working_start = max(working_start, l_start)
                        working_end = min(working_end, l_end)
                elif loc_work_day and loc_work_day.is_working:
                    l_start, l_end = parse_working_hours(current_date, loc_work_day.start_time, loc_work_day.end_time)
                    if l_start and l_end:
                        working_start = max(working_start, l_start)
                        working_end = min(working_end, l_end)

            # Step 4: Clamp the identified working window to the search window [start_time, end_time]
            working_start = max(working_start, start_time)
            working_end = min(working_end, end_time)

            if working_start >= working_end:
                continue

            duration_minutes = desired_duration or service.duration
            if duration_minutes <= 0:
                continue
            duration = timedelta(minutes=duration_minutes)

            # Query overlapping constraints once per day/provider for peak high-performance
            now_utc = datetime.now(timezone.utc)
            margin_start = working_start - timedelta(hours=4)
            margin_end = working_end + timedelta(hours=4)

            active_bookings = (
                db.query(Booking)
                .filter(
                    Booking.provider_id == prov.id,
                    Booking.status != BookingStatus.CANCELLED,
                    Booking.end_time > margin_start,
                    Booking.start_time < margin_end,
                )
                .all()
            )

            if location is not None:
                blocked_cond = (
                    (BlockedTime.provider_id.is_(None) & BlockedTime.location_id.is_(None))
                    | (BlockedTime.location_id == location.id)
                    | (
                        (BlockedTime.provider_id == prov.id)
                        & ((BlockedTime.location_id.is_(None)) | (BlockedTime.location_id == location.id))
                    )
                )
            else:
                blocked_cond = (
                    (BlockedTime.provider_id == prov.id)
                    | (BlockedTime.provider_id.is_(None) & BlockedTime.location_id.is_(None))
                )

            provider_blocked = (
                db.query(BlockedTime)
                .filter(
                    BlockedTime.tenant_id == prov.tenant_id,
                    BlockedTime.active.is_(True),
                    BlockedTime.end_time > working_start,
                    BlockedTime.start_time < working_end,
                    blocked_cond,
                )
                .all()
            )

            if location is not None:
                res_cond = (
                    (ReservedTime.provider_id.is_(None) & ReservedTime.location_id.is_(None))
                    | (ReservedTime.location_id == location.id)
                    | (
                        (ReservedTime.provider_id == prov.id)
                        & ((ReservedTime.location_id.is_(None)) | (ReservedTime.location_id == location.id))
                    )
                )
            else:
                res_cond = (
                    (ReservedTime.provider_id == prov.id)
                    | (ReservedTime.provider_id.is_(None) & ReservedTime.location_id.is_(None))
                )

            active_reservations = (
                db.query(ReservedTime)
                .filter(
                    ReservedTime.tenant_id == prov.tenant_id,
                    ReservedTime.status == "reserved",
                    ReservedTime.end_time > working_start,
                    ReservedTime.start_time < working_end,
                    res_cond,
                    (ReservedTime.expires_at.is_(None)) | (ReservedTime.expires_at > now_utc),
                )
                .all()
            )

            # Phase 3 Out-Call Operational Window Engine
            if service_mode == "out_call":
                from .booking.availability_service import evaluate_outcall_day_slots
                dest = service_address or client_suburb or client_postcode
                outcall_slots = evaluate_outcall_day_slots(
                    db,
                    prov=prov,
                    service=service,
                    current_date=current_date,
                    working_start=working_start,
                    working_end=working_end,
                    duration_minutes=duration_minutes,
                    active_bookings=active_bookings,
                    provider_blocked=provider_blocked,
                    active_reservations=active_reservations,
                    destination=dest,
                    location=location,
                )
                results.extend(outcall_slots)
                continue

            # In-Call Candidate slot evaluation (100% backward-compatible)
            candidate_starts: List[datetime] = []
            if service.fixed_start_times:
                for time_str in service.fixed_start_times.split(','):
                    time_str = time_str.strip()
                    if not time_str:
                        continue
                    h, m = map(int, time_str.split(':'))
                    slot_start = datetime.combine(current_date, time(h, m)).replace(tzinfo=timezone.utc)
                    if slot_start >= working_start and slot_start + duration <= working_end:
                        candidate_starts.append(slot_start)
            else:
                current_slot = working_start
                while current_slot + duration <= working_end:
                    candidate_starts.append(current_slot)
                    current_slot += timedelta(minutes=15)

            if not candidate_starts:
                continue

            for slot_start in candidate_starts:
                slot_end = slot_start + duration

                # Check overlaps using the helper function
                if check_slot_overlaps(
                    slot_start,
                    slot_end,
                    active_bookings,
                    provider_blocked,
                    active_reservations,
                    new_buffer_before=service.buffer_before if service.buffer_before else 0,
                    new_buffer_after=service.buffer_after if service.buffer_after else 0,
                ):
                    continue

                # Check Resource Availability
                resources = find_available_resources(
                    db,
                    service=service,
                    start_time=slot_start,
                    end_time=slot_end,
                    provider=prov,
                    location=location,
                )

                if resources is not None:
                    flat_resources = []
                    for req_id, res_list in resources.items():
                        for res, qty in res_list:
                            flat_resources.append({"id": res.id, "name": res.name, "quantity": qty})

                    results.append(
                        {
                            "start_time": slot_start.isoformat(),
                            "end_time": slot_end.isoformat(),
                            "provider": {"id": prov.id, "name": prov.name},
                            "location_id": location.id if location else None,
                            "resources": flat_resources,
                        }
                    )

        current_date += timedelta(days=1)

    return results
