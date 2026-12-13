"""Comprehensive Port 2B Arrivals v2 test suite (windows, quick replies, room-details,
voice guard, end-warning, collision deferral, SMS tunnel, WebRTC call sessions,
public media DB allowlist, and zero-login self-reschedule/cancel).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import io
import uuid

from PIL import Image
import pytest

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.booking import Booking
from app.models.client import Client
from app.models.outbox import OutboxEvent
from app.models.provider import Provider
from app.models.schedule import ProviderWorkDay
from app.models.service import Service
from app.models.short_link import ShortLink
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import (
    SmsArrivalCallSession,
    SmsArrivalMessage,
    SmsArrivalSession,
)
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.tenant import Tenant
from app.models.user import User
from app.services.sms.arrival_service import (
    create_arrival_session,
    handle_inbound_sms_arrival_tunnel,
    process_arrival_lifecycle_tick,
)
from app.services.sms.operational_settings_service import (
    get_or_create_operational_settings,
    save_parking_image,
    save_quick_reply_image,
)
from app.services.sms.operations_service import validate_and_save_mms_image
from app.services.sms.short_link_service import create_arrival_short_link


def _staff_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token(
            {"sub": str(user.id), "role": user.role, "tenant_id": tenant.id}
        ),
    }


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=(40, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.fixture
def port2b_fixture(db_session):
    now = datetime.now(timezone.utc)
    suffix = uuid.uuid4().hex[:6]
    tenant = Tenant(
        name=f"SYNTHETIC Port2B Studio {suffix}",
        subdomain=f"p2b-{suffix}",
        status="active",
    )
    db_session.add(tenant)
    db_session.flush()

    admin = User(
        tenant_id=tenant.id,
        login=f"p2b-admin-{suffix}",
        password_hash="synthetic-not-a-credential",
        role="admin",
        is_active=True,
    )
    provider = Provider(tenant_id=tenant.id, name="SYNTHETIC Sole Operator", active=True)
    service = Service(
        tenant_id=tenant.id,
        name="SYNTHETIC 60m Session",
        duration=60,
        price=200.0,
        active=True,
    )
    client1 = Client(
        tenant_id=tenant.id,
        name="SYNTHETIC Guest One",
        phone="+61400111001",
        active=True,
    )
    client2 = Client(
        tenant_id=tenant.id,
        name="SYNTHETIC Guest Two",
        phone="+61400111002",
        active=True,
    )
    db_session.add_all([admin, provider, service, client1, client2])
    db_session.flush()

    # Workdays for every day of week so slot availability works on any test day
    for dow in range(7):
        db_session.add(
            ProviderWorkDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                weekday=dow,
                start_time="08:00",
                end_time="20:00",
                is_working=True,
            )
        )

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name="SYNTHETIC Line",
        sender_address="+61400999000",
        is_enabled=True,
    )
    db_session.add(account)
    db_session.flush()

    conv1 = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        client_id=client1.id,
        customer_address="+61400111001",
        state="auto-reply",
    )
    conv2 = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        client_id=client2.id,
        customer_address="+61400111002",
        state="auto-reply",
    )
    db_session.add_all([conv1, conv2])
    db_session.flush()

    booking1 = Booking(
        tenant_id=tenant.id,
        client_id=client1.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=now + timedelta(minutes=10),
        end_time=now + timedelta(minutes=70),
        status=BookingStatus.CONFIRMED,
        idempotency_key=f"p2b-b1-{suffix}",
    )
    booking2 = Booking(
        tenant_id=tenant.id,
        client_id=client2.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=now + timedelta(minutes=15),
        end_time=now + timedelta(minutes=75),
        status=BookingStatus.CONFIRMED,
        idempotency_key=f"p2b-b2-{suffix}",
    )
    db_session.add_all([booking1, booking2])
    db_session.flush()

    inv1 = create_arrival_session(
        db_session,
        tenant_id=tenant.id,
        conversation_id=conv1.id,
        booking_id=booking1.id,
        now=now,
    )
    sl1 = create_arrival_short_link(
        db_session,
        tenant_id=tenant.id,
        arrival_session_id=inv1.session.id,
        raw_token=inv1.token,
        commit=False,
        now=now,
    )
    inv2 = create_arrival_session(
        db_session,
        tenant_id=tenant.id,
        conversation_id=conv2.id,
        booking_id=booking2.id,
        now=now,
    )
    db_session.commit()

    return {
        "now": now,
        "tenant": tenant,
        "admin": admin,
        "provider": provider,
        "service": service,
        "account": account,
        "client1": client1,
        "client2": client2,
        "conv1": conv1,
        "conv2": conv2,
        "booking1": booking1,
        "booking2": booking2,
        "inv1": inv1,
        "sl1": sl1,
        "inv2": inv2,
    }


def test_checkin_window_enforced_too_early_and_in_window(client, db_session, port2b_fixture):
    # Push booking1 to 2 hours in the future (outside default 30m window)
    booking1 = port2b_fixture["booking1"]
    inv1 = port2b_fixture["inv1"]
    booking1.start_time = port2b_fixture["now"] + timedelta(hours=2)
    booking1.end_time = port2b_fixture["now"] + timedelta(hours=3)
    db_session.commit()

    session_resp = client.get(
        "/api/public/arrival/session",
        headers={"X-Arrival-Token": inv1.token},
    )
    assert session_resp.status_code == 200
    body = session_resp.json()
    assert body["window_open"] is False
    assert body["window_reason"] == "too_early"
    assert body["can_check_in"] is False
    assert body["can_chat"] is False
    assert body["can_call"] is False

    too_early = client.post(
        "/api/public/arrival/arrive",
        headers={"X-Arrival-Token": inv1.token},
    )
    assert too_early.status_code == 409

    # Move inside window
    booking1.start_time = port2b_fixture["now"] + timedelta(minutes=10)
    booking1.end_time = port2b_fixture["now"] + timedelta(minutes=70)
    db_session.commit()

    ok = client.post(
        "/api/public/arrival/arrive",
        headers={"X-Arrival-Token": inv1.token},
    )
    assert ok.status_code == 200
    assert ok.json()["status"] == "arrived"


def test_quick_replies_room_details_voice_guard_end_warning_and_fail_closed_sms(
    client, db_session, port2b_fixture
):
    tenant = port2b_fixture["tenant"]
    admin = port2b_fixture["admin"]
    inv1 = port2b_fixture["inv1"]
    headers = _staff_headers(tenant, admin)

    # Check in guest 1
    assert (
        client.post(
            "/api/public/arrival/arrive", headers={"X-Arrival-Token": inv1.token}
        ).status_code
        == 200
    )

    # Slot 0 ("5min") schedules 6-minute follow-up alarm
    slot0 = client.post(
        f"/api/admin/sms/arrivals/{inv1.session.id}/messages",
        headers=headers,
        json={"quick_reply_slot": 0},
    )
    assert slot0.status_code == 201
    assert slot0.json()["sms_dispatched"] is True
    assert slot0.json()["room_details_triggered"] is False
    db_session.refresh(inv1.session)
    assert inv1.session.followup_reason == "five_min_followup"
    assert inv1.session.followup_alert_at is not None

    # Upload photo to Slot 3 ("Room details") and send Slot 3
    save_quick_reply_image(db_session, tenant.id, 3, _make_png_bytes())
    db_session.commit()

    slot3 = client.post(
        f"/api/admin/sms/arrivals/{inv1.session.id}/messages",
        headers=headers,
        json={"quick_reply_slot": 3},
    )
    assert slot3.status_code == 201
    s3_body = slot3.json()
    assert s3_body["room_details_triggered"] is True
    assert s3_body["voice_guard_until"] is not None
    assert s3_body["booking_end_alarm_at"] is not None
    assert s3_body["message"]["media_url"].startswith("/api/public/arrival/media/")

    # Live mobile app-config reflects voiceGuardActive=True
    app_cfg = client.get("/api/mobile/app-config", headers=headers)
    assert app_cfg.status_code == 200
    assert app_cfg.json()["voiceGuardActive"] is True
    assert app_cfg.json()["voiceGuardUntil"] is not None

    # Trigger booking-end warning via lifecycle tick
    db_session.refresh(inv1.session)
    future_end_warn = inv1.session.booking_end_alarm_at + timedelta(seconds=5)
    tick = asyncio.run(process_arrival_lifecycle_tick(db_session, now=future_end_warn))
    assert tick["end_warnings"] == 1
    db_session.refresh(inv1.session)
    assert inv1.session.booking_end_alarm_active is True

    # Ack end warning via mobile endpoint
    ack_end = client.post(
        f"/api/mobile/arrivals/{inv1.session.id}/ack-end-warning",
        headers=headers,
    )
    assert ack_end.status_code == 200
    assert ack_end.json()["status"] == "acknowledged"
    db_session.refresh(inv1.session)
    assert inv1.session.booking_end_alarm_active is False

    # Fail-closed when SMS account is disabled
    port2b_fixture["account"].is_enabled = False
    db_session.commit()
    failed = client.post(
        f"/api/admin/sms/arrivals/{inv1.session.id}/messages",
        headers=headers,
        json={"body": "Should fail closed"},
    )
    assert failed.status_code == 503


def test_in_room_collision_deferral_busy_wait_and_close_promotion(
    client, db_session, port2b_fixture
):
    tenant = port2b_fixture["tenant"]
    admin = port2b_fixture["admin"]
    inv1 = port2b_fixture["inv1"]
    inv2 = port2b_fixture["inv2"]
    headers = _staff_headers(tenant, admin)

    # Guest 1 arrives and receives Room Details (now in-room)
    assert (
        client.post(
            "/api/public/arrival/arrive", headers={"X-Arrival-Token": inv1.token}
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/api/admin/sms/arrivals/{inv1.session.id}/messages",
            headers=headers,
            json={"quick_reply_slot": 3},
        ).status_code
        == 201
    )

    # Guest 2 arrives while Guest 1 is in-room -> deferred!
    g2_arrive = client.post(
        "/api/public/arrival/arrive", headers={"X-Arrival-Token": inv2.token}
    )
    assert g2_arrive.status_code == 200
    assert g2_arrive.json()["deferred"] is True
    db_session.refresh(inv2.session)
    assert inv2.session.deferred_loud_alert_at is not None
    assert inv2.session.deferred_wait_msg_due_at is not None

    # Lifecycle tick after 95s sends busy-wait SMS to Guest 2
    tick = asyncio.run(
        process_arrival_lifecycle_tick(
            db_session,
            now=inv2.session.deferred_wait_msg_due_at + timedelta(seconds=5),
        )
    )
    assert tick["busy_wait_sent"] == 1
    db_session.refresh(inv2.session)
    assert inv2.session.deferred_wait_msg_due_at is None

    # Closing Guest 1's session immediately promotes Guest 2's deferred loud alarm
    close_resp = client.post(
        f"/api/admin/sms/arrivals/{inv1.session.id}/close",
        headers=headers,
    )
    assert close_resp.status_code == 200
    assert close_resp.json()["status"] == "closed"

    db_session.refresh(inv1.session)
    db_session.refresh(inv2.session)
    assert inv1.session.status == "closed"
    assert inv2.session.deferred_loud_alert_at is None
    assert inv2.session.next_alert_at is not None

    # Guest 1's ShortLink was revoked on close
    sl1 = db_session.query(ShortLink).filter(ShortLink.id == port2b_fixture["sl1"].id).one()
    assert sl1.revoked_at is not None


def test_inbound_sms_arrival_tunnel_checks_in_and_mirrors(db_session, port2b_fixture):
    conv1 = port2b_fixture["conv1"]
    inv1 = port2b_fixture["inv1"]

    result = handle_inbound_sms_arrival_tunnel(
        db_session,
        conversation=conv1,
        inbound_body="Hey I have arrived outside!",
        now=port2b_fixture["now"],
    )
    assert result is not None
    assert result["checked_in"] is True
    assert result["mirrored"] is True

    db_session.refresh(inv1.session)
    assert inv1.session.arrived_at is not None
    assert inv1.session.status == "arrived"

    msgs = (
        db_session.query(SmsArrivalMessage)
        .filter(SmsArrivalMessage.arrival_session_id == inv1.session.id)
        .all()
    )
    assert len(msgs) == 1
    assert msgs[0].sender_type == "customer"
    assert "arrived" in msgs[0].body


def test_stateful_webrtc_call_wake_sms_and_ringing_timeout(
    client, db_session, port2b_fixture
):
    tenant = port2b_fixture["tenant"]
    admin = port2b_fixture["admin"]
    inv1 = port2b_fixture["inv1"]
    headers = _staff_headers(tenant, admin)

    # Staff initiates call -> creates SmsArrivalCallSession + enqueues /c/{code} wake SMS
    offer_resp = client.post(
        f"/api/admin/sms/arrivals/{inv1.session.id}/call/offer",
        headers=headers,
        json={"offer_sdp": '{"type":"offer","sdp":"v=0..."}'},
    )
    assert offer_resp.status_code == 201
    call_data = offer_resp.json()
    assert call_data["caller"] == "staff"
    assert call_data["status"] == "ringing"
    assert call_data["sms_wake_sent"] is True
    assert len(call_data["ice_servers"]) >= 1

    wake_sms = (
        db_session.query(SmsMessage)
        .filter(SmsMessage.conversation_id == port2b_fixture["conv1"].id)
        .order_by(SmsMessage.id.desc())
        .first()
    )
    assert wake_sms is not None
    assert f"/c/{port2b_fixture['sl1'].code}" in wake_sms.body

    # Customer answers + adds ICE candidate
    call_id = call_data["id"]
    ans = client.post(
        f"/api/public/arrival/call/{call_id}/answer",
        headers={"X-Arrival-Token": inv1.token},
        json={"answer_sdp": '{"type":"answer","sdp":"v=0..."}'},
    )
    assert ans.status_code == 200
    assert ans.json()["status"] == "connected"

    cand = client.post(
        f"/api/public/arrival/call/{call_id}/candidate",
        headers={"X-Arrival-Token": inv1.token},
        json={"candidate": {"candidate": "candidate:1 1 UDP 123 1.2.3.4 5000 typ host"}},
    )
    assert cand.status_code == 200
    assert len(cand.json()["client_candidates"]) == 1

    # End call
    ended = client.post(
        f"/api/admin/sms/arrivals/{inv1.session.id}/call/{call_id}/end",
        headers=headers,
    )
    assert ended.status_code == 200
    assert ended.json()["status"] == "ended"

    # New ringing call expires to missed after 60s via lifecycle tick
    ring2 = client.post(
        f"/api/admin/sms/arrivals/{inv1.session.id}/call/offer",
        headers=headers,
        json={"offer_sdp": '{"type":"offer","sdp":"v=0-ring2"}'},
    )
    assert ring2.status_code == 201
    ring2_id = ring2.json()["id"]
    tick = asyncio.run(
        process_arrival_lifecycle_tick(
            db_session,
            now=datetime.now(timezone.utc) + timedelta(seconds=75),
        )
    )
    assert tick["calls_missed"] == 1
    refreshed_call = (
        db_session.query(SmsArrivalCallSession)
        .filter(SmsArrivalCallSession.id == ring2_id)
        .one()
    )
    assert refreshed_call.status == "missed"


def test_public_arrival_media_strict_db_allowlist(client, db_session, port2b_fixture):
    tenant = port2b_fixture["tenant"]

    # Save an allowlisted parking image
    save_parking_image(db_session, tenant.id, _make_png_bytes())
    db_session.commit()
    cfg = get_or_create_operational_settings(db_session, tenant.id)
    allowed_name = cfg.arrival_parking_image_rel_path
    assert allowed_name

    # Save an unreferenced file on disk (NOT in any arrival DB allowlist)
    unlisted = validate_and_save_mms_image(_make_png_bytes())
    unlisted_name = unlisted["media_rel_path"]

    ok = client.get(f"/api/public/arrival/media/{allowed_name}")
    assert ok.status_code == 200
    assert ok.headers["cache-control"] == "no-store"
    assert ok.headers["x-content-type-options"] == "nosniff"

    blocked_unlisted = client.get(f"/api/public/arrival/media/{unlisted_name}")
    assert blocked_unlisted.status_code == 404

    blocked_traversal = client.get("/api/public/arrival/media/..%2F..%2Fetc%2Fpasswd")
    assert blocked_traversal.status_code == 404


def test_public_zero_login_reschedule_limit_and_cancel(
    client, db_session, port2b_fixture
):
    booking1 = port2b_fixture["booking1"]
    inv1 = port2b_fixture["inv1"]

    # Push booking1 to tomorrow so manage cutoff is satisfied
    tomorrow_base = (port2b_fixture["now"] + timedelta(days=1)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    booking1.start_time = tomorrow_base
    booking1.end_time = tomorrow_base + timedelta(hours=1)
    db_session.commit()

    # Fetch available slots for tomorrow
    date_str = tomorrow_base.strftime("%Y-%m-%d")
    slots_resp = client.get(
        f"/api/public/arrival/slots?date={date_str}",
        headers={"X-Arrival-Token": inv1.token},
    )
    assert slots_resp.status_code == 200
    assert slots_resp.json()["service_duration_minutes"] == 60
    assert len(slots_resp.json()["slots"]) > 0

    # Reschedule once (succeeds with actor_user_id=None)
    new_start = (tomorrow_base + timedelta(hours=3)).isoformat()
    resched1 = client.post(
        "/api/public/arrival/reschedule",
        headers={"X-Arrival-Token": inv1.token},
        json={"new_start": new_start},
    )
    assert resched1.status_code == 200
    assert resched1.json()["reschedule_count"] == 1

    # Second reschedule blocked (1-reschedule limit)
    new_start2 = (tomorrow_base + timedelta(hours=4)).isoformat()
    resched2 = client.post(
        "/api/public/arrival/reschedule",
        headers={"X-Arrival-Token": inv1.token},
        json={"new_start": new_start2},
    )
    assert resched2.status_code == 409

    # Zero-login Cancel
    cancel_resp = client.post(
        "/api/public/arrival/cancel",
        headers={"X-Arrival-Token": inv1.token},
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "cancelled"

    db_session.expire_all()
    refreshed_booking = (
        db_session.query(Booking).filter(Booking.id == booking1.id).one()
    )
    assert refreshed_booking.status == BookingStatus.CANCELLED

    refreshed_session = (
        db_session.query(SmsArrivalSession)
        .filter(SmsArrivalSession.id == inv1.session.id)
        .one()
    )
    assert refreshed_session.status == "closed"

    cancelled_outbox = (
        db_session.query(OutboxEvent)
        .filter(
            OutboxEvent.tenant_id == booking1.tenant_id,
            OutboxEvent.type == "booking.cancelled",
        )
        .first()
    )
    assert cancelled_outbox is not None


def test_public_arrival_per_route_rate_limit_enforced_at_60_per_minute(
    client, port2b_fixture
):
    from app.core.rate_limiter import limiter

    inv1 = port2b_fixture["inv1"]
    limiter._storage.reset()
    try:
        # Must permit > 10 requests (does not trip global 10/minute default)
        for idx in range(60):
            resp = client.get(
                "/api/public/arrival/session",
                headers={"X-Arrival-Token": inv1.token},
            )
            assert resp.status_code == 200, f"Unexpected status at request #{idx + 1}: {resp.status_code}"

        # Request #61 must be rate-limited with HTTP 429
        over = client.get(
            "/api/public/arrival/session",
            headers={"X-Arrival-Token": inv1.token},
        )
        assert over.status_code == 429
    finally:
        limiter._storage.reset()
