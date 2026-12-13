"""Tests for Port 2A TenantOperationalSettings, media uploads, blocked contacts, and Redis SSE broker."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import uuid

from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.models.bulk_sms import SmsOptOut
from app.models.client import Client
from app.models.provider import Provider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.tenant import Tenant
from app.models.user import User
from app.services.sms.arrival_event_broker import ArrivalEventBroker
from app.services.sms.operational_settings_service import (
    build_webrtc_ice_servers,
    get_or_create_operational_settings,
    redact_phone_numbers,
)

# Valid minimal 1x1 PNG bytes (passes magic-byte validation in validate_and_save_mms_image)
_VALID_PNG_BYTES = (
    b"\x89PNG\r\n\x1a\n"
    b"\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x02\x00\x00\x00\x90wS\xde"
    b"\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _seed_admin(db_session, suffix: str):
    tenant = Tenant(
        name=f"Ops Tenant {suffix}",
        subdomain=f"ops-{suffix.lower()}-{uuid.uuid4().hex[:6]}",
        status="active",
    )
    db_session.add(tenant)
    db_session.flush()

    user = User(
        tenant_id=tenant.id,
        login=f"admin-{suffix}@example.test",
        email=f"admin-{suffix}@example.test",
        password_hash=get_password_hash("OpsPass123!"),
        role="owner",
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(tenant)
    db_session.refresh(user)
    token = create_access_token(
        {"sub": str(user.id), "role": user.role, "tenant_id": tenant.id}
    )
    headers = {"X-Tenant": tenant.subdomain, "X-Token": token}
    return tenant, user, headers


def test_operational_settings_tenant_isolation_and_turn_redaction(client, db_session):
    tenant_a, _user_a, headers_a = _seed_admin(db_session, "isoA")
    tenant_b, _user_b, headers_b = _seed_admin(db_session, "isoB")

    # Lazy create for Tenant A
    resp_a = client.get("/api/admin/operational-settings", headers=headers_a)
    assert resp_a.status_code == 200, resp_a.text
    data_a = resp_a.json()
    assert data_a["tenant_id"] == tenant_a.id
    assert data_a["config_version"] == 1
    assert len(data_a["arrival_quick_replies"]) == 6
    assert "webrtc_turn_password" not in data_a
    assert data_a["has_webrtc_turn_password"] is False

    # Update Tenant A with TURN password and custom address
    put_a = client.put(
        "/api/admin/operational-settings",
        headers=headers_a,
        json={
            "arrival_window_before_minutes": 45,
            "arrival_address": "100 Collins St",
            "arrival_google_maps_url": "https://maps.google.com/?q=100+Collins+St",
            "webrtc_turn_urls": ["turn:turn.example.com:3478"],
            "webrtc_turn_username": "turnuser",
            "webrtc_turn_password": "super-secret-turn-password",
            "webrtc_force_relay": True,
            "new_booking_chime_count": 4,
            "browser_alarm_volume": 80,
        },
    )
    assert put_a.status_code == 200, put_a.text
    updated_a = put_a.json()
    assert updated_a["config_version"] == 2
    assert updated_a["arrival_window_before_minutes"] == 45
    assert updated_a["arrival_address"] == "100 Collins St"
    assert updated_a["has_webrtc_turn_password"] is True
    assert "webrtc_turn_password" not in updated_a
    assert "super-secret-turn-password" not in put_a.text

    # Tenant B remains isolated with defaults
    resp_b = client.get("/api/admin/operational-settings", headers=headers_b)
    assert resp_b.status_code == 200
    data_b = resp_b.json()
    assert data_b["tenant_id"] == tenant_b.id
    assert data_b["arrival_address"] == ""
    assert data_b["has_webrtc_turn_password"] is False

    # Clear TURN password on Tenant A
    clear_a = client.put(
        "/api/admin/operational-settings",
        headers=headers_a,
        json={"clear_webrtc_turn_password": True},
    )
    assert clear_a.status_code == 200
    assert clear_a.json()["has_webrtc_turn_password"] is False
    assert clear_a.json()["config_version"] == 3


def test_quick_reply_and_parking_image_upload_and_delete(
    client, db_session, tmp_path, monkeypatch
):
    monkeypatch.setenv("MMS_MEDIA_DIR", str(tmp_path / "mms_media"))
    _tenant, _user, headers = _seed_admin(db_session, "media")

    # Upload Quick Reply slot 2 image
    up_qr = client.post(
        "/api/admin/operational-settings/quick-replies/2/image",
        headers=headers,
        files={"file": ("door.png", _VALID_PNG_BYTES, "image/png")},
    )
    assert up_qr.status_code == 200, up_qr.text
    qr_data = up_qr.json()
    assert qr_data["slot"] == 2
    assert qr_data["has_image"] is True
    assert qr_data["image_url"] == "/api/admin/operational-settings/quick-replies/2/image"

    # Fetch stored Quick Reply image
    get_qr = client.get(
        "/api/admin/operational-settings/quick-replies/2/image",
        headers=headers,
    )
    assert get_qr.status_code == 200
    assert get_qr.content == _VALID_PNG_BYTES

    # Reject invalid slot
    bad_slot = client.post(
        "/api/admin/operational-settings/quick-replies/9/image",
        headers=headers,
        files={"file": ("door.png", _VALID_PNG_BYTES, "image/png")},
    )
    assert bad_slot.status_code == 400

    # Delete Quick Reply slot 2 image
    del_qr = client.delete(
        "/api/admin/operational-settings/quick-replies/2/image",
        headers=headers,
    )
    assert del_qr.status_code == 200
    assert del_qr.json()["has_image"] is False

    # Upload Parking image
    up_park = client.post(
        "/api/admin/operational-settings/parking-image",
        headers=headers,
        files={"file": ("parking.png", _VALID_PNG_BYTES, "image/png")},
    )
    assert up_park.status_code == 200, up_park.text
    assert up_park.json()["has_parking_image"] is True

    get_park = client.get(
        "/api/admin/operational-settings/parking-image",
        headers=headers,
    )
    assert get_park.status_code == 200
    assert get_park.content == _VALID_PNG_BYTES

    del_park = client.delete(
        "/api/admin/operational-settings/parking-image",
        headers=headers,
    )
    assert del_park.status_code == 200
    assert del_park.json()["has_parking_image"] is False


def test_centralized_blocked_contacts_merge_and_unblock_preserves_audit(
    client, db_session
):
    tenant_a, _user_a, headers_a = _seed_admin(db_session, "blkA")
    tenant_b, _user_b, headers_b = _seed_admin(db_session, "blkB")

    provider_a = Provider(tenant_id=tenant_a.id, name="Blk Prov A", active=True)
    provider_b = Provider(tenant_id=tenant_b.id, name="Blk Prov B", active=True)
    db_session.add_all([provider_a, provider_b])
    db_session.flush()

    acct_a = SmsAccount(
        tenant_id=tenant_a.id,
        provider_id=provider_a.id,
        transport_type="simulator",
        display_name="Line A",
        sender_address="+61400100100",
        is_enabled=True,
    )
    acct_b = SmsAccount(
        tenant_id=tenant_b.id,
        provider_id=provider_b.id,
        transport_type="simulator",
        display_name="Line B",
        sender_address="+61400200200",
        is_enabled=True,
    )
    client_a = Client(tenant_id=tenant_a.id, name="Blocked Bob", phone="+61411222333")
    db_session.add_all([acct_a, acct_b, client_a])
    db_session.flush()

    conv_a = SmsConversation(
        tenant_id=tenant_a.id,
        provider_id=provider_a.id,
        sms_account_id=acct_a.id,
        client_id=client_a.id,
        customer_address="+61411222333",
        is_blocked=True,
    )
    opt_a = SmsOptOut(
        tenant_id=tenant_a.id,
        sms_account_id=acct_a.id,
        phone_e164="+61411222333",
        opted_out=True,
        source="inbound_stop",
        last_keyword="STOP",
        opted_out_at=datetime.now(timezone.utc),
    )
    opt_a_only = SmsOptOut(
        tenant_id=tenant_a.id,
        sms_account_id=acct_a.id,
        phone_e164="+61499888777",
        opted_out=True,
        source="inbound_stop",
        last_keyword="UNSUBSCRIBE",
        opted_out_at=datetime.now(timezone.utc),
    )
    conv_b = SmsConversation(
        tenant_id=tenant_b.id,
        provider_id=provider_b.id,
        sms_account_id=acct_b.id,
        customer_address="+61455666777",
        is_blocked=True,
    )
    db_session.add_all([conv_a, opt_a, opt_a_only, conv_b])
    db_session.commit()

    # Tenant A sees its 2 blocked contacts (merged + opt-out only), NOT Tenant B's
    list_a = client.get(
        "/api/admin/operational-settings/blocked-contacts",
        headers=headers_a,
    )
    assert list_a.status_code == 200, list_a.text
    items_a = {item["phone_e164"]: item for item in list_a.json()["items"]}
    assert set(items_a.keys()) == {"+61411222333", "+61499888777"}
    assert set(items_a["+61411222333"]["sources"]) == {"conversation_block", "sms_opt_out"}
    assert items_a["+61411222333"]["client_name"] == "Blocked Bob"

    # Unblock +61411222333 on Tenant A
    unblock_resp = client.delete(
        "/api/admin/operational-settings/blocked-contacts",
        params={"phone_e164": "+61411222333"},
        headers=headers_a,
    )
    assert unblock_resp.status_code == 200, unblock_resp.text
    assert unblock_resp.json()["unblocked_conversations"] == 1
    assert unblock_resp.json()["cleared_opt_outs"] == 1

    # Verify SmsConversation.is_blocked == False AND SmsOptOut row is preserved with audit metadata
    db_session.expire_all()
    refreshed_conv = db_session.query(SmsConversation).filter(SmsConversation.id == conv_a.id).first()
    refreshed_opt = db_session.query(SmsOptOut).filter(SmsOptOut.id == opt_a.id).first()
    assert refreshed_conv.is_blocked is False
    assert refreshed_opt is not None
    assert refreshed_opt.opted_out is False
    assert refreshed_opt.opted_in_at is not None
    assert refreshed_opt.source == "admin_manual"

    # Tenant B's blocked conversation is untouched
    list_b = client.get(
        "/api/admin/operational-settings/blocked-contacts",
        headers=headers_b,
    )
    assert list_b.status_code == 200
    assert [item["phone_e164"] for item in list_b.json()["items"]] == ["+61455666777"]


def test_webrtc_ice_servers_env_and_json_fallback(db_session, monkeypatch):
    tenant, _user, _headers = _seed_admin(db_session, "ice")
    row = get_or_create_operational_settings(db_session, tenant.id)
    db_session.commit()

    # Fallback to ARRIVAL_WEBRTC_ICE_SERVERS_JSON when no TURN configured
    monkeypatch.setattr(settings, "WEBRTC_STUN_URLS", "")
    monkeypatch.setattr(settings, "WEBRTC_TURN_URLS", "")
    monkeypatch.setattr(
        settings,
        "ARRIVAL_WEBRTC_ICE_SERVERS_JSON",
        '[{"urls": ["stun:fallback.example.com:3478"]}]',
    )
    servers_fallback = build_webrtc_ice_servers(row)
    assert servers_fallback == [{"urls": ["stun:fallback.example.com:3478"]}]

    # Env WEBRTC_TURN_* takes precedence over JSON fallback
    monkeypatch.setattr(settings, "WEBRTC_TURN_URLS", "turn:turn.example.com:3478")
    monkeypatch.setattr(settings, "WEBRTC_TURN_USERNAME", "envuser")
    monkeypatch.setattr(settings, "WEBRTC_TURN_PASSWORD", "envpass")
    servers_env = build_webrtc_ice_servers(row)
    assert len(servers_env) == 2
    assert servers_env[1]["urls"] == ["turn:turn.example.com:3478"]
    assert servers_env[1]["username"] == "envuser"
    assert servers_env[1]["credential"] == "envpass"


def test_arrival_event_broker_redis_cross_worker_fanout_and_dedup():
    """Verify cross-worker Redis pub/sub envelope fan-out and same-origin deduplication."""

    async def _run():
        worker_a = ArrivalEventBroker(channel="fb:test_arrival_events")
        worker_b = ArrivalEventBroker(channel="fb:test_arrival_events")

        async with worker_b.subscribe_tenant(42) as tenant_q, worker_b.subscribe_session(99) as sess_q:
            # Message published by worker_a (e.g. sms-worker) arrives on worker_b via Redis
            tenant_envelope = worker_a.encode_redis_envelope(
                "tenant", 42, "arrival_activated", {"arrival_session_id": 99}
            )
            delivered = worker_b.handle_redis_message(tenant_envelope)
            assert delivered == 1
            ev_type, ev_data = tenant_q.get_nowait()
            assert ev_type == "arrival_activated"
            assert ev_data["arrival_session_id"] == 99

            # Session-scoped message from worker_a arrives on worker_b
            session_envelope = worker_a.encode_redis_envelope(
                "session", 99, "arrival_message", {"body": "On my way"}
            )
            assert worker_b.handle_redis_message(session_envelope) == 1
            s_type, s_data = sess_q.get_nowait()
            assert s_type == "arrival_message"
            assert s_data["body"] == "On my way"

            # Same-origin message echoed back from Redis is ignored (no duplicate delivery)
            self_envelope = worker_b.encode_redis_envelope(
                "tenant", 42, "arrival_activated", {"arrival_session_id": 99}
            )
            assert worker_b.handle_redis_message(self_envelope) == 0
            assert tenant_q.empty()

    asyncio.run(_run())


def test_redact_phone_numbers_preserves_uuids_dates_and_shortlinks():
    sample = (
        "Booking 550e8400-e29b-41d4-a716-446655440000 at 2026-12-13T14:30:00Z "
        "link /a/AbCd1234Ef call +61 412 345 678 or 0412 345 678"
    )
    redacted = redact_phone_numbers(sample)
    assert "550e8400-e29b-41d4-a716-446655440000" in redacted
    assert "2026-12-13T14:30:00Z" in redacted
    assert "/a/AbCd1234Ef" in redacted
    assert "+61" not in redacted
    assert "0412" not in redacted
    assert "[redacted-phone]" in redacted


def test_appointment_workflow_settings_roundtrip_and_validation(client, db_session):
    _tenant, _user, headers = _seed_admin(db_session, "wfsettings")

    # Defaults match Port 3 specification
    res_get = client.get("/api/admin/operational-settings", headers=headers)
    assert res_get.status_code == 200, res_get.text
    defaults = res_get.json()
    assert defaults["appointment_workflow_enabled"] is False
    assert defaults["appointment_grace_minutes"] == 5
    assert defaults["appointment_followup_interval_minutes"] == 10
    assert defaults["appointment_max_followups"] == 2
    assert defaults["appointment_no_show_threshold_minutes"] == 25
    assert defaults["appointment_ignore_buffer_on_late_reschedule"] is True
    assert defaults["appointment_auto_reschedule_enabled"] is True
    assert defaults["appointment_escalate_on_conflict"] is True

    # Valid PUT round-trip
    res_put = client.put(
        "/api/admin/operational-settings",
        headers=headers,
        json={
            "appointment_workflow_enabled": True,
            "appointment_grace_minutes": 8,
            "appointment_followup_interval_minutes": 12,
            "appointment_max_followups": 3,
            "appointment_no_show_threshold_minutes": 35,
            "appointment_ignore_buffer_on_late_reschedule": False,
            "appointment_auto_reschedule_enabled": False,
            "appointment_escalate_on_conflict": False,
        },
    )
    assert res_put.status_code == 200, res_put.text
    updated = res_put.json()
    assert updated["appointment_workflow_enabled"] is True
    assert updated["appointment_grace_minutes"] == 8
    assert updated["appointment_followup_interval_minutes"] == 12
    assert updated["appointment_max_followups"] == 3
    assert updated["appointment_no_show_threshold_minutes"] == 35
    assert updated["appointment_ignore_buffer_on_late_reschedule"] is False
    assert updated["appointment_auto_reschedule_enabled"] is False
    assert updated["appointment_escalate_on_conflict"] is False

    # Out-of-bounds values rejected by Pydantic validation (422)
    bad_grace = client.put(
        "/api/admin/operational-settings",
        headers=headers,
        json={"appointment_grace_minutes": 0},
    )
    assert bad_grace.status_code == 422

    bad_max = client.put(
        "/api/admin/operational-settings",
        headers=headers,
        json={"appointment_max_followups": 9},
    )
    assert bad_max.status_code == 422
