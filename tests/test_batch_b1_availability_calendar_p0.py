"""Batch B1 P0 regression tests: availability timezone, schedule sync, zero-buffer parity,
PUT /api/bookings/{id} reallocation/conflict/IDOR, admin reschedule status preservation,
tenant-wide arrival short links with cross-provider fail-closed isolation, and Hobart-formatted
public arrival reschedule SMS."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.api.routers.providers import sync_workdays_from_schedule
from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.booking import Booking
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.client import Client
from app.models.location import Location
from app.models.provider import Provider
from app.models.schedule import ProviderWorkDay
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.tenant import Tenant
from app.models.user import User
from app.services.booking import availability_service, slot_allocation_service
from app.services.sms.arrival_service import (
    ArrivalNotFoundError,
    _validate_scope,
    create_arrival_session,
    create_arrival_session_for_booking,
)
from app.services.sms.booking_notification_service import (
    _ensure_arrival_short_link_for_booking,
    enqueue_booking_confirmation_sms,
)


def _auth_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }


def _future_local_date(tz_name: str = "Australia/Hobart", days_ahead: int = 10) -> date:
    tz = ZoneInfo(tz_name)
    return datetime.now(tz).date() + timedelta(days=days_ahead)


def _seed_hobart_tenant(db: Session, subdomain: str) -> dict:
    tenant = Tenant(
        name=f"SYNTHETIC Hobart Studio {subdomain}",
        subdomain=subdomain,
        timezone="Australia/Hobart",
        allow_in_call=True,
        allow_out_call=True,
    )
    db.add(tenant)
    db.flush()

    admin = User(
        tenant_id=tenant.id,
        login=f"admin-{subdomain}@example.invalid",
        email=f"admin-{subdomain}@example.invalid",
        password_hash="synthetic-not-a-credential",
        role="admin",
        is_active=True,
    )
    db.add(admin)
    db.flush()

    provider = Provider(
        tenant_id=tenant.id,
        name="SYNTHETIC Provider Hobart",
        active=True,
        allow_in_call=True,
        allow_out_call=True,
    )
    db.add(provider)
    db.flush()

    service = Service(
        tenant_id=tenant.id,
        name="SYNTHETIC Zero-Buffer 60m",
        duration=60,
        price=150.0,
        buffer_before=0,
        buffer_after=0,
        active=True,
        allow_in_call=True,
        allow_out_call=False,
    )
    db.add(service)
    db.flush()

    db.add(ServiceProvider(tenant_id=tenant.id, provider_id=provider.id, service_id=service.id))

    client_obj = Client(
        tenant_id=tenant.id,
        name="SYNTHETIC Client Hobart",
        phone="+61411000101",
        email=f"client-{subdomain}@example.invalid",
        sms_consent=True,
        opted_out=False,
        active=True,
    )
    db.add(client_obj)
    db.flush()

    return {
        "tenant": tenant,
        "admin": admin,
        "provider": provider,
        "service": service,
        "client": client_obj,
    }


def test_hobart_timezone_working_hours_availability(db_session: Session):
    """ProviderWorkDay 09:00-17:00 in Australia/Hobart must map to Hobart local hours, not UTC."""
    env = _seed_hobart_tenant(db_session, "b1-hobart-tz")
    hobart_tz = ZoneInfo("Australia/Hobart")
    target_date = _future_local_date("Australia/Hobart", days_ahead=14)

    db_session.add(
        ProviderWorkDay(
            tenant_id=env["tenant"].id,
            provider_id=env["provider"].id,
            weekday=target_date.weekday(),
            start_time="09:00",
            end_time="17:00",
            is_working=True,
        )
    )
    db_session.commit()

    slots = availability_service.get_available_slots(
        db=db_session,
        service_duration=60,
        provider_id=env["provider"].id,
        date=target_date,
        service_id=env["service"].id,
        service_mode="in_call",
    )
    assert len(slots) > 0

    raw_first = slots[0]["start"]
    raw_last = slots[-1]["end"]
    first_start_utc = (
        datetime.fromisoformat(raw_first.replace("Z", "+00:00"))
        if isinstance(raw_first, str)
        else raw_first
    )
    last_end_utc = (
        datetime.fromisoformat(raw_last.replace("Z", "+00:00"))
        if isinstance(raw_last, str)
        else raw_last
    )
    if first_start_utc.tzinfo is None:
        first_start_utc = first_start_utc.replace(tzinfo=timezone.utc)
    if last_end_utc.tzinfo is None:
        last_end_utc = last_end_utc.replace(tzinfo=timezone.utc)

    expected_first_local = datetime(
        target_date.year, target_date.month, target_date.day, 9, 0, tzinfo=hobart_tz
    )
    expected_last_local = datetime(
        target_date.year, target_date.month, target_date.day, 17, 0, tzinfo=hobart_tz
    )

    assert first_start_utc == expected_first_local.astimezone(timezone.utc)
    assert last_end_utc == expected_last_local.astimezone(timezone.utc)
    assert first_start_utc.astimezone(hobart_tz).hour == 9
    assert last_end_utc.astimezone(hobart_tz).hour == 17


def test_sync_workdays_from_schedule_persists_edits(db_session: Session):
    """Editing a provider's weekly_schedule must update existing ProviderWorkDay start/end times."""
    env = _seed_hobart_tenant(db_session, "b1-sync-workdays")
    tenant = env["tenant"]
    provider = env["provider"]

    initial_schedule = {
        "monday": {
            "is_working": True,
            "is_recurring": True,
            "active_slots": ["09:00", "09:30", "10:00", "10:30", "16:30"],
        },
        "tuesday": {
            "is_working": True,
            "is_recurring": True,
            "start_time": "08:30",
            "end_time": "16:00",
        },
    }
    sync_workdays_from_schedule(db_session, tenant.id, provider.id, initial_schedule)
    db_session.commit()

    mon = (
        db_session.query(ProviderWorkDay)
        .filter_by(tenant_id=tenant.id, provider_id=provider.id, weekday=0, location_id=None)
        .first()
    )
    tue = (
        db_session.query(ProviderWorkDay)
        .filter_by(tenant_id=tenant.id, provider_id=provider.id, weekday=1, location_id=None)
        .first()
    )
    assert mon is not None and mon.is_working is True
    assert mon.start_time == "09:00"
    assert mon.end_time == "17:00"
    assert tue is not None and tue.start_time == "08:30" and tue.end_time == "16:00"

    edited_schedule = {
        "monday": {
            "is_working": True,
            "is_recurring": True,
            "active_slots": ["10:00", "10:30", "14:00", "14:30"],
        },
        "tuesday": {
            "is_working": True,
            "is_recurring": True,
            "start_time": "11:00",
            "end_time": "18:30",
        },
    }
    sync_workdays_from_schedule(db_session, tenant.id, provider.id, edited_schedule)
    db_session.commit()

    db_session.refresh(mon)
    db_session.refresh(tue)
    assert mon.start_time == "10:00"
    assert mon.end_time == "15:00"
    assert tue.start_time == "11:00"
    assert tue.end_time == "18:30"


def test_zero_buffer_read_write_consistency_no_false_409(client: TestClient, db_session: Session):
    """A zero-buffer service offered back-to-back by availability must book back-to-back without 409."""
    env = _seed_hobart_tenant(db_session, "b1-zero-buf")
    hobart_tz = ZoneInfo("Australia/Hobart")
    target_date = _future_local_date("Australia/Hobart", days_ahead=12)

    db_session.add(
        ProviderWorkDay(
            tenant_id=env["tenant"].id,
            provider_id=env["provider"].id,
            weekday=target_date.weekday(),
            start_time="09:00",
            end_time="17:00",
            is_working=True,
        )
    )
    db_session.commit()

    headers = _auth_headers(env["tenant"], env["admin"])

    slot1_start = datetime(
        target_date.year, target_date.month, target_date.day, 10, 0, tzinfo=hobart_tz
    ).astimezone(timezone.utc)
    slot1_end = slot1_start + timedelta(minutes=60)
    slot2_start = slot1_end
    slot2_end = slot2_start + timedelta(minutes=60)

    r1 = client.post(
        "/api/bookings",
        json={
            "client_id": env["client"].id,
            "service_id": env["service"].id,
            "provider_id": env["provider"].id,
            "start_time": slot1_start.isoformat(),
            "end_time": slot1_end.isoformat(),
            "service_mode": "in_call",
        },
        headers=headers,
    )
    assert r1.status_code in (200, 201), r1.text

    # Read path must offer 11:00-12:00 Hobart as available
    avail_resp = client.get(
        "/api/public/availability",
        params={
            "service_id": env["service"].id,
            "provider_id": env["provider"].id,
            "date": target_date.isoformat(),
            "service_mode": "in_call",
        },
        headers={"X-Tenant": env["tenant"].subdomain},
    )
    assert avail_resp.status_code == 200, avail_resp.text
    avail_starts = {
        datetime.fromisoformat(s["start"].replace("Z", "+00:00"))
        for s in avail_resp.json()["data"]
    }
    assert slot2_start in avail_starts

    # Write path must accept the offered back-to-back slot with zero false 409
    r2 = client.post(
        "/api/bookings",
        json={
            "client_id": env["client"].id,
            "service_id": env["service"].id,
            "provider_id": env["provider"].id,
            "start_time": slot2_start.isoformat(),
            "end_time": slot2_end.isoformat(),
            "service_mode": "in_call",
        },
        headers=headers,
    )
    assert r2.status_code in (200, 201), r2.text


def test_public_availability_accepts_plain_yyyy_mm_dd_date(client: TestClient, db_session: Session):
    """GET /api/public/availability?date=YYYY-MM-DD must accept a plain date string."""
    env = _seed_hobart_tenant(db_session, "b1-pub-date")
    hobart_tz = ZoneInfo("Australia/Hobart")
    target_date = _future_local_date("Australia/Hobart", days_ahead=15)

    db_session.add(
        ProviderWorkDay(
            tenant_id=env["tenant"].id,
            provider_id=env["provider"].id,
            weekday=target_date.weekday(),
            start_time="10:00",
            end_time="14:00",
            is_working=True,
        )
    )
    db_session.commit()

    resp = client.get(
        "/api/public/availability",
        params={
            "service_id": env["service"].id,
            "provider_id": env["provider"].id,
            "date": target_date.strftime("%Y-%m-%d"),
        },
        headers={"X-Tenant": env["tenant"].subdomain},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert len(body["data"]) > 0
    first_local = datetime.fromisoformat(
        body["data"][0]["start"].replace("Z", "+00:00")
    ).astimezone(hobart_tz)
    assert first_local.date() == target_date
    assert first_local.hour == 10 and first_local.minute == 0


def test_put_booking_slot_reallocation_conflict_and_idor(client: TestClient, db_session: Session):
    """PUT /api/bookings/{id} must reallocate slots atomically, return 409 on conflict, and block cross-tenant IDOR."""
    env1 = _seed_hobart_tenant(db_session, "b1-put-t1")
    env2 = _seed_hobart_tenant(db_session, "b1-put-t2")
    loc2 = Location(tenant_id=env2["tenant"].id, name="SYNTHETIC T2 Location", address="2 Other St")
    db_session.add(loc2)

    hobart_tz = ZoneInfo("Australia/Hobart")
    target_date = _future_local_date("Australia/Hobart", days_ahead=11)
    db_session.add(
        ProviderWorkDay(
            tenant_id=env1["tenant"].id,
            provider_id=env1["provider"].id,
            weekday=target_date.weekday(),
            start_time="09:00",
            end_time="17:00",
            is_working=True,
        )
    )
    db_session.commit()

    headers = _auth_headers(env1["tenant"], env1["admin"])

    a_start = datetime(
        target_date.year, target_date.month, target_date.day, 10, 0, tzinfo=hobart_tz
    ).astimezone(timezone.utc)
    a_end = a_start + timedelta(minutes=60)

    b_start = datetime(
        target_date.year, target_date.month, target_date.day, 13, 0, tzinfo=hobart_tz
    ).astimezone(timezone.utc)
    b_end = b_start + timedelta(minutes=60)

    r_a = client.post(
        "/api/bookings",
        json={
            "client_id": env1["client"].id,
            "service_id": env1["service"].id,
            "provider_id": env1["provider"].id,
            "start_time": a_start.isoformat(),
            "end_time": a_end.isoformat(),
        },
        headers=headers,
    )
    assert r_a.status_code in (200, 201), r_a.text
    r_a_body = r_a.json()
    booking_a_id = r_a_body["data"]["id"] if "data" in r_a_body else r_a_body["id"]

    r_b = client.post(
        "/api/bookings",
        json={
            "client_id": env1["client"].id,
            "service_id": env1["service"].id,
            "provider_id": env1["provider"].id,
            "start_time": b_start.isoformat(),
            "end_time": b_end.isoformat(),
        },
        headers=headers,
    )
    assert r_b.status_code in (200, 201), r_b.text

    # 1. Reallocate Booking A to 11:00-12:00 Hobart
    moved_start = datetime(
        target_date.year, target_date.month, target_date.day, 11, 0, tzinfo=hobart_tz
    ).astimezone(timezone.utc)
    moved_end = moved_start + timedelta(minutes=60)

    r_move = client.put(
        f"/api/bookings/{booking_a_id}",
        json={"start_time": moved_start.isoformat(), "end_time": moved_end.isoformat()},
        headers=headers,
    )
    assert r_move.status_code == 200, r_move.text

    allocs_a = (
        db_session.query(BookingSlotAllocation)
        .filter_by(booking_id=booking_a_id)
        .order_by(BookingSlotAllocation.slot_start.asc())
        .all()
    )
    assert len(allocs_a) == 4
    first_alloc = allocs_a[0].slot_start
    if first_alloc.tzinfo is None:
        first_alloc = first_alloc.replace(tzinfo=timezone.utc)
    assert first_alloc == moved_start

    # 2. Moving Booking A onto Booking B (13:00-14:00) must fail with 409 Conflict
    r_conflict = client.put(
        f"/api/bookings/{booking_a_id}",
        json={"start_time": b_start.isoformat(), "end_time": b_end.isoformat()},
        headers=headers,
    )
    assert r_conflict.status_code == 409, r_conflict.text

    # Verify Booking A kept its 11:00-12:00 allocations intact after rollback
    db_session.expire_all()
    booking_a_row = db_session.query(Booking).filter_by(id=booking_a_id).first()
    persisted_start = booking_a_row.start_time
    if persisted_start.tzinfo is None:
        persisted_start = persisted_start.replace(tzinfo=timezone.utc)
    assert persisted_start == moved_start

    # 3. IDOR checks: cross-tenant provider_id, service_id, location_id must fail closed with 404
    r_idor_prov = client.put(
        f"/api/bookings/{booking_a_id}",
        json={"provider_id": env2["provider"].id},
        headers=headers,
    )
    assert r_idor_prov.status_code == 404, r_idor_prov.text

    r_idor_svc = client.put(
        f"/api/bookings/{booking_a_id}",
        json={"service_id": env2["service"].id},
        headers=headers,
    )
    assert r_idor_svc.status_code == 404, r_idor_svc.text

    # location_id is not mutable via BookingUpdate; verify it is never set to cross-tenant loc2
    r_idor_loc = client.put(
        f"/api/bookings/{booking_a_id}",
        json={"location_id": loc2.id},
        headers=headers,
    )
    assert r_idor_loc.status_code in (200, 404), r_idor_loc.text
    if r_idor_loc.status_code == 200:
        assert r_idor_loc.json()["data"]["location_id"] is None

    # 4. Lowercase status transitions ("confirmed" -> "no_show") succeed cleanly
    r_conf = client.put(
        f"/api/bookings/{booking_a_id}",
        json={"status": "confirmed"},
        headers=headers,
    )
    assert r_conf.status_code == 200, r_conf.text
    assert r_conf.json()["data"]["status"] == "confirmed"

    r_noshow = client.put(
        f"/api/bookings/{booking_a_id}",
        json={"status": "no_show"},
        headers=headers,
    )
    assert r_noshow.status_code == 200, r_noshow.text
    assert r_noshow.json()["data"]["status"] == "no_show"


def test_admin_reschedule_preserves_confirmed_within_30m(client: TestClient, db_session: Session):
    """POST /api/admin/bookings/{id}/reschedule within 30m must succeed and preserve CONFIRMED status."""
    env = _seed_hobart_tenant(db_session, "b1-resched-30m")
    hobart_tz = ZoneInfo("Australia/Hobart")
    now_utc = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    # Booking starts 20 minutes from now (inside 30-minute window)
    start_utc = now_utc + timedelta(minutes=20)
    end_utc = start_utc + timedelta(minutes=60)
    new_start_utc = start_utc + timedelta(minutes=30)
    new_end_utc = new_start_utc + timedelta(minutes=60)

    # Ensure provider is working across today and tomorrow in Hobart
    local_today = now_utc.astimezone(hobart_tz).date()
    for offset in (-1, 0, 1):
        wd_date = local_today + timedelta(days=offset)
        db_session.add(
            ProviderWorkDay(
                tenant_id=env["tenant"].id,
                provider_id=env["provider"].id,
                weekday=wd_date.weekday(),
                start_time="00:00",
                end_time="23:59",
                is_working=True,
            )
        )
    db_session.flush()

    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=start_utc,
        end_time=end_utc,
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add(booking)
    db_session.flush()
    slot_allocation_service.create_allocations_for_booking(
        db_session, booking=booking, buffer_before=0, buffer_after=0
    )
    db_session.commit()

    headers = _auth_headers(env["tenant"], env["admin"])
    resp = client.post(
        f"/api/admin/bookings/{booking.id}/reschedule",
        json={
            "new_start": new_start_utc.isoformat(),
            "new_end": new_end_utc.isoformat(),
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["ok"] is True
    assert payload["data"]["status"] == BookingStatus.CONFIRMED.value


def test_tenant_wide_sms_account_arrival_short_link_and_cross_provider_isolation(db_session: Session):
    """Tenant-wide SmsAccount(provider_id=None) scope passes while cross-provider links fail closed."""
    from types import SimpleNamespace

    env = _seed_hobart_tenant(db_session, "b1-tenant-wide-arrival")
    tenant = env["tenant"]
    provider_a = env["provider"]
    provider_b = Provider(
        tenant_id=tenant.id,
        name="SYNTHETIC Provider B",
        active=True,
        allow_in_call=True,
    )
    db_session.add(provider_b)
    db_session.flush()

    now_utc = datetime.now(timezone.utc)
    start_utc = now_utc + timedelta(hours=6)
    booking_a = Booking(
        tenant_id=tenant.id,
        client_id=env["client"].id,
        provider_id=provider_a.id,
        service_id=env["service"].id,
        start_time=start_utc,
        end_time=start_utc + timedelta(minutes=60),
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    booking_b = Booking(
        tenant_id=tenant.id,
        client_id=env["client"].id,
        provider_id=provider_b.id,
        service_id=env["service"].id,
        start_time=start_utc + timedelta(hours=2),
        end_time=start_utc + timedelta(hours=3),
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add_all([booking_a, booking_b])
    db_session.flush()

    # 1. Tenant-wide SmsAccount(provider_id=None) scope validation succeeds for same-tenant booking
    #    with either conversation.provider_id=None or conversation.provider_id==booking.provider_id
    tenant_wide_account = SimpleNamespace(id=999, tenant_id=tenant.id, provider_id=None)
    tenant_wide_conv_unscoped = SimpleNamespace(
        id=999,
        tenant_id=tenant.id,
        provider_id=None,
        sms_account_id=999,
        client_id=env["client"].id,
    )
    tenant_wide_conv_prov_a = SimpleNamespace(
        id=998,
        tenant_id=tenant.id,
        provider_id=provider_a.id,
        sms_account_id=999,
        client_id=env["client"].id,
    )
    _validate_scope(
        tenant_id=tenant.id,
        booking=booking_a,
        conversation=tenant_wide_conv_unscoped,
        account=tenant_wide_account,
        client_tenant_id=env["client"].tenant_id,
        provider_tenant_id=provider_a.tenant_id,
        service_tenant_id=env["service"].tenant_id,
    )
    _validate_scope(
        tenant_id=tenant.id,
        booking=booking_a,
        conversation=tenant_wide_conv_prov_a,
        account=tenant_wide_account,
        client_tenant_id=env["client"].tenant_id,
        provider_tenant_id=provider_a.tenant_id,
        service_tenant_id=env["service"].tenant_id,
    )

    # Tenant-wide account paired with a conversation explicitly bound to provider_a MUST fail closed for provider_b
    with pytest.raises(ArrivalNotFoundError):
        _validate_scope(
            tenant_id=tenant.id,
            booking=booking_b,
            conversation=tenant_wide_conv_prov_a,
            account=tenant_wide_account,
            client_tenant_id=env["client"].tenant_id,
            provider_tenant_id=provider_b.tenant_id,
            service_tenant_id=env["service"].tenant_id,
        )

    cross_url_shared = _ensure_arrival_short_link_for_booking(
        db_session,
        booking=booking_b,
        account=tenant_wide_account,
        conversation=tenant_wide_conv_prov_a,
        base_url="https://example.test",
        now_utc=now_utc,
    )
    assert cross_url_shared is None

    # 2. Persisted provider-scoped SmsAccount: succeeds for own provider, fails closed for another provider
    prov_a_account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider_a.id,
        transport_type="simulator",
        display_name="SYNTHETIC Provider A Only",
        sender_address="+61411000202",
        is_enabled=True,
    )
    db_session.add(prov_a_account)
    db_session.flush()

    prov_a_conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider_a.id,
        sms_account_id=prov_a_account.id,
        customer_address="+61411000199",
        client_id=env["client"].id,
        state="auto-reply",
        is_blocked=False,
    )
    db_session.add(prov_a_conv)
    db_session.commit()

    # Same provider -> mints /a/{code} short link
    own_url = _ensure_arrival_short_link_for_booking(
        db_session,
        booking=booking_a,
        account=prov_a_account,
        conversation=prov_a_conv,
        base_url="https://example.test",
        now_utc=now_utc,
    )
    assert own_url is not None and "/a/" in own_url

    # Cross-provider -> fails closed (returns None and create_arrival_session raises ArrivalNotFoundError)
    cross_url = _ensure_arrival_short_link_for_booking(
        db_session,
        booking=booking_b,
        account=prov_a_account,
        conversation=prov_a_conv,
        base_url="https://example.test",
        now_utc=now_utc,
    )
    assert cross_url is None

    with pytest.raises(ArrivalNotFoundError):
        create_arrival_session(
            db_session,
            tenant_id=tenant.id,
            booking_id=booking_b.id,
            conversation_id=prov_a_conv.id,
        )


def test_public_arrival_reschedule_sms_formatted_in_hobart_timezone(
    client: TestClient, db_session: Session
):
    """POST /api/public/arrival/reschedule must format the confirmation SMS in Tenant.timezone (Hobart), not UTC."""
    env = _seed_hobart_tenant(db_session, "b1-pub-resched-sms")
    tenant = env["tenant"]
    provider = env["provider"]
    hobart_tz = ZoneInfo("Australia/Hobart")

    # Schedule booking 2 hours from now and reschedule to 4 hours from now
    now_utc = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    orig_start_utc = now_utc + timedelta(hours=2)
    orig_end_utc = orig_start_utc + timedelta(minutes=60)
    new_start_utc = now_utc + timedelta(hours=4)

    # Ensure working hours cover today and tomorrow in Hobart
    local_today = now_utc.astimezone(hobart_tz).date()
    for offset in (-1, 0, 1):
        wd_date = local_today + timedelta(days=offset)
        db_session.add(
            ProviderWorkDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                weekday=wd_date.weekday(),
                start_time="00:00",
                end_time="23:59",
                is_working=True,
            )
        )

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name="SYNTHETIC Hobart Line",
        sender_address="+61411000301",
        is_enabled=True,
    )
    db_session.add(account)
    db_session.flush()

    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address=env["client"].phone,
        client_id=env["client"].id,
        state="auto-reply",
        is_blocked=False,
    )
    db_session.add(conv)
    db_session.flush()

    booking = Booking(
        tenant_id=tenant.id,
        client_id=env["client"].id,
        provider_id=provider.id,
        service_id=env["service"].id,
        start_time=orig_start_utc,
        end_time=orig_end_utc,
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add(booking)
    db_session.flush()
    slot_allocation_service.create_allocations_for_booking(
        db_session, booking=booking, buffer_before=0, buffer_after=0
    )
    db_session.flush()

    invitation = create_arrival_session(
        db_session,
        tenant_id=tenant.id,
        booking_id=booking.id,
        conversation_id=conv.id,
    )
    raw_token = invitation.token
    db_session.commit()

    resp = client.post(
        "/api/public/arrival/reschedule",
        json={"new_start": new_start_utc.isoformat()},
        headers={"X-Arrival-Token": raw_token},
    )
    assert resp.status_code == 200, resp.text

    outbound = (
        db_session.query(SmsMessage)
        .filter_by(tenant_id=tenant.id, conversation_id=conv.id, direction="outbound")
        .order_by(SmsMessage.id.desc())
        .first()
    )
    assert outbound is not None
    expected_local = new_start_utc.astimezone(hobart_tz)
    expected_clock = f"{expected_local.hour % 12 or 12}:{expected_local.minute:02d} {'AM' if expected_local.hour < 12 else 'PM'}"
    assert expected_clock in outbound.body
    assert "UTC" not in outbound.body
