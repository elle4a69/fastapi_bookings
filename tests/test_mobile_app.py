"""Tests for zero-APK-rebuild Android / mobile app endpoints and DeclarativeAlertEnvelope.kt wire contract."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

from app.api.routers.mobile_app import (
    SESSION_COOKIE_NAME,
    _build_tenant_snapshot,
    build_declarative_alert_envelope,
)
from app.core.security import get_password_hash
from app.models.booking import Booking
from app.models.client import Client
from app.models.provider import Provider
from app.models.service import Service
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.tenant import Tenant
from app.models.user import User
from app.services.sms.arrival_service import (
    create_arrival_session_for_booking,
    mark_customer_arrived,
)


def _seed_tenant_and_user(db_session, suffix: str, *, active: bool = True):
    tenant = Tenant(
        name=f"Mobile Tenant {suffix}",
        subdomain=f"mob-{suffix.lower()}-{uuid.uuid4().hex[:6]}",
        status="active",
    )
    db_session.add(tenant)
    db_session.flush()

    user = User(
        tenant_id=tenant.id,
        login=f"staff-{suffix}@example.test",
        email=f"staff-{suffix}@example.test",
        password_hash=get_password_hash("MobilePass123!"),
        role="owner",
        is_active=active,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(tenant)
    db_session.refresh(user)
    return tenant, user


def test_mobile_login_cookie_and_fail_closed_auth(client, db_session):
    tenant, user = _seed_tenant_and_user(db_session, "login")
    headers = {"X-Tenant": tenant.subdomain}

    # Wrong password -> 401
    bad_resp = client.post(
        "/api/auth/login",
        json={"username": user.login, "password": "wrong-password"},
        headers=headers,
    )
    assert bad_resp.status_code == 401

    # Valid login on /api/auth/login sets HttpOnly cookie and returns access_token
    ok_resp = client.post(
        "/api/auth/login",
        json={"username": user.login, "password": "MobilePass123!"},
        headers=headers,
    )
    assert ok_resp.status_code == 200, ok_resp.text
    data = ok_resp.json()
    assert data["authenticated"] is True
    assert data["token_type"] == "bearer"
    assert isinstance(data["access_token"], str) and len(data["access_token"]) > 10

    set_cookie = ok_resp.headers.get("set-cookie", "")
    assert f"{SESSION_COOKIE_NAME}=" in set_cookie
    assert "httponly" in set_cookie.lower()
    assert "samesite=lax" in set_cookie.lower()

    # Valid login on /api/mobile/auth/login with "login" field
    ok_resp_2 = client.post(
        "/api/mobile/auth/login",
        json={"login": user.login, "password": "MobilePass123!"},
        headers=headers,
    )
    assert ok_resp_2.status_code == 200
    assert ok_resp_2.json()["authenticated"] is True

    # Logout clears cookie
    logout_resp = client.post("/api/auth/logout", headers=headers)
    assert logout_resp.status_code == 200
    assert logout_resp.json() == {"ok": True}


def test_mobile_app_config_voice_trigger_and_cross_tenant_rejection(client, db_session):
    tenant_a, user_a = _seed_tenant_and_user(db_session, "cfgA")
    tenant_b, _user_b = _seed_tenant_and_user(db_session, "cfgB")

    provider_a = Provider(tenant_id=tenant_a.id, name="Prov A", active=True)
    provider_b = Provider(tenant_id=tenant_b.id, name="Prov B", active=True)
    db_session.add_all([provider_a, provider_b])
    db_session.flush()

    db_session.add_all(
        [
            SmsAccount(
                tenant_id=tenant_a.id,
                provider_id=provider_a.id,
                transport_type="simulator",
                display_name="Active Line",
                sender_address="+61400111222",
                is_enabled=True,
            ),
            SmsAccount(
                tenant_id=tenant_a.id,
                provider_id=provider_a.id,
                transport_type="simulator",
                display_name="Disabled Line",
                sender_address="+61400333444",
                is_enabled=False,
            ),
            SmsAccount(
                tenant_id=tenant_b.id,
                provider_id=provider_b.id,
                transport_type="simulator",
                display_name="Other Tenant Line",
                sender_address="+61400555666",
                is_enabled=True,
            ),
        ]
    )
    db_session.commit()

    # Unauthenticated request fails closed with 401
    unauth = client.get("/api/user/app-config", headers={"X-Tenant": tenant_a.subdomain})
    assert unauth.status_code == 401

    # Login to Tenant A
    login_resp = client.post(
        "/api/auth/login",
        json={"username": user_a.login, "password": "MobilePass123!"},
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert login_resp.status_code == 200
    token_a = login_resp.json()["access_token"]

    # Tenant A fetches /api/user/app-config via cookie
    cfg_resp = client.get(
        "/api/user/app-config",
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert cfg_resp.status_code == 200, cfg_resp.text
    cfg = cfg_resp.json()
    assert cfg["configVersion"] == 1
    assert cfg["arrivalTriggerSmsNumbers"] == ["+61400111222"]
    assert isinstance(cfg["frontendBuildId"], str) and len(cfg["frontendBuildId"]) > 0
    assert isinstance(cfg["arrivalTriggerSmsKeywords"], list)
    assert cfg["newBookingChimeCount"] == 2
    assert cfg["voiceCallEnabled"] is True
    assert cfg["arrivalChatEnabled"] is True
    assert isinstance(cfg["webrtcIceServers"], list) and len(cfg["webrtcIceServers"]) >= 1
    assert len(cfg["arrivalQuickReplies"]) == 6
    assert cfg["voiceTriggerEnabled"] is False

    # Update voice trigger settings via /api/user/voice-trigger-settings
    vt_get = client.get(
        "/api/user/voice-trigger-settings",
        headers={"X-Tenant": tenant_a.subdomain, "Authorization": f"Bearer {token_a}"},
    )
    assert vt_get.status_code == 200
    assert vt_get.json()["configVersion"] == 1

    # Too-short phrase while enabled fails with 400
    vt_bad = client.put(
        "/api/user/voice-trigger-settings",
        json={
            "voiceTriggerEnabled": True,
            "voiceTriggerPhrase": "ab",
            "voiceTriggerMessage1": "Alert 1",
            "voiceTriggerMessage2": "Alert 2",
        },
        headers={"X-Tenant": tenant_a.subdomain, "Authorization": f"Bearer {token_a}"},
    )
    assert vt_bad.status_code == 400

    vt_put = client.put(
        "/api/mobile/voice-trigger-settings",
        json={
            "voiceTriggerEnabled": True,
            "voiceTriggerPhrase": "code red",
            "voiceTriggerMessage1": "Help has been dispatched.",
            "voiceTriggerMessage2": "Stay on the line.",
        },
        headers={"X-Tenant": tenant_a.subdomain, "Authorization": f"Bearer {token_a}"},
    )
    assert vt_put.status_code == 200, vt_put.text
    vt_saved = vt_put.json()
    assert vt_saved["voiceTriggerEnabled"] is True
    assert vt_saved["voiceTriggerPhrase"] == "code red"
    assert vt_saved["configVersion"] == 2

    # Cross-tenant access using Tenant A's token against Tenant B fails closed (403)
    cross_resp = client.get(
        "/api/mobile/app-config",
        headers={
            "X-Tenant": tenant_b.subdomain,
            "Authorization": f"Bearer {token_a}",
        },
    )
    assert cross_resp.status_code == 403


def test_mobile_acknowledge_arrival_end_warning_and_declarative_envelope(client, db_session):
    tenant, user = _seed_tenant_and_user(db_session, "ack")
    tenant_b, _user_b = _seed_tenant_and_user(db_session, "ackB")
    now = datetime.now(timezone.utc)

    provider = Provider(tenant_id=tenant.id, name="Ack Provider", active=True)
    service = Service(
        tenant_id=tenant.id,
        name="Ack Service",
        duration=45,
        price=90.0,
        active=True,
    )
    client_row = Client(tenant_id=tenant.id, name="Ack Client", phone="+61400777888")
    db_session.add_all([provider, service, client_row])
    db_session.flush()

    booking = Booking(
        tenant_id=tenant.id,
        client_id=client_row.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=now + timedelta(minutes=30),
        end_time=now + timedelta(minutes=75),
        status="CONFIRMED",
    )
    sms_account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name="Ack Line",
        sender_address="+61400777999",
        is_enabled=True,
    )
    db_session.add_all([booking, sms_account])
    db_session.flush()

    conversation = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=sms_account.id,
        client_id=client_row.id,
        customer_address="+61400777888",
    )
    db_session.add(conversation)
    db_session.flush()

    invitation = create_arrival_session_for_booking(
        db_session,
        tenant_id=tenant.id,
        booking_id=booking.id,
        conversation_id=conversation.id,
    )
    mark_customer_arrived(db_session, invitation.token)
    db_session.commit()

    # Verify initial snapshot contains unacknowledged arrival in DeclarativeAlertEnvelope format
    snapshot = _build_tenant_snapshot(db_session, tenant.id)
    assert snapshot["eventType"] == "snapshot"
    assert len(snapshot["activeArrivals"]) == 1
    assert snapshot["activeCalls"] == []
    snap_alert = snapshot["activeArrivals"][0]
    assert snap_alert["behavior"] == "continuous_until_ack"
    assert snap_alert["eventType"] == "arrival_activated"
    assert snap_alert["alertId"] == f"arrival:{invitation.session.id}"
    assert snap_alert["ackEndpoint"] == f"/api/mobile/arrivals/{invitation.session.id}/acknowledge"

    login_resp = client.post(
        "/api/mobile/auth/login",
        json={"username": user.login, "password": "MobilePass123!"},
        headers={"X-Tenant": tenant.subdomain},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]

    # End-warning acknowledge endpoint works for owning tenant
    end_warn_resp = client.post(
        f"/api/mobile/arrivals/{invitation.session.id}/ack-end-warning",
        headers={
            "X-Tenant": tenant.subdomain,
            "Authorization": f"Bearer {token}",
        },
    )
    assert end_warn_resp.status_code == 200, end_warn_resp.text
    assert end_warn_resp.json()["status"] == "acknowledged"
    assert end_warn_resp.json()["arrival_id"] == invitation.session.id

    # Cross-tenant end-warning acknowledge fails closed
    cross_end_warn = client.post(
        f"/api/mobile/arrivals/{invitation.session.id}/ack-end-warning",
        headers={
            "X-Tenant": tenant_b.subdomain,
            "Authorization": f"Bearer {token}",
        },
    )
    assert cross_end_warn.status_code == 403

    ack_resp = client.post(
        f"/api/mobile/arrivals/{invitation.session.id}/acknowledge",
        headers={
            "X-Tenant": tenant.subdomain,
            "Authorization": f"Bearer {token}",
        },
    )
    assert ack_resp.status_code == 200, ack_resp.text
    assert ack_resp.json()["status"] == "acknowledged"
    assert ack_resp.json()["acknowledged_at"] is not None

    # Verify DeclarativeAlertEnvelope.kt 1-for-1 wire contract + phone redaction
    arrival_env = build_declarative_alert_envelope(
        "arrival_checked_in",
        {
            "arrival_session_id": invitation.session.id,
            "booking_id": booking.id,
            "title": "Customer +61 400 777 888 arrived",
            "bodyLines": ["Call 0400 777 888 at 2026-12-13T10:00:00Z"],
            "customer_phone": "+61400777888",
        },
    )
    assert arrival_env["eventType"] == "arrival_activated"
    assert arrival_env["behavior"] == "continuous_until_ack"
    assert arrival_env["category"] == "arrival"
    assert arrival_env["forceMaxAlarmVolume"] is True
    assert arrival_env["burstCount"] == 0
    assert arrival_env["alertId"] == f"arrival:{invitation.session.id}"
    assert arrival_env["targetAlertId"] == f"arrival:{invitation.session.id}"
    assert arrival_env["sessionId"] == str(invitation.session.id)
    assert arrival_env["bookingId"] == booking.id
    assert arrival_env["allowAck"] is True
    assert arrival_env["ackEndpoint"] == f"/api/mobile/arrivals/{invitation.session.id}/acknowledge"
    assert arrival_env["deepLinkPath"].startswith("/")
    assert "+61" not in arrival_env["title"]
    assert "0400" not in arrival_env["bodyLines"][0]
    assert "[redacted-phone]" in arrival_env["title"]
    assert "2026-12-13T10:00:00Z" in arrival_env["bodyLines"][0]
    assert "customer_phone" not in arrival_env

    # Silence envelope
    ack_env = build_declarative_alert_envelope(
        "arrival_acknowledged",
        {"arrival_session_id": invitation.session.id},
    )
    assert ack_env["behavior"] == "silence"
    assert ack_env["targetAlertId"] == f"arrival:{invitation.session.id}"
    assert ack_env["ackEndpoint"] is None

    # Booking end warning envelope
    end_env = build_declarative_alert_envelope(
        "booking_end_warning",
        {"arrival_session_id": invitation.session.id, "booking_id": booking.id},
    )
    assert end_env["behavior"] == "continuous_until_ack"
    assert end_env["category"] == "booking_end_warning"
    assert end_env["ackEndpoint"] == f"/api/mobile/arrivals/{invitation.session.id}/ack-end-warning"
    assert end_env["maxDurationMs"] == 30_000

    # Burst envelope for arrival_message
    msg_env = build_declarative_alert_envelope(
        "arrival_message",
        {"arrival_session_id": invitation.session.id, "message": "I am outside, call 0412345678"},
    )
    assert msg_env["behavior"] == "burst"
    assert msg_env["category"] == "arrival_message"
    assert msg_env["burstCount"] == 1
    assert "0412345678" not in msg_env["bodyLines"][0]

    # Config updated control envelope
    cfg_env = build_declarative_alert_envelope(
        "config_updated",
        {"configVersion": 7, "voiceTriggerEnabled": True},
    )
    assert cfg_env["eventType"] == "config_updated"
    assert cfg_env["configVersion"] == 7


def test_webview_cookie_session_bridge_and_cross_tenant_fail_closed(client, db_session):
    tenant_a, user_a = _seed_tenant_and_user(db_session, "bridgeA")
    tenant_b, _user_b = _seed_tenant_and_user(db_session, "bridgeB")

    # 1. Unauthenticated /api/admin/auth/session returns HTTP 200 (never 401)
    client.cookies.clear()
    unauth_session = client.get(
        "/api/admin/auth/session",
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert unauth_session.status_code == 200, unauth_session.text
    assert unauth_session.json() == {"ok": True, "authenticated": False, "data": None}

    # Unauthenticated /api/admin/auth/me still fails closed with 401
    unauth_me = client.get(
        "/api/admin/auth/me",
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert unauth_me.status_code == 401

    # 2. Android WebView login via /api/auth/login sets HttpOnly assistant_ui_admin_session cookie
    login_resp = client.post(
        "/api/auth/login",
        json={"username": user_a.login, "password": "MobilePass123!"},
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert login_resp.status_code == 200, login_resp.text
    assert SESSION_COOKIE_NAME in client.cookies

    # 3. Cookie-only access (zero Authorization / X-Token headers) works on /session, /me, and admin routes
    session_resp = client.get(
        "/api/admin/auth/session",
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert session_resp.status_code == 200, session_resp.text
    session_payload = session_resp.json()
    assert session_payload["ok"] is True
    assert session_payload["authenticated"] is True
    assert session_payload["data"]["id"] == user_a.id
    assert session_payload["data"]["login"] == user_a.login
    assert session_payload["data"]["tenant_id"] == tenant_a.id
    assert session_payload["data"]["company"] == tenant_a.subdomain

    me_resp = client.get(
        "/api/admin/auth/me",
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert me_resp.status_code == 200, me_resp.text
    assert me_resp.json()["data"] == session_payload["data"]

    admin_resp = client.get(
        "/api/admin/operational-settings",
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert admin_resp.status_code == 200, admin_resp.text

    # 4. Cross-tenant cookie fails closed
    cross_session = client.get(
        "/api/admin/auth/session",
        headers={"X-Tenant": tenant_b.subdomain},
    )
    assert cross_session.status_code == 200, cross_session.text
    assert cross_session.json() == {"ok": True, "authenticated": False, "data": None}

    cross_me = client.get(
        "/api/admin/auth/me",
        headers={"X-Tenant": tenant_b.subdomain},
    )
    assert cross_me.status_code in (401, 403)

    cross_admin = client.get(
        "/api/admin/operational-settings",
        headers={"X-Tenant": tenant_b.subdomain},
    )
    assert cross_admin.status_code in (401, 403)

    # 5. Logout clears the HttpOnly cookie and invalidates cookie-only access
    logout_resp = client.post(
        "/api/auth/logout",
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert logout_resp.status_code == 200
    after_logout_session = client.get(
        "/api/admin/auth/session",
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert after_logout_session.status_code == 200
    assert after_logout_session.json() == {"ok": True, "authenticated": False, "data": None}
    after_logout_me = client.get(
        "/api/admin/auth/me",
        headers={"X-Tenant": tenant_a.subdomain},
    )
    assert after_logout_me.status_code == 401
