"""Batch B2 P0 regression tests: monotonic Redis SSE IDs, active alert/call replay,
and PII-free ``new_booking`` + ``calendar_refresh`` SSE emissions across booking writes.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace
import uuid

from fastapi import HTTPException
import pytest
from redis.exceptions import RedisError

from app.api.routers import mobile_app
from app.api.routers.mobile_app import (
    _build_tenant_snapshot,
    _next_sse_event_id,
    stream_mobile_events,
)
from app.core.config import settings
from app.core.redis import format_key
from app.core.security import create_access_token, get_password_hash
from app.models.booking import Booking
from app.models.client import Client
from app.models.provider import Provider
from app.models.service import Service
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalCallSession
from app.models.sms_conversation import SmsConversation
from app.models.tenant import Tenant
from app.models.user import User
from app.services.booking.conversational_booking_service import (
    confirm_sms_booking_proposal,
    propose_sms_booking,
)
from app.services.sms.arrival_event_broker import arrival_event_broker
from app.services.sms.arrival_service import (
    create_arrival_session_for_booking,
    mark_customer_arrived,
)


def _parse_sse_frame(raw_frame: str) -> dict:
    event_id = None
    event_type = None
    data_raw = None
    for line in raw_frame.strip().splitlines():
        if line.startswith("id:"):
            event_id = line[3:].strip()
        elif line.startswith("event:"):
            event_type = line[6:].strip()
        elif line.startswith("data:"):
            data_raw = line[5:].strip()
    return {
        "id": event_id,
        "event": event_type,
        "data": json.loads(data_raw) if data_raw else None,
    }


def _seed_booking_fixture(db_session, suffix: str):
    tenant = Tenant(
        name=f"B2 Tenant {suffix}",
        subdomain=f"b2-{suffix.lower()}-{uuid.uuid4().hex[:6]}",
        status="active",
        timezone="UTC",
    )
    db_session.add(tenant)
    db_session.flush()

    user = User(
        tenant_id=tenant.id,
        login=f"admin-{suffix}@example.test",
        email=f"admin-{suffix}@example.test",
        password_hash=get_password_hash("BatchB2Pass123!"),
        role="owner",
        is_active=True,
    )
    provider = Provider(tenant_id=tenant.id, name=f"Provider {suffix}", active=True)
    service = Service(
        tenant_id=tenant.id,
        name=f"Service {suffix}",
        duration=60,
        price=120.0,
        active=True,
    )
    client_row = Client(
        tenant_id=tenant.id,
        name="Secret Customer Name",
        email="secret-customer@example.test",
        phone="+61499888777",
        active=True,
    )
    db_session.add_all([user, provider, service, client_row])
    db_session.commit()
    db_session.refresh(tenant)
    db_session.refresh(user)
    db_session.refresh(provider)
    db_session.refresh(service)
    db_session.refresh(client_row)

    token = create_access_token(
        {
            "sub": str(user.id),
            "role": user.role,
            "provider_id": user.provider_id,
            "tenant_id": tenant.id,
        }
    )
    return tenant, user, provider, service, client_row, token


class _FakeRequest:
    def __init__(self, *, disconnect_after: int = 100):
        self._checks = 0
        self._disconnect_after = disconnect_after

    async def is_disconnected(self) -> bool:
        self._checks += 1
        return self._checks > self._disconnect_after


class _FakeAsyncRedis:
    def __init__(self):
        self.counts: dict[str, int] = {}

    async def incr(self, key: str) -> int:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key]


def test_mobile_sse_monotonic_redis_ids_and_active_replay(db_session, monkeypatch):
    tenant, user, provider, service, client_row, _token = _seed_booking_fixture(
        db_session, "replay"
    )
    now = datetime.now(timezone.utc)

    booking = Booking(
        tenant_id=tenant.id,
        client_id=client_row.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=now + timedelta(minutes=15),
        end_time=now + timedelta(minutes=75),
        status="CONFIRMED",
    )
    sms_account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name="B2 Line",
        sender_address="+61400111999",
        is_enabled=True,
    )
    db_session.add_all([booking, sms_account])
    db_session.flush()

    conversation = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=sms_account.id,
        client_id=client_row.id,
        customer_address="+61499888777",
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
    invitation.session.booking_end_alarm_active = True
    invitation.session.booking_end_alarm_at = now
    invitation.session.booking_end_alarm_acked_at = None

    ringing_call = SmsArrivalCallSession(
        arrival_session_id=invitation.session.id,
        tenant_id=tenant.id,
        caller="customer",
        status="ringing",
        created_at=now,
        updated_at=now,
    )
    ended_call = SmsArrivalCallSession(
        arrival_session_id=invitation.session.id,
        tenant_id=tenant.id,
        caller="customer",
        status="ended",
        ended_at=now,
        created_at=now - timedelta(minutes=5),
        updated_at=now,
    )
    db_session.add_all([ringing_call, ended_call])
    db_session.commit()
    db_session.refresh(ringing_call)

    # Verify snapshot includes activeArrivals, activeEndWarnings, and only ringing activeCalls
    snap = _build_tenant_snapshot(db_session, tenant.id)
    assert len(snap["activeArrivals"]) == 1
    assert len(snap["activeEndWarnings"]) == 1
    assert len(snap["activeCalls"]) == 1
    assert snap["activeCalls"][0]["eventType"] == "incoming_call"
    assert snap["activeCalls"][0]["callId"] == str(ringing_call.id)
    assert snap["activeCalls"][0]["behavior"] == "continuous_until_ack"

    fake_redis = _FakeAsyncRedis()
    monkeypatch.setattr(settings, "REDIS_URL", "redis://127.0.0.1:6380/0")
    monkeypatch.setattr(mobile_app, "get_async_redis_client", lambda: fake_redis)

    async def _collect_initial_and_live():
        req = _FakeRequest(disconnect_after=5)
        resp = await stream_mobile_events(
            request=req,
            tenant=tenant,
            _user=user,
            db=db_session,
        )
        gen = resp.body_iterator
        frames = []
        # 1: snapshot, 2: arrival_activated, 3: booking_end_warning, 4: incoming_call
        for _ in range(4):
            chunk = await gen.__anext__()
            frames.append(_parse_sse_frame(chunk))

        # Publish a live new_booking event and consume frame 5
        arrival_event_broker.publish_tenant_event(
            tenant.id,
            "new_booking",
            {
                "booking_id": booking.id,
                "title": "New Booking Confirmed",
                "bodyLines": [f"Booking #{booking.id} has been scheduled."],
                "deepLinkPath": "/admin/calendar",
            },
        )
        live_chunk = await gen.__anext__()
        frames.append(_parse_sse_frame(live_chunk))
        await gen.aclose()
        return frames

    first_connect_frames = asyncio.run(_collect_initial_and_live())
    assert [f["event"] for f in first_connect_frames] == [
        "snapshot",
        "arrival_activated",
        "booking_end_warning",
        "incoming_call",
        "new_booking",
    ]
    ids_first = [f["id"] for f in first_connect_frames]
    assert all(eid is not None and eid.isdigit() for eid in ids_first)
    assert [int(eid) for eid in ids_first] == [1, 2, 3, 4, 5]
    assert fake_redis.counts[format_key("mobile_sse_seq", tenant_id=tenant.id)] == 5

    # Reconnect: sequence continues strictly monotonically (6, 7, 8, 9)
    async def _collect_reconnect():
        req = _FakeRequest(disconnect_after=1)
        resp = await stream_mobile_events(
            request=req,
            tenant=tenant,
            _user=user,
            db=db_session,
        )
        gen = resp.body_iterator
        frames = []
        for _ in range(4):
            chunk = await gen.__anext__()
            frames.append(_parse_sse_frame(chunk))
        await gen.aclose()
        return frames

    reconnect_frames = asyncio.run(_collect_reconnect())
    assert [f["event"] for f in reconnect_frames] == [
        "snapshot",
        "arrival_activated",
        "booking_end_warning",
        "incoming_call",
    ]
    assert [int(f["id"]) for f in reconnect_frames] == [6, 7, 8, 9]


def test_mobile_sse_fails_closed_when_redis_configured_and_unreachable(
    db_session, monkeypatch
):
    tenant, user, *_rest = _seed_booking_fixture(db_session, "failclosed")

    class _FailingAsyncRedis:
        async def incr(self, _key: str) -> int:
            raise RedisError("connection refused")

    monkeypatch.setattr(settings, "REDIS_URL", "redis://127.0.0.1:6380/0")
    monkeypatch.setattr(mobile_app, "get_async_redis_client", lambda: _FailingAsyncRedis())

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            stream_mobile_events(
                request=_FakeRequest(),
                tenant=tenant,
                _user=user,
                db=db_session,
            )
        )
    assert exc_info.value.status_code == 503


def test_mobile_sse_local_counter_only_when_redis_url_unset(monkeypatch):
    monkeypatch.setattr(settings, "REDIS_URL", "")
    tenant_id = 987654

    seq1 = asyncio.run(_next_sse_event_id(tenant_id))
    seq2 = asyncio.run(_next_sse_event_id(tenant_id))
    seq3 = asyncio.run(_next_sse_event_id(tenant_id))
    assert seq1 < seq2 < seq3
    assert str(seq1).isdigit() and str(seq2).isdigit() and str(seq3).isdigit()


def test_admin_booking_lifecycle_emits_new_booking_and_calendar_refresh_sse(
    client, db_session, monkeypatch
):
    tenant, _user, provider, service, client_row, token = _seed_booking_fixture(
        db_session, "admin-sse"
    )
    published: list[tuple[int, str, dict]] = []
    orig_publish = arrival_event_broker.publish_tenant_event

    def _capture(tid: int, event_type: str, data: dict) -> int:
        published.append((tid, event_type, dict(data)))
        return orig_publish(tid, event_type, data)

    monkeypatch.setattr(arrival_event_broker, "publish_tenant_event", _capture)

    headers = {
        "X-Tenant": tenant.subdomain,
        "Authorization": f"Bearer {token}",
    }
    start = datetime.now(timezone.utc) + timedelta(days=2, hours=2)
    end = start + timedelta(hours=1)

    # 1. Create booking -> new_booking + calendar_refresh (PII-free)
    create_resp = client.post(
        "/api/bookings",
        json={
            "client_id": client_row.id,
            "provider_id": provider.id,
            "service_id": service.id,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
            "status": "PENDING",
        },
        headers=headers,
    )
    assert create_resp.status_code == 200, create_resp.text
    booking_id = create_resp.json()["data"]["id"]

    create_events = [(et, d) for tid, et, d in published if tid == tenant.id]
    assert [et for et, _ in create_events] == ["new_booking", "calendar_refresh"]
    new_booking_payload = create_events[0][1]
    assert new_booking_payload["booking_id"] == booking_id
    assert new_booking_payload["deepLinkPath"] == "/admin/calendar"
    serialized = json.dumps(new_booking_payload)
    assert "Secret Customer Name" not in serialized
    assert "+61499888777" not in serialized
    assert "secret-customer@example.test" not in serialized
    assert create_events[1][1] == {"booking_id": booking_id}

    # 2. Update booking -> calendar_refresh
    published.clear()
    update_resp = client.put(
        f"/api/bookings/{booking_id}",
        json={"notes": "Updated internal note"},
        headers=headers,
    )
    assert update_resp.status_code == 200, update_resp.text
    assert [(et, d) for tid, et, d in published if tid == tenant.id] == [
        ("calendar_refresh", {"booking_id": booking_id})
    ]

    # 3. Confirm booking -> calendar_refresh
    published.clear()
    confirm_resp = client.post(
        f"/api/bookings/{booking_id}/confirm",
        headers=headers,
    )
    assert confirm_resp.status_code == 200, confirm_resp.text
    assert any(
        tid == tenant.id and et == "calendar_refresh" and d == {"booking_id": booking_id}
        for tid, et, d in published
    )

    # 4. Reschedule booking -> calendar_refresh
    published.clear()
    new_start = start + timedelta(hours=3)
    new_end = new_start + timedelta(hours=1)
    resched_resp = client.post(
        f"/api/bookings/{booking_id}/reschedule",
        json={"new_start": new_start.isoformat(), "new_end": new_end.isoformat()},
        headers=headers,
    )
    assert resched_resp.status_code == 200, resched_resp.text
    assert [(et, d) for tid, et, d in published if tid == tenant.id] == [
        ("calendar_refresh", {"booking_id": booking_id})
    ]

    # 5. Cancel booking -> calendar_refresh
    published.clear()
    cancel_resp = client.post(
        f"/api/bookings/{booking_id}/cancel",
        headers=headers,
    )
    assert cancel_resp.status_code == 200, cancel_resp.text
    assert [(et, d) for tid, et, d in published if tid == tenant.id] == [
        ("calendar_refresh", {"booking_id": booking_id})
    ]


def test_public_booking_emits_pii_free_new_booking_and_calendar_refresh_sse(
    client, db_session, monkeypatch
):
    tenant, _user, provider, service, _client_row, _token = _seed_booking_fixture(
        db_session, "pub-sse"
    )
    published: list[tuple[int, str, dict]] = []

    def _capture(tid: int, event_type: str, data: dict) -> int:
        published.append((tid, event_type, dict(data)))
        return 0

    monkeypatch.setattr(arrival_event_broker, "publish_tenant_event", _capture)

    start = datetime.now(timezone.utc) + timedelta(days=3, hours=1)
    end = start + timedelta(hours=1)
    resp = client.post(
        "/api/public/bookings",
        json={
            "provider_id": provider.id,
            "service_id": service.id,
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
            "client_name": "Public Private Guest",
            "client_email": "private-guest@example.test",
            "client_phone": "+61411222333",
        },
        headers={"X-Tenant": tenant.subdomain},
    )
    assert resp.status_code == 200, resp.text
    booking_id = resp.json()["data"]["id"]

    tenant_events = [(et, d) for tid, et, d in published if tid == tenant.id]
    assert [et for et, _ in tenant_events] == ["new_booking", "calendar_refresh"]
    serialized = json.dumps(tenant_events[0][1])
    assert "Public Private Guest" not in serialized
    assert "private-guest@example.test" not in serialized
    assert "+61411222333" not in serialized
    assert tenant_events[0][1]["booking_id"] == booking_id
    assert tenant_events[0][1]["deepLinkPath"] == "/admin/calendar"
    assert tenant_events[1][1] == {"booking_id": booking_id}


def test_sms_conversational_booking_confirm_emits_new_booking_and_calendar_refresh_sse(
    db_session, monkeypatch
):
    tenant, _user, provider, service, client_row, _token = _seed_booking_fixture(
        db_session, "sms-sse"
    )
    sms_account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name="SMS SSE Line",
        sender_address="+61400222333",
        is_enabled=True,
    )
    db_session.add(sms_account)
    db_session.flush()

    conversation = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=sms_account.id,
        client_id=client_row.id,
        customer_address="+61499888777",
    )
    db_session.add(conversation)
    db_session.commit()

    start = datetime.now(timezone.utc) + timedelta(days=4, hours=2)
    proposal_res = propose_sms_booking(
        db_session,
        tenant_id=tenant.id,
        provider_id=provider.id,
        conversation_id=conversation.id,
        service_id=service.id,
        start_time_iso=start.isoformat(),
        created_turn_ref="turn-1",
    )
    assert proposal_res["success"] is True, proposal_res

    published: list[tuple[int, str, dict]] = []

    def _capture(tid: int, event_type: str, data: dict) -> int:
        published.append((tid, event_type, dict(data)))
        return 0

    monkeypatch.setattr(arrival_event_broker, "publish_tenant_event", _capture)

    confirm_res = confirm_sms_booking_proposal(
        db_session,
        tenant_id=tenant.id,
        provider_id=provider.id,
        conversation_id=conversation.id,
        proposal_id=proposal_res["proposal_id"],
        current_turn_ref="turn-2",
    )
    assert confirm_res["success"] is True, confirm_res
    booking_id = confirm_res["booking_id"]

    tenant_events = [(et, d) for tid, et, d in published if tid == tenant.id]
    assert [et for et, _ in tenant_events] == ["new_booking", "calendar_refresh"]
    serialized = json.dumps(tenant_events[0][1])
    assert "Secret Customer Name" not in serialized
    assert "+61499888777" not in serialized
    assert tenant_events[0][1]["booking_id"] == booking_id
    assert tenant_events[0][1]["deepLinkPath"] == "/admin/calendar"
    assert tenant_events[1][1] == {"booking_id": booking_id}
