"""Regression tests for tenant-local itinerary recalculation, zero-buffer in-call bookings,
and candidate-buffer conflict checks in conversational booking.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.core.state_machine import BookingStatus
from app.models.booking import Booking, ServiceMode
from app.models.client import Client
from app.models.provider import Provider
from app.models.schedule import ProviderWorkDay
from app.models.service import Service
from app.models.tenant import Tenant
from app.services.booking.conversational_booking_service import _check_slot_conflicts
from app.services.booking.itinerary_service import (
    recalculate_provider_itinerary,
    resolve_provider_shift,
)

HOBART_TZ = ZoneInfo("Australia/Hobart")


@pytest.fixture
def hobart_fixtures(db_session):
    """Create an Australia/Hobart tenant, provider with 11:00-24:00 shift, client, and zero-buffer service."""
    tenant = Tenant(
        name="Hobart Zero-Buffer Studio",
        subdomain="hobart-itinerary",
        timezone="Australia/Hobart",
        allow_in_call=True,
        allow_out_call=True,
        address="Hobart CBD",
    )
    db_session.add(tenant)
    db_session.flush()

    provider = Provider(
        tenant_id=tenant.id,
        name="Chloe Hobart",
        allow_in_call=True,
        allow_out_call=True,
        in_call_address="Hobart CBD",
        active=True,
    )
    db_session.add(provider)
    db_session.flush()

    client = Client(
        tenant_id=tenant.id,
        name="Alex Taylor",
        email="alex.hobart@example.com",
        phone="+61400111222",
    )
    db_session.add(client)
    db_session.flush()

    service_zero = Service(
        tenant_id=tenant.id,
        name="In-Call Zero Buffer",
        duration=30,
        price=Decimal("80.00"),
        buffer_before=0,
        buffer_after=0,
        outcall_buffer_before=0,
        outcall_buffer_after=0,
        allow_in_call=True,
        allow_out_call=False,
        active=True,
    )
    service_buffered = Service(
        tenant_id=tenant.id,
        name="In-Call Post-Buffered",
        duration=30,
        price=Decimal("90.00"),
        buffer_before=0,
        buffer_after=15,
        outcall_buffer_before=0,
        outcall_buffer_after=0,
        allow_in_call=True,
        allow_out_call=False,
        active=True,
    )
    db_session.add_all([service_zero, service_buffered])
    db_session.flush()

    # Target date: 2026-12-26 (Saturday, weekday=5), AEDT = UTC+11
    target_date = date(2026, 12, 26)
    workday = ProviderWorkDay(
        tenant_id=tenant.id,
        provider_id=provider.id,
        weekday=target_date.weekday(),
        start_time="11:00",
        end_time="24:00",
        is_working=True,
    )
    db_session.add(workday)
    db_session.commit()

    return {
        "tenant": tenant,
        "provider": provider,
        "client": client,
        "service_zero": service_zero,
        "service_buffered": service_buffered,
        "target_date": target_date,
    }


def _hobart_utc(d: date, hour: int, minute: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hour, minute, tzinfo=HOBART_TZ).astimezone(timezone.utc)


def test_hobart_shift_start_booking_no_false_conflict(db_session, hobart_fixtures):
    """11:00-12:00 Hobart local (00:00-01:00 UTC) on an 11:00-24:00 local shift must not conflict."""
    tenant = hobart_fixtures["tenant"]
    provider = hobart_fixtures["provider"]
    client = hobart_fixtures["client"]
    service = hobart_fixtures["service_zero"]
    target_date = hobart_fixtures["target_date"]

    is_working, shift_start, shift_end = resolve_provider_shift(db_session, provider, target_date)
    assert is_working is True
    assert shift_start == _hobart_utc(target_date, 11, 0)
    assert shift_end == datetime(2026, 12, 27, 0, 0, tzinfo=HOBART_TZ).astimezone(timezone.utc)

    booking = Booking(
        tenant_id=tenant.id,
        client_id=client.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=_hobart_utc(target_date, 11, 0),
        end_time=_hobart_utc(target_date, 12, 0),
        status=BookingStatus.CONFIRMED,
        service_mode=ServiceMode.IN_CALL.value,
    )
    db_session.add(booking)
    db_session.commit()

    result = recalculate_provider_itinerary(db_session, provider.id, target_date)
    db_session.commit()
    db_session.refresh(booking)

    assert result.success is True
    assert result.bookings_evaluated == 1
    assert result.has_conflicts is False
    assert result.conflicts == []
    assert booking.has_itinerary_conflict is False
    assert booking.itinerary_conflict is None


def test_back_to_back_zero_buffer_incall_bookings_no_conflict(db_session, hobart_fixtures):
    """Back-to-back zero-buffer in-call bookings (12:30-13:00, 13:00-13:30, 13:30-14:30 local) must not conflict."""
    tenant = hobart_fixtures["tenant"]
    provider = hobart_fixtures["provider"]
    client = hobart_fixtures["client"]
    service = hobart_fixtures["service_zero"]
    target_date = hobart_fixtures["target_date"]

    slots = [
        ((12, 30), (13, 0)),
        ((13, 0), (13, 30)),
        ((13, 30), (14, 30)),
    ]
    bookings = []
    for (sh, sm), (eh, em) in slots:
        b = Booking(
            tenant_id=tenant.id,
            client_id=client.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=_hobart_utc(target_date, sh, sm),
            end_time=_hobart_utc(target_date, eh, em),
            status=BookingStatus.CONFIRMED,
            service_mode=ServiceMode.IN_CALL.value,
        )
        db_session.add(b)
        bookings.append(b)
    db_session.commit()

    result = recalculate_provider_itinerary(db_session, provider.id, target_date)
    db_session.commit()

    assert result.success is True
    assert result.bookings_evaluated == 3
    assert result.has_conflicts is False
    assert result.conflicts == []

    for b in bookings:
        db_session.refresh(b)
        assert b.has_itinerary_conflict is False
        assert b.itinerary_conflict is None


def test_booking_outside_local_shift_flags_conflict_with_local_time_message(db_session, hobart_fixtures):
    """09:00-10:00 Hobart local (22:00-23:00 UTC previous day) on 11:00-24:00 shift flags local-time conflict."""
    tenant = hobart_fixtures["tenant"]
    provider = hobart_fixtures["provider"]
    client = hobart_fixtures["client"]
    service = hobart_fixtures["service_zero"]
    target_date = hobart_fixtures["target_date"]

    booking = Booking(
        tenant_id=tenant.id,
        client_id=client.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=_hobart_utc(target_date, 9, 0),
        end_time=_hobart_utc(target_date, 10, 0),
        status=BookingStatus.CONFIRMED,
        service_mode=ServiceMode.IN_CALL.value,
    )
    db_session.add(booking)
    db_session.commit()

    result = recalculate_provider_itinerary(db_session, provider.id, target_date)
    db_session.commit()
    db_session.refresh(booking)

    assert result.success is True
    assert result.bookings_evaluated == 1
    assert result.has_conflicts is True
    assert len(result.conflicts) == 1
    assert booking.has_itinerary_conflict is True
    assert booking.itinerary_conflict is not None
    assert "09:00" in booking.itinerary_conflict
    assert "11:00" in booking.itinerary_conflict
    assert "22:00" not in booking.itinerary_conflict


def test_check_slot_conflicts_catches_candidate_buffer_after_overlap(db_session, hobart_fixtures):
    """Candidate service with buffer_after=15 adjacent to an existing booking must be caught by _check_slot_conflicts."""
    tenant = hobart_fixtures["tenant"]
    provider = hobart_fixtures["provider"]
    client = hobart_fixtures["client"]
    service_zero = hobart_fixtures["service_zero"]
    service_buffered = hobart_fixtures["service_buffered"]
    target_date = hobart_fixtures["target_date"]

    existing = Booking(
        tenant_id=tenant.id,
        client_id=client.id,
        provider_id=provider.id,
        service_id=service_zero.id,
        start_time=_hobart_utc(target_date, 13, 0),
        end_time=_hobart_utc(target_date, 13, 30),
        status=BookingStatus.CONFIRMED,
        service_mode=ServiceMode.IN_CALL.value,
    )
    db_session.add(existing)
    db_session.commit()

    # Adjacent 12:30-13:00 with buffer_after=15 -> padded_end=13:15 overlaps existing 13:00-13:30
    conflict_buffered = _check_slot_conflicts(
        db_session,
        tenant_id=tenant.id,
        provider_obj=provider,
        service_obj=service_buffered,
        start_time=_hobart_utc(target_date, 12, 30),
        end_time=_hobart_utc(target_date, 13, 0),
        service_mode=ServiceMode.IN_CALL.value,
    )
    assert conflict_buffered is not None
    assert "overlaps" in conflict_buffered.lower()

    # Adjacent 12:30-13:00 with buffer_after=0 -> padded_end=13:00 does NOT overlap 13:00-13:30
    conflict_zero = _check_slot_conflicts(
        db_session,
        tenant_id=tenant.id,
        provider_obj=provider,
        service_obj=service_zero,
        start_time=_hobart_utc(target_date, 12, 30),
        end_time=_hobart_utc(target_date, 13, 0),
        service_mode=ServiceMode.IN_CALL.value,
    )
    assert conflict_zero is None
