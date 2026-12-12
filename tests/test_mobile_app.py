"""Tests for zero-APK-rebuild Android / mobile app endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

from app.api.routers.mobile_app import (
    SESSION_COOKIE_NAME,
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


def test_mobile_app_config_and_cross_tenant_rejection(client, db_session):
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
    assert cfg["arrivalTriggerSmsNumbers"] == ["+61400111222"]
    assert isinstance(cfg["frontendBuildId"], str) and len(cfg["frontendBuildId"]) > 0
    assert isinstance(cfg["arrivalTriggerSmsKeywords"], list)
    assert cfg["newBookingChimeCount"] == 2
    assert cfg["voiceCallEnabled"] is True
    assert cfg["androidLatestVersionCode"] == 1
    assert cfg["androidLatestVersionName"] == "1.0.0"
    assert cfg["androidApkUrl"] == ""
    assert cfg["androidApkSha256"] == ""

    # Cross-tenant access using Tenant A's token against Tenant B fails closed (403)
    cross_resp = client.get(
        "/api/mobile/app-config",
        headers={
            "X-Tenant": tenant_b.subdomain,
            "Authorization": f"Bearer {token_a}",
        },
    )
    assert cross_resp.status_code == 403


def test_mobile_acknowledge_arrival_and_sse_envelope(client, db_session):
    tenant, user = _seed_tenant_and_user(db_session, "ack")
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

    login_resp = client.post(
        "/api/mobile/auth/login",
        json={"username": user.login, "password": "MobilePass123!"},
        headers={"X-Tenant": tenant.subdomain},
    )
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]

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

    # Verify DeclarativeAlertEnvelope formatting
    envelope = build_declarative_alert_envelope(
        "arrival_checked_in",
        {
            "arrival_session_id": invitation.session.id,
            "booking_id": booking.id,
            "arrived_at": now.isoformat(),
        },
    )
    assert envelope["eventType"] == "arrival_checked_in"
    assert envelope["arrivalId"] == invitation.session.id
    assert envelope["bookingId"] == booking.id
    assert envelope["requiresAck"] is True
    assert envelope["ackEndpoint"] == f"/api/mobile/arrivals/{invitation.session.id}/acknowledge"
    assert envelope["alertId"] == f"arrival_checked_in:{invitation.session.id}"
