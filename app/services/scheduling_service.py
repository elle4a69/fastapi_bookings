"""Scheduling service engine.

This is the central scheduling engine. It calculates provider availability and routes
all resource allocation and hold actions to highly cohesive submodule services.
All file sizes are strictly kept under 250 lines to comply with workspace policies.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone, time
from typing import List, Optional, Tuple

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
from .scheduling_utils import (
    build_active_slot_intervals_utc,
    check_slot_overlaps,
    parse_working_hours,
    resolve_effective_buffers,
    resolve_tenant_timezone,
)
from .booking_relationship_resolver import get_valid_providers, pair_allowed

_WEEKDAY_NAMES = (
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
)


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
    exclude_booking_id: Optional[int] = None,
    ignore_buffers: bool = False,
    enforce_min_notice: bool = False,
) -> List[dict]:
    """Compute available timezone-aware UTC slots for a service.

    Supports in-call and Phase 3 out-call backward-chaining availability.
    Iterates tenant-local calendar dates covering [start_time, end_time], evaluates
    provider working hours / special-day overrides / split-shift active_slots in
    tenant.timezone, converts candidate slots to UTC, and checks overlaps & resources.
    """
    # Enforce UTC timezone-awareness on search window boundaries
    if start_time.tzinfo is None:
        start_time = start_time.replace(tzinfo=timezone.utc)
    else:
        start_time = start_time.astimezone(timezone.utc)
    if end_time.tzinfo is None:
        end_time = end_time.replace(tzinfo=timezone.utc)
    else:
        end_time = end_time.astimezone(timezone.utc)

    # Enforce booking horizon limit (max_advance_days) and resolve tenant timezone
    tenant = db.query(Tenant).filter(Tenant.id == service.tenant_id).first()
    tenant_tz = resolve_tenant_timezone(tenant)
    earliest_allowed: Optional[datetime] = None
    if enforce_min_notice:
        from .sms.operational_settings_service import get_min_booking_notice_minutes

        min_notice = get_min_booking_notice_minutes(db, service.tenant_id)
        if min_notice > 0:
            earliest_allowed = datetime.now(timezone.utc) + timedelta(minutes=min_notice)
            start_time = max(start_time, earliest_allowed)
    max_days = service.max_advance_days if service.max_advance_days is not None else (tenant.max_advance_days if tenant else 60)
    horizon_limit = datetime.now(timezone.utc) + timedelta(days=max_days)
    end_time = min(end_time, horizon_limit)
    if start_time >= end_time:
        return []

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

    # Step 2: Loop day-by-day across tenant-local dates covering [start_time, end_time]
    current_date = start_time.astimezone(tenant_tz).date()
    end_date = end_time.astimezone(tenant_tz).date()

    while current_date <= end_date:
        weekday_num = current_date.weekday()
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
            active_slot_intervals: List[Tuple[datetime, datetime]] = []

            if special_day:
                if special_day.is_working:
                    is_working_day = True
                    working_start, working_end = parse_working_hours(
                        current_date, special_day.start_time, special_day.end_time, tz=tenant_tz
                    )
                    if special_day.reason and special_day.reason.startswith("SLOTS:"):
                        try:
                            raw_slots = json.loads(special_day.reason[6:])
                            if isinstance(raw_slots, list) and raw_slots:
                                active_slot_intervals = build_active_slot_intervals_utc(
                                    current_date, raw_slots, tz=tenant_tz
                                )
                        except Exception:
                            active_slot_intervals = []
            else:
                # Check normal weekly workday rules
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
                        current_date, work_day.start_time, work_day.end_time, tz=tenant_tz
                    )
                    if work_day.provider_id == prov.id and isinstance(prov.weekly_schedule, dict):
                        day_cfg = prov.weekly_schedule.get(_WEEKDAY_NAMES[weekday_num])
                        if isinstance(day_cfg, dict):
                            raw_slots = day_cfg.get("active_slots")
                            if isinstance(raw_slots, list) and raw_slots:
                                active_slot_intervals = build_active_slot_intervals_utc(
                                    current_date, raw_slots, tz=tenant_tz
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
                    l_start, l_end = parse_working_hours(
                        current_date, loc_special_day.start_time, loc_special_day.end_time, tz=tenant_tz
                    )
                    if l_start and l_end:
                        working_start = max(working_start, l_start)
                        working_end = min(working_end, l_end)
                elif loc_work_day and loc_work_day.is_working:
                    l_start, l_end = parse_working_hours(
                        current_date, loc_work_day.start_time, loc_work_day.end_time, tz=tenant_tz
                    )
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

            active_bookings_query = db.query(Booking).filter(
                Booking.provider_id == prov.id,
                Booking.status != BookingStatus.CANCELLED,
                Booking.end_time > margin_start,
                Booking.start_time < margin_end,
            )
            if exclude_booking_id is not None:
                active_bookings_query = active_bookings_query.filter(Booking.id != exclude_booking_id)
            active_bookings = active_bookings_query.all()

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

            # Merge active inbound Google Calendar busy blocks (stored in UTC)
            from ..models.google_calendar import (
                GoogleCalendarBusyBlock,
                GoogleCalendarConnection,
            )

            working_start_utc = (
                working_start.replace(tzinfo=timezone.utc)
                if working_start.tzinfo is None
                else working_start.astimezone(timezone.utc)
            )
            working_end_utc = (
                working_end.replace(tzinfo=timezone.utc)
                if working_end.tzinfo is None
                else working_end.astimezone(timezone.utc)
            )
            gcal_busy_blocks = (
                db.query(GoogleCalendarBusyBlock)
                .join(
                    GoogleCalendarConnection,
                    GoogleCalendarBusyBlock.connection_id == GoogleCalendarConnection.id,
                )
                .filter(
                    GoogleCalendarBusyBlock.tenant_id == prov.tenant_id,
                    GoogleCalendarConnection.tenant_id == prov.tenant_id,
                    GoogleCalendarConnection.sync_enabled.is_(True),
                    (GoogleCalendarBusyBlock.provider_id == prov.id)
                    | (GoogleCalendarBusyBlock.provider_id.is_(None)),
                    GoogleCalendarBusyBlock.end_time > working_start_utc,
                    GoogleCalendarBusyBlock.start_time < working_end_utc,
                )
                .all()
            )
            if gcal_busy_blocks:
                provider_blocked = list(provider_blocked) + list(gcal_busy_blocks)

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
                    tenant_tz=tenant_tz,
                )
                results.extend(outcall_slots)
                continue

            # In-Call Candidate slot evaluation (100% backward-compatible)
            candidate_starts: List[datetime] = []
            if service.fixed_start_times:
                for time_str in service.fixed_start_times.split(","):
                    time_str = time_str.strip()
                    if not time_str:
                        continue
                    h, m = map(int, time_str.split(":"))
                    slot_start = datetime.combine(current_date, time(h, m), tzinfo=tenant_tz).astimezone(timezone.utc)
                    if slot_start >= working_start and slot_start + duration <= working_end:
                        candidate_starts.append(slot_start)
            else:
                current_slot = working_start
                while current_slot + duration <= working_end:
                    candidate_starts.append(current_slot)
                    current_slot += timedelta(minutes=15)

            if active_slot_intervals:
                candidate_starts = [
                    s
                    for s in candidate_starts
                    if any(iv_start <= s and s + duration <= iv_end for iv_start, iv_end in active_slot_intervals)
                ]

            if not candidate_starts:
                continue

            new_buf_before, new_buf_after = (
                (0, 0)
                if ignore_buffers
                else resolve_effective_buffers(service, service_mode="in_call")
            )

            for slot_start in candidate_starts:
                slot_end = slot_start + duration

                # Check overlaps using the helper function
                if check_slot_overlaps(
                    slot_start,
                    slot_end,
                    active_bookings,
                    provider_blocked,
                    active_reservations,
                    new_buffer_before=new_buf_before,
                    new_buffer_after=new_buf_after,
                    ignore_buffers=ignore_buffers,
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

    if earliest_allowed is not None and results:
        filtered_results: List[dict] = []
        for slot in results:
            try:
                s_dt = datetime.fromisoformat(slot["start_time"])
                if s_dt.tzinfo is None:
                    s_dt = s_dt.replace(tzinfo=timezone.utc)
                else:
                    s_dt = s_dt.astimezone(timezone.utc)
                if s_dt >= earliest_allowed:
                    filtered_results.append(slot)
            except (KeyError, TypeError, ValueError):
                filtered_results.append(slot)
        return filtered_results

    return results
