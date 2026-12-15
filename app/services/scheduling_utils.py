"""Utility functions for the scheduling engine.

All files are kept strictly under 250 lines to comply with workspace policies.
"""

from __future__ import annotations

from datetime import date as date_type, datetime, time, timedelta, timezone
import re
from typing import Any, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def resolve_tenant_timezone(tenant: Any) -> timezone | ZoneInfo:
    """Resolve a tenant's IANA timezone, defaulting to UTC when unset or invalid."""
    tz_name = (
        tenant
        if isinstance(tenant, str)
        else getattr(tenant, "timezone", None)
    )
    if isinstance(tz_name, str) and tz_name.strip():
        try:
            return ZoneInfo(tz_name.strip())
        except (ZoneInfoNotFoundError, KeyError, ValueError):
            return timezone.utc
    return timezone.utc


def resolve_effective_buffers(
    service: Any,
    service_mode: str = "in_call",
) -> Tuple[int, int]:
    """Return non-negative (buffer_before, buffer_after) in minutes for a service."""
    if service is None:
        return 0, 0
    mode_val = getattr(service_mode, "value", service_mode) or "in_call"
    if mode_val == "out_call":
        before = getattr(service, "outcall_buffer_before", 0) or 0
        after = getattr(service, "outcall_buffer_after", 0) or 0
    else:
        before = getattr(service, "buffer_before", 0) or 0
        after = getattr(service, "buffer_after", 0) or 0
    return max(0, int(before)), max(0, int(after))


def parse_slot_time_24h(slot_str: str) -> Optional[str]:
    """Normalize a 12-hour ('9:00 AM') or 24-hour ('09:00') slot string to 'HH:MM'."""
    if not isinstance(slot_str, str):
        return None
    raw = slot_str.strip()
    if not raw:
        return None
    m12 = re.match(r"^(\d{1,2}):(\d{2})\s*(AM|PM)$", raw, re.IGNORECASE)
    if m12:
        h, mn, period = int(m12.group(1)), int(m12.group(2)), m12.group(3).upper()
        if not (1 <= h <= 12 and 0 <= mn <= 59):
            return None
        if period == "PM" and h != 12:
            h += 12
        elif period == "AM" and h == 12:
            h = 0
        return f"{h:02d}:{mn:02d}"
    m24 = re.match(r"^(\d{1,2}):(\d{2})$", raw)
    if m24:
        h, mn = int(m24.group(1)), int(m24.group(2))
        if 0 <= h <= 23 and 0 <= mn <= 59:
            return f"{h:02d}:{mn:02d}"
    return None


def parse_active_slots_bounds(
    active_slots: List[str],
    slot_step_minutes: int = 30,
) -> Tuple[Optional[str], Optional[str]]:
    """Return (earliest 'HH:MM', latest + slot_step_minutes 'HH:MM') from active_slots."""
    normalized = sorted(
        {
            t
            for s in (active_slots or [])
            if (t := parse_slot_time_24h(s)) is not None
        }
    )
    if not normalized:
        return None, None
    start_str = normalized[0]
    lh, lm = map(int, normalized[-1].split(":"))
    total_end_mins = min(24 * 60, lh * 60 + lm + slot_step_minutes)
    eh, em = divmod(total_end_mins, 60)
    end_str = f"{eh:02d}:{em:02d}"
    return start_str, end_str


def build_active_slot_intervals_utc(
    local_date: date_type,
    active_slots: List[str],
    tz: timezone | ZoneInfo = timezone.utc,
    slot_step_minutes: int = 30,
) -> List[Tuple[datetime, datetime]]:
    """Build merged UTC (start, end) intervals for 30-min active_slots in tenant tz."""
    normalized = sorted(
        {
            t
            for s in (active_slots or [])
            if (t := parse_slot_time_24h(s)) is not None
        }
    )
    if not normalized:
        return []
    raw_intervals: List[Tuple[datetime, datetime]] = []
    for hhmm in normalized:
        h, m = map(int, hhmm.split(":"))
        local_start = datetime.combine(local_date, time(h, m), tzinfo=tz)
        local_end = local_start + timedelta(minutes=slot_step_minutes)
        raw_intervals.append((local_start.astimezone(timezone.utc), local_end.astimezone(timezone.utc)))

    merged: List[Tuple[datetime, datetime]] = [raw_intervals[0]]
    for iv_start, iv_end in raw_intervals[1:]:
        prev_start, prev_end = merged[-1]
        if iv_start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, iv_end))
        else:
            merged.append((iv_start, iv_end))
    return merged


def parse_working_hours(
    current_date,
    start_str: str | None,
    end_str: str | None,
    tz: timezone | ZoneInfo = timezone.utc,
) -> Tuple[datetime, datetime]:
    """Parse tenant-local wall-clock HH:MM working hours and convert to UTC datetimes."""
    if start_str:
        h, m = map(int, start_str.split(":"))
        working_start = datetime.combine(current_date, time(h, m), tzinfo=tz).astimezone(timezone.utc)
    else:
        working_start = datetime.combine(current_date, time(0, 0), tzinfo=tz).astimezone(timezone.utc)

    if end_str:
        h, m = map(int, end_str.split(":"))
        if h == 24 and m == 0:
            working_end = datetime.combine(
                current_date + timedelta(days=1), time(0, 0), tzinfo=tz
            ).astimezone(timezone.utc)
        else:
            working_end = datetime.combine(current_date, time(h, m), tzinfo=tz).astimezone(timezone.utc)
    else:
        working_end = datetime.combine(current_date, time(23, 59, 59), tzinfo=tz).astimezone(timezone.utc)

    return working_start, working_end


def check_slot_overlaps(
    slot_start: datetime,
    slot_end: datetime,
    active_bookings: List[Any],
    provider_blocked: List[Any],
    active_reservations: List[Any],
    new_buffer_before: int = 0,
    new_buffer_after: int = 0,
    ignore_buffers: bool = False,
) -> bool:
    """Check if a time slot overlaps with active bookings, blocked periods, or reservations."""
    eff_buffer_before = 0 if ignore_buffers else max(0, int(new_buffer_before or 0))
    eff_buffer_after = 0 if ignore_buffers else max(0, int(new_buffer_after or 0))
    padded_slot_start = slot_start - timedelta(minutes=eff_buffer_before)
    padded_slot_end = slot_end + timedelta(minutes=eff_buffer_after)

    # 1. Check overlaps with Bookings (considering buffer_before and buffer_after)
    for b in active_bookings:
        b_start = b.start_time
        if b_start.tzinfo is None:
            b_start = b_start.replace(tzinfo=timezone.utc)
        b_end = b.end_time
        if b_end.tzinfo is None:
            b_end = b_end.replace(tzinfo=timezone.utc)

        if ignore_buffers:
            buf_before, buf_after = 0, 0
        else:
            buf_before, buf_after = resolve_effective_buffers(
                b.service,
                getattr(b, "service_mode", "in_call"),
            )
        blocked_start = b_start - timedelta(minutes=buf_before)
        blocked_end = b_end + timedelta(minutes=buf_after)

        if blocked_start < padded_slot_end and blocked_end > padded_slot_start:
            return True

    # 2. Check overlaps with BlockedTime
    for bt in provider_blocked:
        bt_start = bt.start_time
        if bt_start.tzinfo is None:
            bt_start = bt_start.replace(tzinfo=timezone.utc)
        bt_end = bt.end_time
        if bt_end.tzinfo is None:
            bt_end = bt_end.replace(tzinfo=timezone.utc)
        if bt_start < padded_slot_end and bt_end > padded_slot_start:
            return True

    # 3. Check overlaps with unexpired ReservedTime
    for r in active_reservations:
        r_start = r.start_time
        if r_start.tzinfo is None:
            r_start = r_start.replace(tzinfo=timezone.utc)
        r_end = r.end_time
        if r_end.tzinfo is None:
            r_end = r_end.replace(tzinfo=timezone.utc)
        if r_start < padded_slot_end and r_end > padded_slot_start:
            return True

    return False
