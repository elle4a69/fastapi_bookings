"""Comprehensive regression tests for Batch D2 Backend Parity & Dec 16 Updates."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import io
import json
import uuid
from unittest.mock import patch

from PIL import Image
import pytest

from app.core.config import settings
from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.booking import Booking
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.bulk_sms import BulkSmsCampaign, BulkSmsRecipient, SmsOptOut
from app.models.client import Client
from app.models.notification import ReminderRule
from app.models.provider import Provider
from app.models.service import Service
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalMessage, SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsConversationEvent, SmsOutboundJob
from app.models.sms_receipt import SmsDeliveryReceipt
from app.models.tenant import Tenant
from app.models.user import User
from app.services import slot_allocation_service
from app.services.sms.arrival_service import (
    compute_arrival_state,
    create_arrival_session,
)
from app.services.sms.bulk_campaign_service import (
    _compute_jittered_interval_seconds,
    create_manual_opt_out,
    handle_inbound_opt_out_keyword,
    is_bulk_sms_opt_out_message,
    process_bulk_sms_campaigns,
)
from app.services.sms.operations_service import get_mms_media_dir


def _auth_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token(
            {"sub": str(user.id), "role": user.role, "tenant_id": tenant.id}
        ),
    }


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (24, 24), color=(30, 140, 220)).save(buf, format="PNG")
    return buf.getvalue()


def _seed_tenant_bundle(db_session, suffix: str = ""):
    uid = suffix or uuid.uuid4().hex[:6]
    tenant = Tenant(
        name=f"BatchD2 Salon {uid}",
        subdomain=f"batchd2-{uid}",
        timezone="Australia/Hobart",
    )
    db_session.add(tenant)
    db_session.flush()

    admin = User(
        tenant_id=tenant.id,
        login=f"admin-{uid}",
        email=f"admin-{uid}@example.test",
        password_hash="x",
        role="admin",
        is_active=True,
    )
    db_session.add(admin)

    provider = Provider(
        tenant_id=tenant.id,
        name=f"Provider {uid}",
        email=f"prov-{uid}@example.test",
        active=True,
    )
    db_session.add(provider)
    db_session.flush()

    provider_user = User(
        tenant_id=tenant.id,
        login=f"prov-{uid}",
        email=f"provuser-{uid}@example.test",
        password_hash="x",
        role="provider",
        provider_id=provider.id,
        is_active=True,
    )
    db_session.add(provider_user)

    service = Service(
        tenant_id=tenant.id,
        name="Standard Session",
        duration=60,
        price=200,
        active=True,
    )
    db_session.add(service)

    client = Client(
        tenant_id=tenant.id,
        name="Alex Guest",
        phone="+61411000111",
        email=f"alex-{uid}@example.test",
    )
    db_session.add(client)

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        display_name="Primary Line",
        public_id=f"line-{uid}",
        transport_type="simulator",
        sender_address="+61400000100",
        is_enabled=True,
    )
    db_session.add(account)
    db_session.flush()

    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        client_id=client.id,
        customer_address="+61411000111",
        state="auto-reply",
    )
    db_session.add(conv)
    db_session.commit()
    return {
        "tenant": tenant,
        "admin": admin,
        "provider_user": provider_user,
        "provider": provider,
        "service": service,
        "client": client,
        "account": account,
        "conv": conv,
    }


# ---------------------------------------------------------------------------
# Item 2: P1-5 Inbox UX (body search, opted-out flag, contact rename, delete)
# ---------------------------------------------------------------------------


def test_inbox_body_search_opted_out_rename_and_single_delete(client, db_session):
    b = _seed_tenant_bundle(db_session, "inbox1")
    headers = _auth_headers(b["tenant"], b["admin"])

    m1 = SmsMessage(
        tenant_id=b["tenant"].id,
        provider_id=b["provider"].id,
        sms_account_id=b["account"].id,
        conversation_id=b["conv"].id,
        direction="inbound",
        author_type="customer",
        body="Do you have Tuesday afternoon availability for deep tissue?",
        status="received",
        occurred_at=datetime.now(timezone.utc) - timedelta(minutes=10),
    )
    m2 = SmsMessage(
        tenant_id=b["tenant"].id,
        provider_id=b["provider"].id,
        sms_account_id=b["account"].id,
        conversation_id=b["conv"].id,
        direction="outbound",
        author_type="staff",
        body="Yes, deep tissue is open at 3pm.",
        status="sent",
        occurred_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    db_session.add_all([m1, m2])
    db_session.flush()

    # Add delivery receipt & completed outbound job to ensure single-message delete cleans FKs
    db_session.add(
        SmsDeliveryReceipt(
            message_id=m2.id,
            status="delivered",
            raw_payload="{}",
        )
    )
    db_session.add(
        SmsOutboundJob(
            tenant_id=b["tenant"].id,
            sms_account_id=b["account"].id,
            message_id=m2.id,
            status="SENT",
        )
    )
    # Mark opted out for this account
    db_session.add(
        SmsOptOut(
            tenant_id=b["tenant"].id,
            sms_account_id=b["account"].id,
            phone_e164="61411000111",
            opted_out=True,
            source="inbound_stop",
        )
    )
    db_session.commit()

    # Historical message-body search should match once without duplicates & show is_opted_out=True
    resp = client.get(
        "/api/admin/sms/conversations",
        params={"search": "deep tissue"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert len(rows) == 1
    assert rows[0]["id"] == b["conv"].id
    assert rows[0]["is_opted_out"] is True

    # Inline contact rename
    rename_resp = client.patch(
        f"/api/admin/sms/conversations/{b['conv'].id}/contact",
        json={"name": "Alex Updated"},
        headers=headers,
    )
    assert rename_resp.status_code == 200, rename_resp.text
    assert rename_resp.json()["client_name"] == "Alex Updated"
    db_session.refresh(b["client"])
    assert b["client"].name == "Alex Updated"

    # Single-message delete cleans up delivery receipt + outbound job and records audit event
    del_resp = client.delete(
        f"/api/admin/sms/conversations/{b['conv'].id}/messages/{m2.id}",
        headers=headers,
    )
    assert del_resp.status_code == 200, del_resp.text
    assert del_resp.json()["deleted_message_id"] == m2.id
    assert db_session.query(SmsMessage).filter(SmsMessage.id == m2.id).first() is None
    assert (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == b["conv"].id,
            SmsConversationEvent.type == "message_deleted",
        )
        .first()
        is not None
    )

    # Active PROCESSING outbound job blocks deletion with 409
    m3 = SmsMessage(
        tenant_id=b["tenant"].id,
        provider_id=b["provider"].id,
        sms_account_id=b["account"].id,
        conversation_id=b["conv"].id,
        direction="outbound",
        author_type="staff",
        body="In-flight message",
        status="queued",
        occurred_at=datetime.now(timezone.utc),
    )
    db_session.add(m3)
    db_session.flush()
    db_session.add(
        SmsOutboundJob(
            tenant_id=b["tenant"].id,
            sms_account_id=b["account"].id,
            message_id=m3.id,
            status="PROCESSING",
        )
    )
    db_session.commit()

    blocked_del = client.delete(
        f"/api/admin/sms/conversations/{b['conv'].id}/messages/{m3.id}",
        headers=headers,
    )
    assert blocked_del.status_code == 409


# ---------------------------------------------------------------------------
# Item 3: P1-6 + Bulk SMS (phrases, completion, jitter, audience, CSV export)
# ---------------------------------------------------------------------------


def test_bulk_sms_opt_out_phrases_and_auto_complete_campaign(db_session):
    assert is_bulk_sms_opt_out_message("Please stop texting me!") is True
    assert is_bulk_sms_opt_out_message("Can you take me off your list") is True
    assert is_bulk_sms_opt_out_message("opt me out please") is True
    assert is_bulk_sms_opt_out_message("do not disturb") is True
    # Bare cancel / booking cancel must NEVER trigger bulk SMS opt-out
    assert is_bulk_sms_opt_out_message("cancel") is False
    assert is_bulk_sms_opt_out_message("Please cancel my booking tomorrow") is False

    b = _seed_tenant_bundle(db_session, "bulk1")
    campaign = BulkSmsCampaign(
        tenant_id=b["tenant"].id,
        sms_account_id=b["account"].id,
        name="Promo Blast",
        body_template="Hello {name}",
        status="running",
        rate_per_minute=2,
        total_recipients=1,
    )
    db_session.add(campaign)
    db_session.flush()
    recip = BulkSmsRecipient(
        tenant_id=b["tenant"].id,
        campaign_id=campaign.id,
        phone_e164="61411000111",
        rendered_body="Hello Alex",
        status="pending",
    )
    db_session.add(recip)
    db_session.commit()

    # Natural-language opt-out should skip pending recipient and auto-complete running campaign
    handled = handle_inbound_opt_out_keyword(
        db_session,
        tenant_id=b["tenant"].id,
        account=b["account"],
        conversation=b["conv"],
        inbound_body="Please stop texting this number",
    )
    assert handled is not None
    assert handled.get("action") == "stop"
    db_session.refresh(recip)
    db_session.refresh(campaign)
    assert recip.status == "skipped_opt_out"
    assert campaign.status == "completed"
    assert campaign.completed_at is not None


def test_bulk_sms_jitter_and_audience_preview_and_csv_export(client, db_session):
    for _ in range(25):
        interval = _compute_jittered_interval_seconds(2)  # base 30s, ±3s
        assert 27.0 <= interval <= 33.0
    for _ in range(25):
        fast = _compute_jittered_interval_seconds(60)  # base 1s, max_jitter 0.45s, clamped >= 1.0
        assert fast >= 1.0

    b = _seed_tenant_bundle(db_session, "bulk2")
    headers = _auth_headers(b["tenant"], b["admin"])

    msg = SmsMessage(
        tenant_id=b["tenant"].id,
        provider_id=b["provider"].id,
        sms_account_id=b["account"].id,
        conversation_id=b["conv"].id,
        direction="inbound",
        author_type="customer",
        body="=HYPERLINK(\"http://evil.test\",\"click\") winter special inquiry",
        status="received",
        occurred_at=datetime.now(timezone.utc),
    )
    db_session.add(msg)
    db_session.commit()

    # Audience preview matches keyword
    prev_resp = client.get(
        "/api/admin/bulk-sms/audience-preview",
        params={"keyword": "winter special"},
        headers=headers,
    )
    assert prev_resp.status_code == 200, prev_resp.text
    items = prev_resp.json()
    assert len(items) == 1
    assert items[0]["phone_e164"] == "61411000111"

    # Manual opt-out excludes from audience-preview when exclude_opted_out=True
    create_manual_opt_out(
        db_session,
        tenant_id=b["tenant"].id,
        sms_account_id=b["account"].id,
        phone="+61411000111",
    )
    db_session.commit()
    prev_after = client.get(
        "/api/admin/bulk-sms/audience-preview",
        params={"keyword": "winter special", "exclude_opted_out": "true"},
        headers=headers,
    )
    assert prev_after.status_code == 200
    assert prev_after.json() == []

    # CSV export neutralizes leading formula character '='
    csv_resp = client.get(
        "/api/admin/bulk-sms/messages/export.csv",
        params={"keyword": "winter special"},
        headers=headers,
    )
    assert csv_resp.status_code == 200, csv_resp.text
    assert "text/csv" in csv_resp.headers["content-type"]
    assert "'=HYPERLINK" in csv_resp.text


# ---------------------------------------------------------------------------
# Item 4: P1-11 + Arrivals (confirmed_arrived & ad-hoc MMS photo upload)
# ---------------------------------------------------------------------------


def test_arrival_confirmed_arrived_and_mms_upload(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setenv("MMS_MEDIA_DIR", str(tmp_path))
    b = _seed_tenant_bundle(db_session, "arr1")
    headers = _auth_headers(b["tenant"], b["admin"])

    start = datetime.now(timezone.utc) + timedelta(minutes=10)
    booking = Booking(
        tenant_id=b["tenant"].id,
        client_id=b["client"].id,
        provider_id=b["provider"].id,
        service_id=b["service"].id,
        start_time=start,
        end_time=start + timedelta(minutes=60),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking)
    db_session.commit()

    created = create_arrival_session(
        db_session,
        tenant_id=b["tenant"].id,
        booking_id=booking.id,
        conversation_id=b["conv"].id,
    )
    session = created.session
    session.arrived_at = datetime.now(timezone.utc)
    db_session.commit()

    # Before any customer message: state is STILL "arrived", confirmed_arrived is False
    assert compute_arrival_state(session, booking) == "arrived"
    list_resp = client.get("/api/admin/sms/arrivals", headers=headers)
    assert list_resp.status_code == 200
    assert list_resp.json()[0]["state"] == "arrived"
    assert list_resp.json()[0]["confirmed_arrived"] is False

    detail_resp = client.get(f"/api/admin/sms/arrivals/{session.id}", headers=headers)
    assert detail_resp.status_code == 200
    assert detail_resp.json()["confirmed_arrived"] is False

    # Add a customer arrival message -> confirmed_arrived becomes True
    db_session.add(
        SmsArrivalMessage(
            arrival_session_id=session.id,
            tenant_id=b["tenant"].id,
            sender_type="customer",
            body="I am outside the lobby now",
        )
    )
    db_session.commit()

    list_resp2 = client.get("/api/admin/sms/arrivals", headers=headers)
    assert list_resp2.status_code == 200
    assert list_resp2.json()[0]["confirmed_arrived"] is True

    detail_resp2 = client.get(f"/api/admin/sms/arrivals/{session.id}", headers=headers)
    assert detail_resp2.status_code == 200
    assert detail_resp2.json()["confirmed_arrived"] is True

    # Missing/cross-tenant arrival rejects with 404 BEFORE writing any file to disk
    png_bytes = _make_png_bytes()
    before_files = set(get_mms_media_dir().iterdir())
    missing_resp = client.post(
        "/api/admin/sms/arrivals/999999/messages/mms",
        files={"image": ("photo.png", png_bytes, "image/png")},
        data={"body": ""},
        headers=headers,
    )
    assert missing_resp.status_code == 404
    assert set(get_mms_media_dir().iterdir()) == before_files

    # Invalid image bytes -> 422
    bad_resp = client.post(
        f"/api/admin/sms/arrivals/{session.id}/messages/mms",
        files={"image": ("bad.txt", b"not-a-valid-image-file-bytes", "text/plain")},
        data={"body": ""},
        headers=headers,
    )
    assert bad_resp.status_code == 422

    # Valid MMS photo with empty body -> defaults to "[MMS Photo]" and enqueues attachment
    ok_resp = client.post(
        f"/api/admin/sms/arrivals/{session.id}/messages/mms",
        files={"image": ("room.png", png_bytes, "image/png")},
        data={"body": ""},
        headers=headers,
    )
    assert ok_resp.status_code == 201, ok_resp.text
    payload = ok_resp.json()
    assert payload["message"]["body"] == "[MMS Photo]"
    assert payload["message"]["media_rel_path"]
    assert payload["sms_dispatched"] is True

    outbound_msg = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == b["conv"].id,
            SmsMessage.direction == "outbound",
        )
        .order_by(SmsMessage.id.desc())
        .first()
    )
    assert outbound_msg is not None
    attachments = (outbound_msg.ai_metadata or {}).get("attachments") or []
    assert len(attachments) == 1
    assert attachments[0]["media_rel_path"] == payload["message"]["media_rel_path"]
    assert attachments[0]["content_type"] == "image/png"

    # Closed arrival session rejects MMS upload with 400 BEFORE writing to disk
    session.status = "closed"
    session.closed_at = datetime.now(timezone.utc)
    db_session.commit()
    files_before_closed = set(get_mms_media_dir().iterdir())
    closed_resp = client.post(
        f"/api/admin/sms/arrivals/{session.id}/messages/mms",
        files={"image": ("room2.png", png_bytes, "image/png")},
        data={"body": "too late"},
        headers=headers,
    )
    assert closed_resp.status_code == 400
    assert set(get_mms_media_dir().iterdir()) == files_before_closed


# ---------------------------------------------------------------------------
# Item 5: P1-8 + Admin Booking Status & Computed Fields
# ---------------------------------------------------------------------------


def test_admin_booking_status_and_computed_fields_and_revival_conflict(client, db_session):
    b = _seed_tenant_bundle(db_session, "bk1")
    admin_headers = _auth_headers(b["tenant"], b["admin"])
    prov_headers = _auth_headers(b["tenant"], b["provider_user"])

    start = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) + timedelta(days=2)
    end = start + timedelta(minutes=60)
    booking = Booking(
        tenant_id=b["tenant"].id,
        client_id=b["client"].id,
        provider_id=b["provider"].id,
        service_id=b["service"].id,
        start_time=start,
        end_time=end,
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking)
    db_session.flush()
    slot_allocation_service.create_allocations_for_booking(
        db_session, booking=booking, buffer_before=0, buffer_after=0
    )
    db_session.commit()

    # Non-admin provider is forbidden
    forbid_resp = client.patch(
        f"/api/bookings/{booking.id}/admin-status",
        json={"status": "arrived"},
        headers=prov_headers,
    )
    assert forbid_resp.status_code == 403

    # Computed fields include conversation_id and default admin_status="scheduled"
    get_resp = client.get(f"/api/bookings/{booking.id}", headers=admin_headers)
    assert get_resp.status_code == 200
    data = get_resp.json()["data"]
    assert data["admin_status"] == "scheduled"
    assert data["arrived"] is False
    assert data["conversation_id"] == b["conv"].id

    # Transition to arrived -> in_progress & arrived=True + calendar_refresh SSE published
    with patch("app.api.routers.bookings.arrival_event_broker.publish_tenant_event") as pub_mock:
        arr_resp = client.patch(
            f"/api/bookings/{booking.id}/admin-status",
            json={"status": "arrived"},
            headers=admin_headers,
        )
        assert arr_resp.status_code == 200, arr_resp.text
        arr_data = arr_resp.json()["data"]
        assert arr_data["status"] == "in_progress"
        assert arr_data["admin_status"] == "arrived"
        assert arr_data["arrived"] is True
        assert arr_data["arrived_at"] is not None
        pub_mock.assert_called_once_with(
            b["tenant"].id, "calendar_refresh", {"booking_id": booking.id}
        )

    # Transition to cancelled -> releases slot allocations
    canc_resp = client.patch(
        f"/api/bookings/{booking.id}/admin-status",
        json={"status": "cancelled"},
        headers=admin_headers,
    )
    assert canc_resp.status_code == 200
    assert canc_resp.json()["data"]["status"] == "cancelled"
    assert canc_resp.json()["data"]["admin_status"] == "cancelled"
    assert (
        db_session.query(BookingSlotAllocation)
        .filter(BookingSlotAllocation.booking_id == booking.id)
        .count()
        == 0
    )

    # Another booking overlaps the freed slot -> reviving cancelled booking must return 409!
    competing = Booking(
        tenant_id=b["tenant"].id,
        client_id=b["client"].id,
        provider_id=b["provider"].id,
        service_id=b["service"].id,
        start_time=start + timedelta(minutes=30),
        end_time=end + timedelta(minutes=30),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(competing)
    db_session.flush()
    slot_allocation_service.create_allocations_for_booking(
        db_session, booking=competing, buffer_before=0, buffer_after=0
    )
    db_session.commit()

    revive_conflict = client.patch(
        f"/api/bookings/{booking.id}/admin-status",
        json={"status": "scheduled"},
        headers=admin_headers,
    )
    assert revive_conflict.status_code == 409

    # Free competing booking -> reviving succeeds and re-allocates slots
    competing.status = BookingStatus.CANCELLED
    slot_allocation_service.release_allocations_for_booking(db_session, competing.id)
    db_session.commit()
    revive_ok = client.patch(
        f"/api/bookings/{booking.id}/admin-status",
        json={"status": "scheduled"},
        headers=admin_headers,
    )
    assert revive_ok.status_code == 200
    assert revive_ok.json()["data"]["status"] == "confirmed"
    assert (
        db_session.query(BookingSlotAllocation)
        .filter(BookingSlotAllocation.booking_id == booking.id)
        .count()
        > 0
    )


# ---------------------------------------------------------------------------
# Item 6: P1-10 Reminder Defaults Seeding
# ---------------------------------------------------------------------------


def test_reminder_rules_seed_defaults_idempotent_and_no_get_autoseed(client, db_session):
    b = _seed_tenant_bundle(db_session, "rem1")
    headers = _auth_headers(b["tenant"], b["admin"])

    # GET must NOT auto-seed
    empty_resp = client.get("/api/admin/reminder-rules", headers=headers)
    assert empty_resp.status_code == 200
    assert empty_resp.json()["data"] == []

    # POST /seed-defaults inserts 2 default rules
    seed1 = client.post("/api/admin/reminder-rules/seed-defaults", headers=headers)
    assert seed1.status_code == 200, seed1.text
    body1 = seed1.json()
    assert body1["seeded"] is True
    assert len(body1["data"]) == 2
    by_event = {r["event_type"]: r for r in body1["data"]}
    assert "booking.confirmed" in by_event
    assert "booking.start" in by_event
    assert json.loads(by_event["booking.start"]["conditions_json"])["min_lead_time_minutes"] == 120

    # Second call is idempotent
    seed2 = client.post("/api/admin/reminder-rules/seed-defaults", headers=headers)
    assert seed2.status_code == 200
    assert seed2.json()["seeded"] is False
    assert len(seed2.json()["data"]) == 2


# ---------------------------------------------------------------------------
# Item 7: P1-12 Configurable Android APK OTA Metadata
# ---------------------------------------------------------------------------


def test_mobile_app_config_android_ota_metadata_from_settings(client, db_session, monkeypatch):
    b = _seed_tenant_bundle(db_session, "ota1")
    headers = _auth_headers(b["tenant"], b["admin"])

    monkeypatch.setattr(settings, "ANDROID_APP_VERSION_CODE", 42)
    monkeypatch.setattr(settings, "ANDROID_APP_VERSION_NAME", "2.4.1")
    monkeypatch.setattr(settings, "ANDROID_APP_DOWNLOAD_URL", "https://cdn.example.test/app-2.4.1.apk")
    monkeypatch.setattr(settings, "ANDROID_APP_RELEASE_NOTES", "Improved arrival chimes")
    monkeypatch.setattr(settings, "ANDROID_APP_SHA256", "a" * 64)

    resp = client.get("/api/user/app-config", headers=headers)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["androidLatestVersionCode"] == 42
    assert data["androidLatestVersionName"] == "2.4.1"
    assert data["androidApkUrl"] == "https://cdn.example.test/app-2.4.1.apk"
    assert data["androidReleaseNotes"] == "Improved arrival chimes"
    assert data["androidApkSha256"] == "a" * 64
