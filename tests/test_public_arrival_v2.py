"""Synthetic, no-send tests for Native Arrival v2 (public page API, chat, concierge, admin)."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.booking import Booking
from app.models.client import Client
from app.models.location import Location
from app.models.provider import Provider
from app.models.service import Service
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalMessage
from app.models.sms_conversation import SmsConversation
from app.models.tenant import Tenant
from app.models.user import User
from app.services.sms import arrival_concierge_service
from app.services.sms.arrival_service import (
    create_arrival_session,
    process_arrival_lifecycle_tick,
)


def _staff_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }


@pytest.fixture
def arrival_v2_data(db_session):
    """Create isolated labelled synthetic tenants and bookings for Arrival v2 tests."""

    now = datetime.now(timezone.utc)
    tenant_a = Tenant(name="SYNTHETIC Arrival V2 Studio A", subdomain="synthetic-arrival-v2-a")
    tenant_b = Tenant(name="SYNTHETIC Arrival V2 Studio B", subdomain="synthetic-arrival-v2-b")
    db_session.add_all([tenant_a, tenant_b])
    db_session.flush()

    admin_a = User(
        tenant_id=tenant_a.id,
        login="synthetic-arrival-v2-admin-a",
        password_hash="synthetic-not-a-credential",
        role="admin",
    )
    admin_b = User(
        tenant_id=tenant_b.id,
        login="synthetic-arrival-v2-admin-b",
        password_hash="synthetic-not-a-credential",
        role="admin",
    )
    provider_a = Provider(tenant_id=tenant_a.id, name="SYNTHETIC Specialist A", active=True)
    provider_b = Provider(tenant_id=tenant_b.id, name="SYNTHETIC Specialist B", active=True)
    location_a = Location(tenant_id=tenant_a.id, name="SYNTHETIC Suite 4A", active=True)
    db_session.add_all([admin_a, admin_b, provider_a, provider_b, location_a])
    db_session.flush()

    account_a = SmsAccount(
        tenant_id=tenant_a.id,
        provider_id=provider_a.id,
        transport_type="simulator",
        display_name="SYNTHETIC Line A",
        sender_address="+61000000201",
        is_enabled=True,
    )
    account_b = SmsAccount(
        tenant_id=tenant_b.id,
        provider_id=provider_b.id,
        transport_type="simulator",
        display_name="SYNTHETIC Line B",
        sender_address="+61000000202",
        is_enabled=True,
    )
    client_a = Client(
        tenant_id=tenant_a.id,
        name="SYNTHETIC Guest A",
        phone="+61000000301",
        email="synthetic-guest-a@example.invalid",
        active=True,
    )
    client_b = Client(
        tenant_id=tenant_b.id,
        name="SYNTHETIC Guest B",
        phone="+61000000302",
        email="synthetic-guest-b@example.invalid",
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
        location_id=location_a.id,
        start_time=now + timedelta(minutes=10),
        end_time=now + timedelta(minutes=55),
        status=BookingStatus.CONFIRMED,
        idempotency_key="synthetic-arrival-v2-booking-a",
    )
    booking_a_extra = Booking(
        tenant_id=tenant_a.id,
        client_id=client_a.id,
        provider_id=provider_a.id,
        service_id=service_a.id,
        location_id=location_a.id,
        start_time=now + timedelta(hours=3),
        end_time=now + timedelta(hours=3, minutes=45),
        status=BookingStatus.CONFIRMED,
        idempotency_key="synthetic-arrival-v2-booking-a-extra",
    )
    booking_b = Booking(
        tenant_id=tenant_b.id,
        client_id=client_b.id,
        provider_id=provider_b.id,
        service_id=service_b.id,
        start_time=now + timedelta(hours=2),
        end_time=now + timedelta(hours=3),
        status=BookingStatus.CONFIRMED,
        idempotency_key="synthetic-arrival-v2-booking-b",
    )
    db_session.add_all([booking_a, booking_a_extra, booking_b])
    db_session.flush()

    conversation_a = SmsConversation(
        tenant_id=tenant_a.id,
        provider_id=provider_a.id,
        sms_account_id=account_a.id,
        client_id=client_a.id,
        customer_address="+61000000301",
        state="auto-reply",
    )
    conversation_b = SmsConversation(
        tenant_id=tenant_b.id,
        provider_id=provider_b.id,
        sms_account_id=account_b.id,
        client_id=client_b.id,
        customer_address="+61000000302",
        state="auto-reply",
    )
    db_session.add_all([conversation_a, conversation_b])
    db_session.flush()

    invitation_a = create_arrival_session(
        db_session,
        tenant_id=tenant_a.id,
        conversation_id=conversation_a.id,
        booking_id=booking_a.id,
        now=now,
    )
    db_session.commit()
    return {
        "now": now,
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "admin_a": admin_a,
        "admin_b": admin_b,
        "client_a": client_a,
        "booking_a": booking_a,
        "booking_a_extra": booking_a_extra,
        "booking_b": booking_b,
        "conversation_a": conversation_a,
        "invitation_a": invitation_a,
    }


def test_public_session_header_auth_and_pii_minimization(client, arrival_v2_data):
    inv = arrival_v2_data["invitation_a"]
    missing = client.get("/api/public/arrival/session")
    assert missing.status_code == 404

    invalid = client.get(
        "/api/public/arrival/session",
        headers={"X-Arrival-Token": "synthetic-invalid-token-value-1234567890"},
    )
    assert invalid.status_code == 404
    assert "synthetic-invalid-token-value-1234567890" not in invalid.text

    resp = client.get(
        "/api/public/arrival/session",
        headers={"X-Arrival-Token": inv.token},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["business_name"] == "SYNTHETIC Arrival V2 Studio A"
    assert body["service_name"] == "SYNTHETIC Facial A"
    assert body["provider_name"] == "SYNTHETIC Specialist A"
    assert body["location_name"] == "SYNTHETIC Suite 4A"
    assert body["state"] == "invited"
    assert body["concierge_enabled"] is True
    assert body["messages"] == []

    forbidden_keys = {
        "token",
        "client_phone",
        "client_email",
        "tenant_id",
        "booking_id",
        "conversation_id",
    }
    assert forbidden_keys.isdisjoint(body.keys())
    serialized = json.dumps(body)
    assert inv.token not in serialized
    assert arrival_v2_data["client_a"].phone not in serialized
    assert arrival_v2_data["client_a"].email not in serialized


def test_public_arrive_via_header_is_idempotent(client, arrival_v2_data):
    inv = arrival_v2_data["invitation_a"]
    first = client.post(
        "/api/public/arrival/arrive",
        headers={"X-Arrival-Token": inv.token},
    )
    second = client.post(
        "/api/public/arrival/arrive",
        headers={"X-Arrival-Token": inv.token},
    )
    assert first.status_code == 200
    assert first.json()["status"] == "arrived"
    assert second.status_code == 200
    assert second.json()["status"] == "already_arrived"


def test_concierge_fails_closed_when_openai_key_missing(
    client, db_session, arrival_v2_data, monkeypatch
):
    inv = arrival_v2_data["invitation_a"]
    monkeypatch.setattr(arrival_concierge_service.settings, "OPENAI_API_KEY", "")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    # Chat is gated until check-in by default
    blocked = client.post(
        "/api/public/arrival/messages",
        headers={"X-Arrival-Token": inv.token},
        json={"body": "Where should I park?"},
    )
    assert blocked.status_code == 403

    # Check in first
    arrive_resp = client.post(
        "/api/public/arrival/arrive",
        headers={"X-Arrival-Token": inv.token},
    )
    assert arrive_resp.status_code == 200

    resp = client.post(
        "/api/public/arrival/messages",
        headers={"X-Arrival-Token": inv.token},
        json={"body": "Where should I park?"},
    )
    assert resp.status_code == 201
    assert resp.json()["concierge_status"] == "scheduled"

    # Run debounced lifecycle tick after delay -> fails closed with zero synthetic fallback prose
    tick_stats = asyncio.run(
        process_arrival_lifecycle_tick(
            db_session, now=datetime.now(timezone.utc) + timedelta(seconds=60)
        )
    )
    assert tick_stats["concierge_failed"] == 1
    assert tick_stats["concierge_replied"] == 0

    rows = (
        db_session.query(SmsArrivalMessage)
        .filter(SmsArrivalMessage.arrival_session_id == inv.session.id)
        .order_by(SmsArrivalMessage.id.asc())
        .all()
    )
    assert len(rows) == 1
    assert rows[0].sender_type == "customer"
    assert rows[0].body == "Where should I park?"


def test_concierge_fails_closed_when_openai_raises(
    client, db_session, arrival_v2_data, monkeypatch
):
    inv = arrival_v2_data["invitation_a"]
    monkeypatch.setattr(arrival_concierge_service.settings, "OPENAI_API_KEY", "sk-synthetic-test")

    async def _failing_post(self, *args, **kwargs):
        raise httpx.ConnectError("Synthetic upstream timeout")

    monkeypatch.setattr(httpx.AsyncClient, "post", _failing_post)

    assert (
        client.post(
            "/api/public/arrival/arrive",
            headers={"X-Arrival-Token": inv.token},
        ).status_code
        == 200
    )

    resp = client.post(
        "/api/public/arrival/messages",
        headers={"X-Arrival-Token": inv.token},
        json={"body": "I am outside the main door."},
    )
    assert resp.status_code == 201
    assert resp.json()["concierge_status"] == "scheduled"

    tick_stats = asyncio.run(
        process_arrival_lifecycle_tick(
            db_session, now=datetime.now(timezone.utc) + timedelta(seconds=60)
        )
    )
    assert tick_stats["concierge_failed"] == 1
    assert tick_stats["concierge_replied"] == 0

    rows = (
        db_session.query(SmsArrivalMessage)
        .filter(SmsArrivalMessage.arrival_session_id == inv.session.id)
        .all()
    )
    assert len(rows) == 1
    assert rows[0].sender_type == "customer"


def test_concierge_live_reply_and_staff_takeover_pauses_concierge(
    client, db_session, arrival_v2_data, monkeypatch
):
    inv = arrival_v2_data["invitation_a"]
    monkeypatch.setattr(arrival_concierge_service.settings, "OPENAI_API_KEY", "sk-synthetic-test")

    class _FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "model": "gpt-4o-mini",
                "choices": [
                    {
                        "message": {
                            "content": "Got your message! I'll send you my room details for Suite 4A in just a moment."
                        }
                    }
                ],
                "usage": {"total_tokens": 42},
            }

    async def _ok_post(self, *args, **kwargs):
        return _FakeResponse()

    monkeypatch.setattr(httpx.AsyncClient, "post", _ok_post)

    assert (
        client.post(
            "/api/public/arrival/arrive",
            headers={"X-Arrival-Token": inv.token},
        ).status_code
        == 200
    )

    first = client.post(
        "/api/public/arrival/messages",
        headers={"X-Arrival-Token": inv.token},
        json={"body": "Just parked, where is Suite 4A?"},
    )
    assert first.status_code == 201
    data = first.json()
    assert data["concierge_status"] == "scheduled"
    assert data["customer_message"]["sender_type"] == "customer"

    # Run debounced lifecycle tick -> generates live first-person concierge reply
    tick_stats = asyncio.run(
        process_arrival_lifecycle_tick(
            db_session, now=datetime.now(timezone.utc) + timedelta(seconds=60)
        )
    )
    assert tick_stats["concierge_replied"] == 1

    # Incremental public message polling
    after_customer = client.get(
        f"/api/public/arrival/messages?after_id={data['customer_message']['id']}",
        headers={"X-Arrival-Token": inv.token},
    )
    assert after_customer.status_code == 200
    assert len(after_customer.json()) == 1
    assert after_customer.json()[0]["sender_type"] == "concierge"
    assert "Suite 4A" in after_customer.json()[0]["body"]

    # Staff reply pauses AI concierge and dispatches outbound SMS
    headers_a = _staff_headers(arrival_v2_data["tenant_a"], arrival_v2_data["admin_a"])
    staff_reply = client.post(
        f"/api/admin/sms/arrivals/{inv.session.id}/messages",
        headers=headers_a,
        json={"body": "Opening the front door for you now!"},
    )
    assert staff_reply.status_code == 201
    assert staff_reply.json()["concierge_enabled"] is False
    assert staff_reply.json()["sms_dispatched"] is True
    assert staff_reply.json()["message"]["sender_type"] == "staff"

    # Subsequent customer message does NOT schedule or invoke OpenAI
    monkeypatch.setattr(arrival_concierge_service.settings, "OPENAI_API_KEY", "")
    follow_up = client.post(
        "/api/public/arrival/messages",
        headers={"X-Arrival-Token": inv.token},
        json={"body": "Thank you, walking up now!"},
    )
    assert follow_up.status_code == 201
    assert follow_up.json()["concierge_status"] == "disabled"
    assert follow_up.json()["concierge_reply"] is None


def test_admin_create_and_detail_tenant_isolation(client, arrival_v2_data):
    headers_a = _staff_headers(arrival_v2_data["tenant_a"], arrival_v2_data["admin_a"])
    headers_b = _staff_headers(arrival_v2_data["tenant_b"], arrival_v2_data["admin_b"])

    # Create arrival session for extra booking via authenticated admin endpoint
    created = client.post(
        "/api/admin/sms/arrivals",
        headers=headers_a,
        json={"booking_id": arrival_v2_data["booking_a_extra"].id},
    )
    assert created.status_code == 201
    created_body = created.json()
    assert created_body["booking_id"] == arrival_v2_data["booking_a_extra"].id
    assert created_body["invitation_path"].startswith("/arrive#")

    # Cross-tenant detail and reply MUST fail closed with 404
    cross_detail = client.get(
        f"/api/admin/sms/arrivals/{created_body['arrival_id']}",
        headers=headers_b,
    )
    assert cross_detail.status_code == 404

    cross_reply = client.post(
        f"/api/admin/sms/arrivals/{created_body['arrival_id']}/messages",
        headers=headers_b,
        json={"body": "Unauthorized cross-tenant reply"},
    )
    assert cross_reply.status_code == 404

    # Same-tenant detail returns authenticated view without raw token
    detail = client.get(
        f"/api/admin/sms/arrivals/{created_body['arrival_id']}",
        headers=headers_a,
    )
    assert detail.status_code == 200
    detail_body = detail.json()
    assert detail_body["client_name"] == "SYNTHETIC Guest A"
    assert detail_body["service_name"] == "SYNTHETIC Facial A"
    assert detail_body["location_name"] == "SYNTHETIC Suite 4A"
    assert "token" not in detail_body
    raw_token = created_body["invitation_path"].split("#", 1)[1]
    assert raw_token not in json.dumps(detail_body)


def test_public_message_max_length_enforced(client, arrival_v2_data):
    inv = arrival_v2_data["invitation_a"]
    resp = client.post(
        "/api/public/arrival/messages",
        headers={"X-Arrival-Token": inv.token},
        json={"body": "x" * 2001},
    )
    assert resp.status_code == 422


def test_concierge_and_workflow_model_resolution_normalizes_live_aliases(monkeypatch):
    from app.services.booking import appointment_workflow_service

    monkeypatch.setattr(
        arrival_concierge_service.settings,
        "BUSINESS_ASSISTANT_TEXT_MODEL",
        "gpt-6.1-terra",
    )
    monkeypatch.setattr(
        appointment_workflow_service.settings,
        "BUSINESS_ASSISTANT_TEXT_MODEL",
        "gpt-6.1-terra",
    )
    assert arrival_concierge_service._resolve_concierge_model() == "gpt-4o"
    assert appointment_workflow_service._resolve_workflow_model() == "gpt-4o"

    monkeypatch.setattr(
        arrival_concierge_service.settings,
        "BUSINESS_ASSISTANT_TEXT_MODEL",
        "",
    )
    monkeypatch.setattr(
        appointment_workflow_service.settings,
        "BUSINESS_ASSISTANT_TEXT_MODEL",
        "",
    )
    assert (
        arrival_concierge_service._resolve_concierge_model()
        == arrival_concierge_service.DEFAULT_CONCIERGE_MODEL
    )
    assert (
        appointment_workflow_service._resolve_workflow_model()
        == appointment_workflow_service.DEFAULT_WORKFLOW_MODEL
    )


def test_concierge_http_status_error_logs_model_and_status_without_pii_and_fails_closed(
    db_session, arrival_v2_data, monkeypatch, caplog
):
    from app.services.sms.arrival_service import ScopedArrival

    inv = arrival_v2_data["invitation_a"]
    account_a = db_session.get(
        SmsAccount, arrival_v2_data["conversation_a"].sms_account_id
    )
    scoped = ScopedArrival(
        session=inv.session,
        booking=arrival_v2_data["booking_a"],
        conversation=arrival_v2_data["conversation_a"],
        account=account_a,
    )
    monkeypatch.setattr(
        arrival_concierge_service.settings,
        "OPENAI_API_KEY",
        "sk-synthetic-concierge-test-key",
    )
    monkeypatch.setattr(
        arrival_concierge_service.settings,
        "BUSINESS_ASSISTANT_TEXT_MODEL",
        "gpt-6.1-terra",
    )

    secret_body_marker = "SECRET_RESPONSE_BODY_SHOULD_NOT_BE_LOGGED"
    captured_payloads = []

    async def _error_post(self, url, *, json=None, headers=None, **kwargs):
        captured_payloads.append(json)
        req = httpx.Request("POST", url)
        resp = httpx.Response(404, request=req, text=secret_body_marker)
        raise httpx.HTTPStatusError("Not Found", request=req, response=resp)

    monkeypatch.setattr(httpx.AsyncClient, "post", _error_post)

    with caplog.at_level("WARNING", logger=arrival_concierge_service.__name__):
        with pytest.raises(arrival_concierge_service.ConciergeUnavailableError):
            asyncio.run(
                arrival_concierge_service.generate_concierge_reply(
                    db_session,
                    scoped=scoped,
                    customer_message="SYNTHETIC_CUSTOMER_PII_MESSAGE",
                )
            )

    assert len(captured_payloads) == 1
    assert captured_payloads[0]["model"] == "gpt-4o"
    assert captured_payloads[0]["max_tokens"] == 180
    assert captured_payloads[0]["temperature"] == 0.4

    log_text = "\n".join(record.getMessage() for record in caplog.records)
    assert "arrival_concierge_provider_error" in log_text
    assert "model=gpt-4o" in log_text
    assert "status_code=404" in log_text
    assert secret_body_marker not in log_text
    assert "SYNTHETIC_CUSTOMER_PII_MESSAGE" not in log_text
    assert "sk-synthetic-concierge-test-key" not in log_text


def test_concierge_reasoning_model_uses_max_completion_tokens_and_omits_temperature(
    db_session, arrival_v2_data, monkeypatch
):
    from app.services.sms.arrival_service import ScopedArrival

    inv = arrival_v2_data["invitation_a"]
    account_a = db_session.get(
        SmsAccount, arrival_v2_data["conversation_a"].sms_account_id
    )
    scoped = ScopedArrival(
        session=inv.session,
        booking=arrival_v2_data["booking_a"],
        conversation=arrival_v2_data["conversation_a"],
        account=account_a,
    )
    monkeypatch.setattr(
        arrival_concierge_service.settings,
        "OPENAI_API_KEY",
        "sk-synthetic-concierge-test-key",
    )
    monkeypatch.setattr(
        arrival_concierge_service.settings,
        "BUSINESS_ASSISTANT_TEXT_MODEL",
        "gpt-5-mini",
    )

    captured_payloads = []

    class _OkResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "model": "gpt-5-mini",
                "choices": [{"message": {"content": "I got your message and will reply shortly."}}],
            }

    async def _ok_post(self, url, *, json=None, headers=None, **kwargs):
        captured_payloads.append(json)
        return _OkResp()

    monkeypatch.setattr(httpx.AsyncClient, "post", _ok_post)

    reply, meta = asyncio.run(
        arrival_concierge_service.generate_concierge_reply(
            db_session,
            scoped=scoped,
            customer_message="Arrived outside",
        )
    )
    assert "reply shortly" in reply
    assert meta["model"] == "gpt-5-mini"
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["max_completion_tokens"] == 180
    assert "max_tokens" not in captured_payloads[0]
    assert "temperature" not in captured_payloads[0]
