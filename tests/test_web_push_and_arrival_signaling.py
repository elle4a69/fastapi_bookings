"""Synthetic, no-send tests for Web Push (VAPID), Outbox arrival.alert dispatch,
header-auth SSE event broker, and anonymized WebRTC call signaling.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from pywebpush import WebPushException

from app.core.config import settings
from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.booking import Booking
from app.models.client import Client
from app.models.outbox import OutboxEvent
from app.models.provider import Provider
from app.models.service import Service
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalCallSignal
from app.models.sms_conversation import SmsConversation
from app.models.tenant import Tenant
from app.models.user import User
from app.models.web_push import WebPushSubscription
from app.services.outbox_worker import (
    OUTBOX_STATUS_QUARANTINED,
    OUTBOX_STATUS_SUCCEEDED,
    process_pending_outbox_events,
)
from app.services.push import web_push_service
from app.services.sms.arrival_event_broker import (
    arrival_event_broker,
    format_sse_event,
    format_sse_keepalive,
)
from app.services.sms.arrival_service import (
    ARRIVAL_SIGNAL_MAX_BYTES,
    create_arrival_session,
)


def _staff_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }


@pytest.fixture
def signaling_data(db_session):
    """Create isolated synthetic tenants, users, bookings, and arrival sessions."""

    now = datetime.now(timezone.utc)
    tenant_a = Tenant(name="SYNTHETIC Push Studio A", subdomain="synthetic-push-a")
    tenant_b = Tenant(name="SYNTHETIC Push Studio B", subdomain="synthetic-push-b")
    db_session.add_all([tenant_a, tenant_b])
    db_session.flush()

    admin_a1 = User(
        tenant_id=tenant_a.id,
        login="synthetic-push-admin-a1",
        password_hash="synthetic-not-a-credential",
        role="admin",
    )
    admin_a2 = User(
        tenant_id=tenant_a.id,
        login="synthetic-push-admin-a2",
        password_hash="synthetic-not-a-credential",
        role="admin",
    )
    admin_b = User(
        tenant_id=tenant_b.id,
        login="synthetic-push-admin-b",
        password_hash="synthetic-not-a-credential",
        role="admin",
    )
    provider_a = Provider(tenant_id=tenant_a.id, name="SYNTHETIC Specialist A", active=True)
    provider_b = Provider(tenant_id=tenant_b.id, name="SYNTHETIC Specialist B", active=True)
    db_session.add_all([admin_a1, admin_a2, admin_b, provider_a, provider_b])
    db_session.flush()

    account_a = SmsAccount(
        tenant_id=tenant_a.id,
        provider_id=provider_a.id,
        transport_type="simulator",
        display_name="SYNTHETIC Push Line A",
        sender_address="+61000000401",
        is_enabled=True,
    )
    account_b = SmsAccount(
        tenant_id=tenant_b.id,
        provider_id=provider_b.id,
        transport_type="simulator",
        display_name="SYNTHETIC Push Line B",
        sender_address="+61000000402",
        is_enabled=True,
    )
    client_a = Client(
        tenant_id=tenant_a.id,
        name="SYNTHETIC Secret Guest Alice",
        phone="+61000000501",
        email="synthetic-secret-alice@example.invalid",
        active=True,
    )
    client_b = Client(
        tenant_id=tenant_b.id,
        name="SYNTHETIC Secret Guest Bob",
        phone="+61000000502",
        email="synthetic-secret-bob@example.invalid",
        active=True,
    )
    service_a = Service(
        tenant_id=tenant_a.id,
        name="SYNTHETIC Facial A",
        duration=45,
        price=120.0,
        active=True,
    )
    service_b = Service(
        tenant_id=tenant_b.id,
        name="SYNTHETIC Massage B",
        duration=60,
        price=150.0,
        active=True,
    )
    db_session.add_all([account_a, account_b, client_a, client_b, service_a, service_b])
    db_session.flush()

    booking_a = Booking(
        tenant_id=tenant_a.id,
        client_id=client_a.id,
        provider_id=provider_a.id,
        service_id=service_a.id,
        start_time=now + timedelta(hours=1),
        end_time=now + timedelta(hours=2),
        status=BookingStatus.CONFIRMED,
        idempotency_key="synthetic-push-booking-a",
    )
    booking_b = Booking(
        tenant_id=tenant_b.id,
        client_id=client_b.id,
        provider_id=provider_b.id,
        service_id=service_b.id,
        start_time=now + timedelta(hours=1),
        end_time=now + timedelta(hours=2),
        status=BookingStatus.CONFIRMED,
        idempotency_key="synthetic-push-booking-b",
    )
    db_session.add_all([booking_a, booking_b])
    db_session.flush()

    conv_a = SmsConversation(
        tenant_id=tenant_a.id,
        sms_account_id=account_a.id,
        provider_id=provider_a.id,
        client_id=client_a.id,
        customer_address=client_a.phone,
        state="auto-reply",
    )
    conv_b = SmsConversation(
        tenant_id=tenant_b.id,
        sms_account_id=account_b.id,
        provider_id=provider_b.id,
        client_id=client_b.id,
        customer_address=client_b.phone,
        state="auto-reply",
    )
    db_session.add_all([conv_a, conv_b])
    db_session.flush()

    inv_a = create_arrival_session(
        db_session,
        tenant_id=tenant_a.id,
        conversation_id=conv_a.id,
        booking_id=booking_a.id,
    )
    inv_b = create_arrival_session(
        db_session,
        tenant_id=tenant_b.id,
        conversation_id=conv_b.id,
        booking_id=booking_b.id,
    )
    db_session.commit()

    return {
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "admin_a1": admin_a1,
        "admin_a2": admin_a2,
        "admin_b": admin_b,
        "client_a": client_a,
        "booking_a": booking_a,
        "booking_b": booking_b,
        "session_a": inv_a.session,
        "token_a": inv_a.token,
        "session_b": inv_b.session,
        "token_b": inv_b.token,
    }


def test_web_push_fails_closed_when_vapid_unset(client, signaling_data, monkeypatch):
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "")
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "")
    headers = _staff_headers(signaling_data["tenant_a"], signaling_data["admin_a1"])

    resp_key = client.get("/api/admin/push/vapid-public-key", headers=headers)
    assert resp_key.status_code == 503

    resp_sub = client.post(
        "/api/admin/push/subscribe",
        headers=headers,
        json={
            "endpoint": "https://push.example.invalid/sub/fail-closed",
            "keys": {"p256dh": "synthetic-p256dh", "auth": "synthetic-auth"},
        },
    )
    assert resp_sub.status_code == 503

    resp_test = client.post("/api/admin/push/test", headers=headers)
    assert resp_test.status_code == 503


def test_web_push_subscription_isolation_and_revocation(client, db_session, signaling_data, monkeypatch):
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "SYNTHETIC_VAPID_PUBLIC_KEY")
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "SYNTHETIC_VAPID_PRIVATE_KEY")
    monkeypatch.setattr(settings, "VAPID_SUBJECT", "mailto:synthetic@example.invalid")

    headers_a1 = _staff_headers(signaling_data["tenant_a"], signaling_data["admin_a1"])
    headers_a2 = _staff_headers(signaling_data["tenant_a"], signaling_data["admin_a2"])
    headers_b = _staff_headers(signaling_data["tenant_b"], signaling_data["admin_b"])

    key_resp = client.get("/api/admin/push/vapid-public-key", headers=headers_a1)
    assert key_resp.status_code == 200
    assert key_resp.json() == {"public_key": "SYNTHETIC_VAPID_PUBLIC_KEY"}

    endpoint = "https://push.example.invalid/sub/user-a1"
    sub_resp = client.post(
        "/api/admin/push/subscribe",
        headers=headers_a1,
        json={
            "endpoint": endpoint,
            "keys": {"p256dh": "p256dh-v1", "auth": "auth-v1"},
        },
    )
    assert sub_resp.status_code == 201
    sub_id = sub_resp.json()["id"]

    # Idempotent upsert updates same row for same (tenant_id, user_id, endpoint_hash)
    sub_resp2 = client.post(
        "/api/admin/push/subscribe",
        headers=headers_a1,
        json={
            "endpoint": endpoint,
            "keys": {"p256dh": "p256dh-v2", "auth": "auth-v2"},
        },
    )
    assert sub_resp2.status_code == 201
    assert sub_resp2.json()["id"] == sub_id

    # Another user in same tenant or different tenant cannot revoke admin_a1's subscription
    rev_a2 = client.request(
        "DELETE",
        "/api/admin/push/subscribe",
        headers=headers_a2,
        json={"endpoint": endpoint},
    )
    assert rev_a2.status_code == 200
    assert rev_a2.json() == {"revoked": False}

    rev_b = client.request(
        "DELETE",
        "/api/admin/push/subscribe",
        headers=headers_b,
        json={"endpoint": endpoint},
    )
    assert rev_b.status_code == 200
    assert rev_b.json() == {"revoked": False}

    # admin_a2 has no active subscription -> 404 on /test
    test_a2 = client.post("/api/admin/push/test", headers=headers_a2)
    assert test_a2.status_code == 404

    # Owner can revoke their own subscription
    rev_owner = client.request(
        "DELETE",
        "/api/admin/push/subscribe",
        headers=headers_a1,
        json={"endpoint": endpoint},
    )
    assert rev_owner.status_code == 200
    assert rev_owner.json() == {"revoked": True}

    stored = db_session.query(WebPushSubscription).filter(WebPushSubscription.id == sub_id).one()
    assert stored.is_active is False


def test_web_push_410_gone_auto_deactivation_and_transient_failure(
    client, db_session, signaling_data, monkeypatch
):
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "SYNTHETIC_VAPID_PUBLIC_KEY")
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "SYNTHETIC_VAPID_PRIVATE_KEY")

    headers_a1 = _staff_headers(signaling_data["tenant_a"], signaling_data["admin_a1"])
    gone_endpoint = "https://push.example.invalid/sub/gone-410"
    flaky_endpoint = "https://push.example.invalid/sub/flaky-500"

    r1 = client.post(
        "/api/admin/push/subscribe",
        headers=headers_a1,
        json={"endpoint": gone_endpoint, "keys": {"p256dh": "k1", "auth": "a1"}},
    )
    r2 = client.post(
        "/api/admin/push/subscribe",
        headers=headers_a1,
        json={"endpoint": flaky_endpoint, "keys": {"p256dh": "k2", "auth": "a2"}},
    )
    assert r1.status_code == 201 and r2.status_code == 201

    def fake_webpush(**kwargs):
        ep = kwargs["subscription_info"]["endpoint"]
        if ep == gone_endpoint:
            raise WebPushException("Gone", response=SimpleNamespace(status_code=410))
        raise WebPushException("Server Error", response=SimpleNamespace(status_code=500))

    monkeypatch.setattr(web_push_service, "webpush", fake_webpush)

    test_resp = client.post("/api/admin/push/test", headers=headers_a1)
    assert test_resp.status_code == 200
    body = test_resp.json()
    assert body == {"attempted": 2, "sent": 0, "deactivated": 1, "failed": 1}

    db_session.expire_all()
    gone_row = db_session.query(WebPushSubscription).filter(WebPushSubscription.id == r1.json()["id"]).one()
    flaky_row = db_session.query(WebPushSubscription).filter(WebPushSubscription.id == r2.json()["id"]).one()
    assert gone_row.is_active is False
    assert flaky_row.is_active is True
    assert flaky_row.failed_count == 1


def test_outbox_arrival_alert_dispatches_sse_and_pii_free_web_push(
    db_session, signaling_data, monkeypatch
):
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "SYNTHETIC_VAPID_PUBLIC_KEY")
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "SYNTHETIC_VAPID_PRIVATE_KEY")

    tenant_a = signaling_data["tenant_a"]
    admin_a1 = signaling_data["admin_a1"]
    session_a = signaling_data["session_a"]
    booking_a = signaling_data["booking_a"]
    client_a = signaling_data["client_a"]

    web_push_service.upsert_subscription(
        db_session,
        tenant_id=tenant_a.id,
        user_id=admin_a1.id,
        endpoint="https://push.example.invalid/sub/outbox-active",
        p256dh="synthetic-p256dh",
        auth="synthetic-auth",
    )

    outbox_event = OutboxEvent(
        tenant_id=tenant_a.id,
        type="arrival.alert",
        payload=json.dumps(
            {
                "arrival_session_id": session_a.id,
                "booking_id": booking_a.id,
                "alert_sequence": 2,
            }
        ),
        status="PENDING",
        processed=False,
        idempotency_key=f"arrival-alert:{session_a.id}:2",
    )
    db_session.add(outbox_event)
    db_session.commit()

    captured_pushes: list[dict] = []

    def fake_webpush(**kwargs):
        captured_pushes.append(json.loads(kwargs["data"]))
        return SimpleNamespace(status_code=201)

    monkeypatch.setattr(web_push_service, "webpush", fake_webpush)

    async def _run():
        async with arrival_event_broker.subscribe_tenant(tenant_a.id) as queue:
            await process_pending_outbox_events(db=db_session)
            event_type, event_data = await asyncio.wait_for(queue.get(), timeout=2.0)
            return event_type, event_data

    event_type, event_data = asyncio.run(_run())

    db_session.refresh(outbox_event)
    assert outbox_event.status == OUTBOX_STATUS_SUCCEEDED
    assert outbox_event.status != OUTBOX_STATUS_QUARANTINED
    assert outbox_event.processed is True

    assert event_type == "arrival_alert"
    assert event_data == {
        "arrival_session_id": session_a.id,
        "booking_id": booking_a.id,
        "alert_sequence": 2,
    }

    assert len(captured_pushes) == 1
    push_json = json.dumps(captured_pushes[0])
    assert captured_pushes[0]["arrival_session_id"] == session_a.id
    assert captured_pushes[0]["booking_id"] == booking_a.id
    # Strictly PII-free notification payload
    assert client_a.name not in push_json
    assert client_a.phone not in push_json
    assert client_a.email not in push_json
    assert signaling_data["token_a"] not in push_json


def test_outbox_arrival_alert_retries_when_all_web_push_deliveries_fail_transiently(
    db_session, signaling_data, monkeypatch
):
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "SYNTHETIC_VAPID_PUBLIC_KEY")
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "SYNTHETIC_VAPID_PRIVATE_KEY")

    tenant_a = signaling_data["tenant_a"]
    admin_a1 = signaling_data["admin_a1"]
    session_a = signaling_data["session_a"]
    booking_a = signaling_data["booking_a"]

    sub = web_push_service.upsert_subscription(
        db_session,
        tenant_id=tenant_a.id,
        user_id=admin_a1.id,
        endpoint="https://push.example.invalid/sub/outbox-transient-500",
        p256dh="synthetic-p256dh",
        auth="synthetic-auth",
    )

    outbox_event = OutboxEvent(
        tenant_id=tenant_a.id,
        type="arrival.alert",
        payload=json.dumps(
            {
                "arrival_session_id": session_a.id,
                "booking_id": booking_a.id,
                "alert_sequence": 3,
            }
        ),
        status="PENDING",
        processed=False,
        idempotency_key=f"arrival-alert:{session_a.id}:3",
    )
    db_session.add(outbox_event)
    db_session.commit()

    def fake_failing_webpush(**_kwargs):
        raise WebPushException("Upstream 500", response=SimpleNamespace(status_code=500))

    monkeypatch.setattr(web_push_service, "webpush", fake_failing_webpush)

    asyncio.run(process_pending_outbox_events(db=db_session))

    db_session.expire_all()
    refreshed_event = db_session.query(OutboxEvent).filter(OutboxEvent.id == outbox_event.id).one()
    refreshed_sub = db_session.query(WebPushSubscription).filter(WebPushSubscription.id == sub.id).one()

    assert refreshed_event.status == "RETRY"
    assert refreshed_event.processed is False
    assert refreshed_event.retry_count == 1
    assert refreshed_sub.is_active is True
    assert refreshed_sub.failed_count == 1


def test_webrtc_call_signaling_cap_and_tenant_isolation(client, db_session, signaling_data):
    headers_a1 = _staff_headers(signaling_data["tenant_a"], signaling_data["admin_a1"])
    headers_b = _staff_headers(signaling_data["tenant_b"], signaling_data["admin_b"])
    token_a = signaling_data["token_a"]
    session_a = signaling_data["session_a"]

    # Customer posts WebRTC offer via X-Arrival-Token header
    offer_resp = client.post(
        "/api/public/arrival/call/signal",
        headers={"X-Arrival-Token": token_a},
        json={
            "call_id": "call-synthetic-001",
            "signal_type": "offer",
            "payload": json.dumps({"type": "offer", "sdp": "v=0\r\no=- 0 0 IN IP4 127.0.0.1\r\n"}),
        },
    )
    assert offer_resp.status_code == 201
    offer_body = offer_resp.json()
    assert offer_body["sender_role"] == "customer"
    assert offer_body["signal_type"] == "offer"
    assert offer_body["arrival_session_id"] == session_a.id

    # Staff in tenant A posts WebRTC answer
    answer_resp = client.post(
        f"/api/admin/sms/arrivals/{session_a.id}/call/signal",
        headers=headers_a1,
        json={
            "call_id": "call-synthetic-001",
            "signal_type": "answer",
            "payload": json.dumps({"type": "answer", "sdp": "v=0\r\no=- 1 1 IN IP4 127.0.0.1\r\n"}),
        },
    )
    assert answer_resp.status_code == 201
    assert answer_resp.json()["sender_role"] == "staff"

    # Cross-tenant staff cannot signal tenant A's arrival session
    cross_resp = client.post(
        f"/api/admin/sms/arrivals/{session_a.id}/call/signal",
        headers=headers_b,
        json={
            "call_id": "call-synthetic-001",
            "signal_type": "hangup",
            "payload": "{}",
        },
    )
    assert cross_resp.status_code == 404

    # Enforce 100 KB payload cap on both public and admin signaling endpoints
    oversized = "x" * (ARRIVAL_SIGNAL_MAX_BYTES + 1)
    pub_big = client.post(
        "/api/public/arrival/call/signal",
        headers={"X-Arrival-Token": token_a},
        json={
            "call_id": "call-synthetic-big",
            "signal_type": "offer",
            "payload": oversized,
        },
    )
    assert pub_big.status_code == 413

    staff_big = client.post(
        f"/api/admin/sms/arrivals/{session_a.id}/call/signal",
        headers=headers_a1,
        json={
            "call_id": "call-synthetic-big",
            "signal_type": "answer",
            "payload": oversized,
        },
    )
    assert staff_big.status_code == 413

    # Verify DB persistence count (only the 2 valid signals)
    persisted = (
        db_session.query(SmsArrivalCallSignal)
        .filter(SmsArrivalCallSignal.arrival_session_id == session_a.id)
        .all()
    )
    assert len(persisted) == 2


def test_sse_broker_tenant_and_session_isolation_and_formatting():
    frame = format_sse_event("arrival_alert", {"booking_id": 42}, event_id="evt-1")
    assert "id: evt-1\n" in frame
    assert "event: arrival_alert\n" in frame
    assert 'data: {"booking_id":42}\n\n' in frame
    assert format_sse_keepalive() == ": keepalive\n\n"

    async def _run():
        async with arrival_event_broker.subscribe_tenant(101) as q_t1, arrival_event_broker.subscribe_tenant(
            202
        ) as q_t2, arrival_event_broker.subscribe_session(55) as q_s1:
            arrival_event_broker.publish_tenant_event(101, "arrival_checked_in", {"arrival_session_id": 55})
            arrival_event_broker.publish_session_event(55, "call_signal", {"call_id": "c1", "signal_type": "offer"})

            t1_evt = await asyncio.wait_for(q_t1.get(), timeout=1.0)
            s1_evt = await asyncio.wait_for(q_s1.get(), timeout=1.0)
            assert t1_evt == ("arrival_checked_in", {"arrival_session_id": 55})
            assert s1_evt == ("call_signal", {"call_id": "c1", "signal_type": "offer"})
            assert q_t2.empty()

    asyncio.run(_run())
