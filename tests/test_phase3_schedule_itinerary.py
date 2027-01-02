"""Phase 3 verification tests: Schedule & Itinerary Correctness (R-05, R-06, R-10, R-14, R-16)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings
from app.core.state_machine import BookingStatus
from app.models.booking import Booking, ServiceMode
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.client import Client
from app.models.provider import Provider
from app.models.schedule import ProviderWorkDay
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.tenant import Tenant
from app.services.booking import itinerary_service
from app.services.booking.appointment_workflow_service import reschedule_booking_atomically
from app.services.booking.availability_service import get_available_slots
from app.services.booking.booking_command_service import (
    BookingCommandService,
    BookingMutationResult,
)
from app.services.booking.itinerary_service import (
    get_provider_itinerary_conflicts,
    recalculate_provider_itinerary,
    resolve_tenant_local_date,
)
from app.services.booking.schedule_projection_service import (
    project_provider_schedule,
    simulate_booking_impact,
)


def _seed_tenant(
    db_session,
    *,
    subdomain: str,
    tz: str = "Australia/Hobart",
    buffer_before: int = 15,
    buffer_after: int = 15,
):
    tenant = Tenant(
        name=f"SYNTHETIC {subdomain}",
        subdomain=subdomain,
        timezone=tz,
        allow_in_call=True,
        allow_out_call=True,
        address="100 Macquarie St, Hobart TAS 7000",
        latitude=-42.8821,
        longitude=147.3272,
    )
    db_session.add(tenant)
    db_session.flush()

    provider = Provider(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Provider {subdomain}",
        active=True,
        allow_in_call=True,
        allow_out_call=True,
        in_call_address="100 Macquarie St, Hobart TAS 7000",
        ignore_company_hours=True,
    )
    service = Service(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Service {subdomain}",
        duration=60,
        price=150.0,
        active=True,
        allow_in_call=True,
        allow_out_call=True,
        buffer_before=buffer_before,
        buffer_after=buffer_after,
        outcall_buffer_before=15,
        outcall_buffer_after=15,
        deposit_amount=0.0,
    )
    client = Client(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Client {subdomain}",
        phone="0411222333",
        active=True,
    )
    db_session.add_all([provider, service, client])
    db_session.flush()

    db_session.add(
        ServiceProvider(tenant_id=tenant.id, provider_id=provider.id, service_id=service.id)
    )
    for wd in range(7):
        db_session.add(
            ProviderWorkDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                weekday=wd,
                is_working=True,
                start_time="08:00",
                end_time="20:00",
            )
        )
    db_session.commit()
    return {
        "tenant": tenant,
        "provider": provider,
        "service": service,
        "client": client,
    }


def test_r05_resolve_tenant_local_date_and_conflicts_timezone(db_session):
    """R-05: Tenant-local date resolution and get_provider_itinerary_conflicts use tenant_tz."""
    env = _seed_tenant(db_session, subdomain="p3-r05", tz="Australia/Hobart")
    # 2026-12-15 09:00 AEDT (UTC+11) == 2026-12-14 22:00 UTC
    utc_dt = datetime(2026, 12, 14, 22, 0, 0, tzinfo=timezone.utc)
    assert resolve_tenant_local_date(db_session, env["tenant"].id, utc_dt) == date(2026, 12, 15)

    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=utc_dt,
        end_time=utc_dt + timedelta(minutes=60),
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
        has_itinerary_conflict=True,
        itinerary_conflict="Synthetic conflict",
    )
    db_session.add(booking)
    db_session.commit()

    # Querying by local date 2026-12-15 (even with tenant_id=None, provider_id=provider.id) finds it
    conflicts = get_provider_itinerary_conflicts(
        db_session,
        provider_id=env["provider"].id,
        tenant_id=None,
        date_from=date(2026, 12, 15),
        date_to=date(2026, 12, 15),
    )
    assert len(conflicts) == 1
    assert conflicts[0].booking_id == booking.id
    assert conflicts[0].target_date == "2026-12-15"

    # Querying 2026-12-14 local date does NOT match the 2026-12-15 AEDT booking
    conflicts_prev = get_provider_itinerary_conflicts(
        db_session,
        provider_id=env["provider"].id,
        tenant_id=env["tenant"].id,
        date_from=date(2026, 12, 14),
        date_to=date(2026, 12, 14),
    )
    assert len(conflicts_prev) == 0


def test_r05_availability_service_datetime_uses_tenant_local_date(db_session):
    """R-05: get_available_slots with datetime input uses tenant-local date instead of UTC .date()."""
    env = _seed_tenant(db_session, subdomain="p3-r05-avail", tz="Australia/Hobart")
    # 2026-12-14 22:00 UTC is 2026-12-15 09:00 AEDT
    dt_query = datetime(2026, 12, 14, 22, 0, 0, tzinfo=timezone.utc)
    slots = get_available_slots(
        db_session,
        date=dt_query,
        service_duration=60,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        enforce_min_notice=False,
    )
    assert len(slots) > 0
    for slot in slots:
        local_day = slot["start"].astimezone(resolve_tenant_local_date.__globals__["resolve_tenant_timezone"](env["tenant"])).date()
        assert local_day == date(2026, 12, 15)


def test_r06_ignore_buffers_persists_and_resets_on_standard_reschedule(db_session):
    """R-06: ignore_buffers=True persists on in_call booking, preserves 0 buffers on itinerary recalc, and resets on standard reschedule."""
    env = _seed_tenant(db_session, subdomain="p3-r06", tz="UTC", buffer_before=15, buffer_after=15)

    # Existing booking 09:00-10:00 (with 15m buffers -> 08:45-10:15)
    b1 = BookingCommandService.create_booking(
        db_session,
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime(2026, 12, 16, 9, 0, tzinfo=timezone.utc),
        end_time=datetime(2026, 12, 16, 10, 0, tzinfo=timezone.utc),
        status=BookingStatus.CONFIRMED,
        service_mode=ServiceMode.IN_CALL.value,
    )
    # Second booking initially at 12:00-13:00
    b2 = BookingCommandService.create_booking(
        db_session,
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc),
        end_time=datetime(2026, 12, 16, 13, 0, tzinfo=timezone.utc),
        status=BookingStatus.CONFIRMED,
        service_mode=ServiceMode.IN_CALL.value,
    )
    db_session.commit()

    # Reschedule b2 to 10:15-11:15 with ignore_buffers=True (adjacent to b1's post_buffer 10:15)
    reschedule_booking_atomically(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=b2.id,
        new_start=datetime(2026, 12, 16, 10, 15, tzinfo=timezone.utc),
        new_end=datetime(2026, 12, 16, 11, 15, tzinfo=timezone.utc),
        ignore_buffers=True,
    )
    db_session.commit()
    db_session.refresh(b2)
    assert b2.ignore_buffers is True
    assert b2.has_itinerary_conflict is False

    # Re-running itinerary recalculation preserves (0, 0) buffers on b2
    recalc_res = recalculate_provider_itinerary(
        db_session, provider_id=env["provider"].id, target_date=date(2026, 12, 16)
    )
    assert recalc_res.has_conflicts is False
    b2_slots = (
        db_session.query(BookingSlotAllocation)
        .filter(BookingSlotAllocation.booking_id == b2.id)
        .order_by(BookingSlotAllocation.slot_start.asc())
        .all()
    )
    assert len(b2_slots) == 4  # exactly 60 minutes (4 x 15m), no pre/post buffer slots

    # Standard reschedule without ignore_buffers resets ignore_buffers to False
    res_std = BookingCommandService.reschedule_booking(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=b2.id,
        new_start=datetime(2026, 12, 16, 14, 0, tzinfo=timezone.utc),
        new_end=datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc),
        ignore_buffers=False,
        return_result=True,
    )
    assert isinstance(res_std, BookingMutationResult)
    assert res_std.booking.ignore_buffers is False


def test_r10_schedule_projection_service_minute_level_and_readonly(db_session):
    """R-10: schedule_projection_service computes minute-level waits/overlaps without DB writes."""
    env = _seed_tenant(db_session, subdomain="p3-r10", tz="UTC", buffer_before=10, buffer_after=10)
    b1 = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime(2026, 12, 17, 9, 0, tzinfo=timezone.utc),
        end_time=datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc),
        status=BookingStatus.IN_PROGRESS,
        service_mode="in_call",
        actual_start_time=datetime(2026, 12, 17, 9, 7, tzinfo=timezone.utc),
    )
    b2 = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime(2026, 12, 17, 10, 20, tzinfo=timezone.utc),
        end_time=datetime(2026, 12, 17, 11, 20, tzinfo=timezone.utc),
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add_all([b1, b2])
    db_session.commit()

    # b1 started at 09:07 -> forecast_end 10:07 -> +10m post_buffer = 10:17 -> +10m b2 pre_buffer = 10:27
    # b2 client_start is 10:20 -> predicted_wait_minutes == 7
    proj = project_provider_schedule(
        db_session,
        provider_id=env["provider"].id,
        target_date=date(2026, 12, 17),
    )
    assert len(proj.appointments) == 2
    assert proj.appointments[1].predicted_wait_minutes == 7
    assert proj.appointments[1].overlaps_previous is True
    assert proj.total_predicted_wait_minutes == 7

    # simulate_booking_impact is strictly read-only
    with patch.object(db_session, "commit", side_effect=AssertionError("no commit")), patch.object(
        db_session, "flush", side_effect=AssertionError("no flush")
    ):
        sim = simulate_booking_impact(
            db_session,
            tenant_id=env["tenant"].id,
            provider_id=env["provider"].id,
            service_id=env["service"].id,
            candidate_start=datetime(2026, 12, 17, 13, 0, tzinfo=timezone.utc),
            candidate_end=datetime(2026, 12, 17, 14, 0, tzinfo=timezone.utc),
            service_mode="in_call",
        )
    assert sim.feasible is True
    assert sim.total_added_wait_minutes == 0


def test_r14_web_arrival_alert_loop_default_false_and_generic_worker_in_compose():
    """R-14: WEB_ARRIVAL_ALERT_LOOP_ENABLED defaults False and generic-outbox-worker is in docker-compose.prod.yml."""
    s = Settings(_env_file=None)
    assert s.WEB_ARRIVAL_ALERT_LOOP_ENABLED is False

    compose_path = Path("docker-compose.prod.yml")
    compose_data = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    services = compose_data["services"]
    assert "generic-outbox-worker" in services
    worker = services["generic-outbox-worker"]
    assert worker["command"] == ["python", "-m", "app.worker", "generic"]
    assert "PYTHONUNBUFFERED=1" in worker["environment"]
    assert "APP_ENV=production" in worker["environment"]
    assert "postgres" in worker["depends_on"]
    assert "redis" in worker["depends_on"]


def test_r16_noshow_excluded_and_savepoint_preserves_uncommitted_work(db_session, monkeypatch):
    """R-16: NO_SHOW bookings are excluded from itinerary/conflicts, and savepoint preserves caller work."""
    env = _seed_tenant(db_session, subdomain="p3-r16", tz="UTC")
    b_noshow = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime(2026, 12, 18, 9, 0, tzinfo=timezone.utc),
        end_time=datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc),
        status=BookingStatus.NO_SHOW,
        service_mode="in_call",
        has_itinerary_conflict=True,
        itinerary_conflict="Stale conflict",
    )
    b_active = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc),
        end_time=datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc),
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add_all([b_noshow, b_active])
    db_session.commit()

    assert get_provider_itinerary_conflicts(db_session, provider_id=env["provider"].id) == []
    res = recalculate_provider_itinerary(
        db_session, provider_id=env["provider"].id, target_date=date(2026, 12, 18)
    )
    assert res.bookings_evaluated == 1

    # Non-slot IntegrityError re-raises; slot-collision IntegrityError keeps caller's uncommitted work
    env["provider"].name = "UNCOMMITTED_IN_CALL_WORK"
    db_session.flush()

    def _raise_slot_conflict(*args, **kwargs):
        raise IntegrityError(
            "INSERT INTO booking_slot_allocations",
            {},
            Exception(
                "UNIQUE constraint failed: booking_slot_allocations.provider_id, booking_slot_allocations.slot_start"
            ),
        )

    monkeypatch.setattr(
        itinerary_service, "_synchronize_booking_slot_allocations", _raise_slot_conflict
    )
    res_err = recalculate_provider_itinerary(
        db_session, provider_id=env["provider"].id, target_date=date(2026, 12, 18)
    )
    assert res_err.has_conflicts is True
    assert res_err.conflicts[0].conflict_type == "SLOT_COLLISION"
    assert (
        db_session.query(Provider.name).filter(Provider.id == env["provider"].id).scalar()
        == "UNCOMMITTED_IN_CALL_WORK"
    )
