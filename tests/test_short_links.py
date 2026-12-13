"""Tests for native Postgres short links (/api/admin/short-links, /s/{code}, /a/{code})."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

from app.core.security import create_access_token, get_password_hash
from app.models.booking import Booking
from app.models.client import Client
from app.models.provider import Provider
from app.models.service import Service
from app.models.short_link import ShortLink
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.tenant import Tenant
from app.models.user import User
from app.services.sms.arrival_service import create_arrival_session_for_booking


def _seed_tenant_admin(db_session, suffix: str):
    tenant = Tenant(
        name=f"ShortLink Tenant {suffix}",
        subdomain=f"sl-{suffix.lower()}-{uuid.uuid4().hex[:6]}",
        status="active",
    )
    db_session.add(tenant)
    db_session.flush()

    admin = User(
        tenant_id=tenant.id,
        login=f"admin-{suffix}@example.test",
        email=f"admin-{suffix}@example.test",
        password_hash=get_password_hash("TestPass123!"),
        role="owner",
        is_active=True,
    )
    db_session.add(admin)
    db_session.commit()
    db_session.refresh(tenant)
    db_session.refresh(admin)

    token = create_access_token(
        {
            "sub": str(admin.id),
            "role": admin.role,
            "tenant_id": tenant.id,
        }
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "X-Tenant": tenant.subdomain,
    }
    return tenant, admin, headers


def _seed_arrival_invitation(db_session, tenant: Tenant):
    now = datetime.now(timezone.utc)
    provider = Provider(
        tenant_id=tenant.id,
        name="Test Provider",
        active=True,
    )
    service = Service(
        tenant_id=tenant.id,
        name="Test Service",
        duration=60,
        price=100.0,
        active=True,
    )
    client_row = Client(
        tenant_id=tenant.id,
        name="Synthetic Client",
        phone="+61400000111",
    )
    db_session.add_all([provider, service, client_row])
    db_session.flush()

    booking = Booking(
        tenant_id=tenant.id,
        client_id=client_row.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=now + timedelta(hours=1),
        end_time=now + timedelta(hours=2),
        status="CONFIRMED",
    )
    sms_account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name="Main Line",
        sender_address="+61400000999",
        is_enabled=True,
    )
    db_session.add_all([booking, sms_account])
    db_session.flush()

    conversation = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=sms_account.id,
        client_id=client_row.id,
        customer_address="+61400000111",
    )
    db_session.add(conversation)
    db_session.flush()

    invitation = create_arrival_session_for_booking(
        db_session,
        tenant_id=tenant.id,
        booking_id=booking.id,
        conversation_id=conversation.id,
    )
    db_session.commit()
    return invitation


def test_general_short_link_creation_redirect_headers_and_click_increment(
    client, db_session
):
    tenant, _admin, headers = _seed_tenant_admin(db_session, "gen")

    resp = client.post(
        "/api/admin/short-links",
        json={"kind": "general", "target_url": "/admin/media?provider=42"},
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "general"
    assert body["short_path"] == f"/s/{body['code']}"

    # Redirect via /s/{code}
    redir = client.get(f"/s/{body['code']}", follow_redirects=False)
    assert redir.status_code == 302
    assert redir.headers["location"] == "/admin/media?provider=42"
    assert redir.headers["cache-control"] == "no-store"
    assert redir.headers["pragma"] == "no-cache"
    assert redir.headers["referrer-policy"] == "no-referrer"
    assert redir.headers["x-content-type-options"] == "nosniff"
    assert redir.headers["x-robots-tag"] == "noindex, nofollow"

    # Namespace isolation: general link must 404 on /a/{code}
    wrong_ns = client.get(f"/a/{body['code']}", follow_redirects=False)
    assert wrong_ns.status_code == 404

    # Click counter incremented atomically
    db_session.expire_all()
    row = db_session.query(ShortLink).filter(ShortLink.id == body["id"]).one()
    assert row.tenant_id == tenant.id
    assert row.click_count == 1
    assert row.last_accessed_at is not None


def test_open_redirect_and_ssrf_targets_rejected(client, db_session):
    _tenant, _admin, headers = _seed_tenant_admin(db_session, "ssrf")

    bad_targets = [
        "javascript:alert(1)",
        "//evil.com/phish",
        "https://evil.com/steal",
        "http://169.254.169.254/latest/meta-data/",
        "data:text/html,<script>alert(1)</script>",
        "/ok\r\nSet-Cookie: hacked=1",
        "file:///etc/passwd",
    ]
    for target in bad_targets:
        resp = client.post(
            "/api/admin/short-links",
            json={"kind": "general", "target_url": target},
            headers=headers,
        )
        assert resp.status_code == 400, f"Expected 400 for {target!r}, got {resp.status_code}"


def test_arrival_short_link_encrypts_fragment_and_redirects(client, db_session):
    tenant, _admin, headers = _seed_tenant_admin(db_session, "arr")
    invitation = _seed_arrival_invitation(db_session, tenant)

    resp = client.post(
        "/api/admin/short-links",
        json={
            "kind": "arrival",
            "arrival_session_id": invitation.session.id,
            "arrival_token": invitation.token,
        },
        headers=headers,
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["kind"] == "arrival"
    assert body["short_path"] == f"/a/{body['code']}"
    # Raw token must never appear in API response
    assert invitation.token not in resp.text

    # Database row must store NULL target_url and encrypted (non-plaintext) fragment
    row = db_session.query(ShortLink).filter(ShortLink.id == body["id"]).one()
    assert row.target_url is None
    assert row.encrypted_fragment is not None
    assert invitation.token not in row.encrypted_fragment

    # Namespace isolation: arrival link must 404 on /s/{code}
    wrong_ns = client.get(f"/s/{body['code']}", follow_redirects=False)
    assert wrong_ns.status_code == 404

    # /a/{code} decrypts and redirects to /arrive#<raw_token> with security headers
    redir = client.get(f"/a/{body['code']}", follow_redirects=False)
    assert redir.status_code == 302
    assert redir.headers["location"] == f"/arrive#{invitation.token}"
    assert redir.headers["cache-control"] == "no-store"
    assert redir.headers["referrer-policy"] == "no-referrer"
    assert redir.headers["x-robots-tag"] == "noindex, nofollow"

    db_session.expire_all()
    row = db_session.query(ShortLink).filter(ShortLink.id == body["id"]).one()
    assert row.click_count == 1


def test_short_link_tenant_isolation_expiry_and_revocation(client, db_session):
    tenant_a, _admin_a, headers_a = _seed_tenant_admin(db_session, "isoA")
    _tenant_b, _admin_b, headers_b = _seed_tenant_admin(db_session, "isoB")

    created = client.post(
        "/api/admin/short-links",
        json={"kind": "general", "target_url": "/public/upload?token=abc"},
        headers=headers_a,
    )
    assert created.status_code == 201
    link_id = created.json()["id"]
    code = created.json()["code"]

    # Tenant B cannot revoke Tenant A's short link
    cross_del = client.delete(f"/api/admin/short-links/{link_id}", headers=headers_b)
    assert cross_del.status_code == 404

    # Tenant A revokes its own link -> redirect returns 404
    own_del = client.delete(f"/api/admin/short-links/{link_id}", headers=headers_a)
    assert own_del.status_code == 200
    assert own_del.json()["ok"] is True

    after_revoke = client.get(f"/s/{code}", follow_redirects=False)
    assert after_revoke.status_code == 404

    # Expired link returns 404
    expired_link = ShortLink(
        tenant_id=tenant_a.id,
        code=f"exp{uuid.uuid4().hex[:5]}",
        kind="general",
        target_url="/admin/media",
        expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
        click_count=0,
        created_at=datetime.now(timezone.utc) - timedelta(hours=1),
    )
    db_session.add(expired_link)
    db_session.commit()

    exp_resp = client.get(f"/s/{expired_link.code}", follow_redirects=False)
    assert exp_resp.status_code == 404


def test_call_wake_short_link_redirects_to_call_fragment(client, db_session):
    tenant, _admin, headers = _seed_tenant_admin(db_session, "callwake")
    invitation = _seed_arrival_invitation(db_session, tenant)

    created = client.post(
        "/api/admin/short-links",
        json={
            "kind": "arrival",
            "arrival_session_id": invitation.session.id,
            "arrival_token": invitation.token,
        },
        headers=headers,
    )
    assert created.status_code == 201
    code = created.json()["code"]

    redir = client.get(f"/c/{code}", follow_redirects=False)
    assert redir.status_code == 302
    assert redir.headers["location"] == f"/call#{invitation.token}"
    assert redir.headers["cache-control"] == "no-store"
    assert redir.headers["referrer-policy"] == "no-referrer"
    assert redir.headers["x-content-type-options"] == "nosniff"
    assert redir.headers["x-robots-tag"] == "noindex, nofollow"
