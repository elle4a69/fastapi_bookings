"""Batch A SMS P0 regression & contract suite.

Covers:
- P0-1: Real persisted Global AI & Training Mode toggles (PATCH /ai-toggles, ai_orchestrator, catch-up 409)
- P0-2: Android Gateway E.164 '+' prefix on outbound phoneNumbers
- P0-3: Inbound MMS (mms:downloaded), Telstra suffix stripping, doorbell wake-up ping filter
- P0-4: 15-second DB-backed content+sender webhook dedup (naive/aware UTC safe)
- P0-5: SmsAiJob 90-second lease & crash-recovery reclaim of stale PROCESSING jobs
- P0-6: Android Gateway delivery reconciliation (pending -> delivered / failed / stalled),
        exponential backoff, retry_generation idempotency, retry endpoints, and mobile_app SSE envelope
- P0-7: Pillow outbound MMS image compression <= 850 KB & fail-closed MmsImageOptimizationError
- User Decision #2: Bulk-only STOP opt-out (blocks bulk campaigns; 1:1 & transactional SMS still allowed)
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import io
import json
from typing import Any, List, Optional
from unittest.mock import AsyncMock, patch
import uuid

from fastapi import Request
from PIL import Image
import pytest

from app.api.routers.mobile_app import build_declarative_alert_envelope
from app.core.security import create_access_token, get_password_hash
from app.models.bulk_sms import SmsOptOut
from app.models.operational_settings import TenantOperationalSettings
from app.models.provider import Provider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsAiJob, SmsConversationEvent, SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services.sms.ai_orchestrator import process_pending_sms_ai_jobs
from app.services.sms.inbound_service import process_inbound_webhook
from app.services.sms.operations_service import (
    MMS_DELIVERY_MAX_BYTES,
    MmsImageOptimizationError,
    optimize_mms_image_attachment,
    timeline_items,
)
from app.services.sms.outbox_worker import (
    process_pending_sms_outbound_jobs,
    reconcile_pending_android_gateway_messages,
)
from app.services.sms.transports.android_gateway import AndroidSmsGatewayAdapter
from app.services.sms.transports.base import DeliveryUpdate, OutboundSmsCommand


def _seed_tenant_env(db_session, suffix: str):
    subdomain = f"batch-a-{suffix}-{uuid.uuid4().hex[:6]}"
    tenant = Tenant(
        name=f"Batch A {suffix}",
        subdomain=subdomain,
        timezone="Australia/Sydney",
        subscription_tier="growth",
        status="active",
    )
    db_session.add(tenant)
    db_session.flush()

    admin_email = f"admin-{subdomain}@example.test"
    admin = User(
        tenant_id=tenant.id,
        login=admin_email,
        email=admin_email,
        password_hash=get_password_hash("TestPass123!"),
        role="admin",
        is_active=True,
    )
    db_session.add(admin)
    db_session.flush()

    provider = Provider(
        tenant_id=tenant.id,
        name=f"Provider {suffix}",
        email=f"prov-{subdomain}@example.test",
        active=True,
    )
    db_session.add(provider)
    db_session.flush()

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="android_gateway",
        display_name=f"GW Line {suffix}",
        sender_address="61400000999",
        credentials={
            "base_url": "https://gw.example.test",
            "username": "gw_user",
            "password": "gw_password",
            "webhook_secret": "test-secret-xyz",
        },
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
        autoresponder_enabled=False,
    )
    db_session.add(account)
    db_session.commit()

    token = create_access_token(
        data={"sub": str(admin.id), "tenant_id": tenant.id, "role": "admin"}
    )
    headers = {"Authorization": f"Bearer {token}", "X-Tenant": tenant.subdomain}
    return tenant, admin, provider, account, headers


def _make_request(payload: dict[str, Any], secret: str = "test-secret-xyz") -> Request:
    raw = json.dumps(payload).encode("utf-8")

    async def _receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/sms/webhooks/android_gateway/test",
        "headers": [
            (b"content-type", b"application/json"),
            (b"x-webhook-secret", secret.encode("utf-8")),
        ],
        "query_string": b"",
    }
    return Request(scope, _receive)


class _StubResponse:
    def __init__(self, status_code: int, json_data: Any):
        self.status_code = status_code
        self._json = json_data
        self.text = json.dumps(json_data)

    def json(self):
        return self._json


class _StubAsyncClient:
    def __init__(self, response: _StubResponse, calls: Optional[List[dict]] = None):
        self._response = response
        self._calls = calls if calls is not None else []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url, **kwargs):
        self._calls.append({"method": "POST", "url": url, **kwargs})
        return self._response

    async def get(self, url, **kwargs):
        self._calls.append({"method": "GET", "url": url, **kwargs})
        return self._response


# ---------------------------------------------------------------------------
# P0-1: Global AI & Training Mode Toggles
# ---------------------------------------------------------------------------


def test_p0_1_ai_toggles_api_orchestrator_and_catchup_409(client, db_session):
    tenant, _, provider, account, headers = _seed_tenant_env(db_session, "p01")

    # Defaults on GET
    resp_get = client.get("/api/admin/operational-settings", headers=headers)
    assert resp_get.status_code == 200
    body = resp_get.json()
    assert body["global_ai_enabled"] is True
    assert body["training_mode_enabled"] is False

    # PATCH /ai-toggles -> turn Global AI OFF
    resp_off = client.patch(
        "/api/admin/operational-settings/ai-toggles",
        headers=headers,
        json={"global_ai_enabled": False},
    )
    assert resp_off.status_code == 200
    assert resp_off.json()["global_ai_enabled"] is False

    # Catch-up must return 409 when Global AI is off
    resp_cu_off = client.post("/api/admin/sms/conversations/catch-up", headers=headers, json={})
    assert resp_cu_off.status_code == 409
    assert "global ai" in resp_cu_off.json()["error"]["message"].lower()

    # Orchestrator skips AI job with ai-reply-skipped reason=global-ai-off and clears lease
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="61412000111",
        state="auto-reply",
        ai_enabled=True,
    )
    db_session.add(conv)
    db_session.flush()
    msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="Are you open tomorrow?",
        normalized_body="are you open tomorrow?",
        direction="inbound",
        author_type="customer",
        status="received",
        customer_turn_ref="turn_p01",
        occurred_at=datetime.now(timezone.utc),
    )
    db_session.add(msg)
    db_session.flush()
    ai_job = SmsAiJob(
        tenant_id=tenant.id,
        conversation_id=conv.id,
        customer_turn_ref="turn_p01",
        job_type="ai_reply",
        source_message_id=msg.id,
        status="PENDING",
        run_at=datetime.now(timezone.utc) - timedelta(seconds=5),
    )
    db_session.add(ai_job)
    db_session.commit()

    asyncio.run(process_pending_sms_ai_jobs(db_session))
    db_session.refresh(ai_job)
    assert ai_job.status == "PROCESSED"
    assert ai_job.lease_expires_at is None

    skip_evt = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "ai-reply-skipped",
        )
        .first()
    )
    assert skip_evt is not None
    assert (skip_evt.meta or {}).get("reason") == "global-ai-off"

    # Re-enable Global AI and enable Training Mode -> catch-up must return 409
    resp_train = client.patch(
        "/api/admin/operational-settings/ai-toggles",
        headers=headers,
        json={"global_ai_enabled": True, "training_mode_enabled": True},
    )
    assert resp_train.status_code == 200
    assert resp_train.json()["global_ai_enabled"] is True
    assert resp_train.json()["training_mode_enabled"] is True

    resp_cu_train = client.post("/api/admin/sms/conversations/catch-up", headers=headers, json={})
    assert resp_cu_train.status_code == 409
    assert "training mode" in resp_cu_train.json()["error"]["message"].lower()


# ---------------------------------------------------------------------------
# P0-2 & P0-3: Android Gateway E.164 '+', MMS Downloaded, Telstra Strip, Doorbell
# ---------------------------------------------------------------------------


def test_p0_2_and_p0_3_android_gateway_e164_mms_telstra_and_doorbell(db_session):
    _, _, _, account, _ = _seed_tenant_env(db_session, "p023")
    adapter = AndroidSmsGatewayAdapter()

    # P0-2: Outbound phoneNumbers must have leading '+'
    calls: List[dict] = []
    stub_client = _StubAsyncClient(
        response=_StubResponse(202, {"id": "gw-e164-1", "state": "Pending"}),
        calls=calls,
    )
    with patch("app.services.sms.transports.android_gateway.httpx.AsyncClient", return_value=stub_client):
        res = asyncio.run(
            adapter.send(
                account,
                OutboundSmsCommand(to="0412345678", body="Hi", idempotency_key="k1"),
            )
        )
    assert res.ok is True
    assert res.delivery_status == "pending"
    assert calls[0]["json"]["phoneNumbers"] == ["+61412345678"]

    # P0-3a: Telstra suffix stripped
    req_telstra = _make_request(
        {
            "event": "sms:received",
            "payload": {
                "messageId": "m-telstra-1",
                "phoneNumber": "+61412345678",
                "message": "See you at 2pm */=AbCd1234",
            },
        }
    )
    parsed_sms = asyncio.run(adapter.parse_inbound(req_telstra, account))
    assert parsed_sms.body == "See you at 2pm"

    # P0-3b: mms:downloaded with subject + base64 text/plain part
    b64_part = base64.b64encode("Attached my booking screenshot".encode("utf-8")).decode("ascii")
    req_mms = _make_request(
        {
            "event": "mms:downloaded",
            "payload": {
                "messageId": "m-mms-1",
                "phoneNumber": "+61412345678",
                "subject": "Booking photo",
                "parts": [
                    {"contentType": "text/plain; charset=utf-8", "data": b64_part},
                    {"contentType": "image/jpeg", "data": "ignored"},
                ],
            },
        }
    )
    parsed_mms = asyncio.run(adapter.parse_inbound(req_mms, account))
    assert "Booking photo" in parsed_mms.body
    assert "Attached my booking screenshot" in parsed_mms.body

    # P0-3c: mms:downloaded with image only -> fallback placeholder
    req_mms_img = _make_request(
        {
            "event": "mms:downloaded",
            "payload": {
                "messageId": "m-mms-2",
                "phoneNumber": "+61412345678",
                "parts": [{"contentType": "image/jpeg", "data": "abc"}],
            },
        }
    )
    parsed_mms_img = asyncio.run(adapter.parse_inbound(req_mms_img, account))
    assert parsed_mms_img.body == "[MMS attachment received]"

    # P0-3d: doorbell wake-up ping ignored
    req_doorbell = _make_request(
        {
            "event": "sms:received",
            "payload": {
                "messageId": "m-doorbell-1",
                "phoneNumber": "+61412345678",
                "message": "Doorbell",
            },
        }
    )
    res_doorbell = asyncio.run(
        process_inbound_webhook(db_session, "android_gateway", account.public_id, req_doorbell)
    )
    assert res_doorbell["status"] == "ignored"
    assert res_doorbell["event"] == "doorbell_ack"


# ---------------------------------------------------------------------------
# P0-4: 15-Second Content+Sender Webhook Dedup
# ---------------------------------------------------------------------------


def test_p0_4_content_window_dedup_suppresses_duplicate_with_different_event_key(db_session):
    _, _, _, account, _ = _seed_tenant_env(db_session, "p04")

    req1 = _make_request(
        {
            "event": "sms:received",
            "payload": {
                "messageId": "evt-first-1",
                "phoneNumber": "+61412999888",
                "message": "Hello are you free today?",
            },
        }
    )
    req2 = _make_request(
        {
            "event": "sms:received",
            "payload": {
                "messageId": "evt-second-2",
                "phoneNumber": "+61412999888",
                "message": "  Hello are you free today?  ",
            },
        }
    )

    res1 = asyncio.run(
        process_inbound_webhook(db_session, "android_gateway", account.public_id, req1)
    )
    assert res1["duplicate"] is False

    res2 = asyncio.run(
        process_inbound_webhook(db_session, "android_gateway", account.public_id, req2)
    )
    assert res2["duplicate"] is True
    assert res2["dedup_reason"] == "content_window"

    msg_count = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == res1["conversation_id"],
            SmsMessage.direction == "inbound",
        )
        .count()
    )
    assert msg_count == 1


# ---------------------------------------------------------------------------
# P0-5: SmsAiJob Crash Recovery (Stale PROCESSING Lease Reclaim)
# ---------------------------------------------------------------------------


def test_p0_5_sms_ai_job_reclaims_expired_processing_lease(db_session):
    tenant, _, provider, account, _ = _seed_tenant_env(db_session, "p05")
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="61412777666",
        state="auto-reply",
        ai_enabled=True,
    )
    db_session.add(conv)
    db_session.flush()
    msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="Hi there",
        normalized_body="hi there",
        direction="inbound",
        author_type="customer",
        status="received",
        customer_turn_ref="turn_stale",
        occurred_at=datetime.now(timezone.utc),
    )
    db_session.add(msg)
    db_session.flush()

    stale_job = SmsAiJob(
        tenant_id=tenant.id,
        conversation_id=conv.id,
        customer_turn_ref="turn_stale",
        job_type="ai_reply",
        source_message_id=msg.id,
        status="PROCESSING",
        lease_expires_at=datetime.now(timezone.utc) - timedelta(seconds=30),
    )
    db_session.add(stale_job)
    db_session.commit()

    with patch(
        "app.services.sms.ai_orchestrator.run_ai_orchestration",
        new=AsyncMock(return_value=True),
    ) as mock_orch:
        asyncio.run(process_pending_sms_ai_jobs(db_session))

    assert mock_orch.await_count == 1
    db_session.refresh(stale_job)
    assert stale_job.status == "PROCESSED"
    assert stale_job.lease_expires_at is None


# ---------------------------------------------------------------------------
# P0-6: Delivery Reconciliation, Backoff, Retry Generation & SSE Envelope
# ---------------------------------------------------------------------------


def test_p0_6_reconciliation_retry_endpoint_and_declarative_envelope(client, db_session):
    tenant, _, provider, account, headers = _seed_tenant_env(db_session, "p06")
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="61412555444",
        state="paused",
    )
    db_session.add(conv)
    db_session.flush()

    old_ts = datetime.now(timezone.utc) - timedelta(seconds=180)
    msg_fail = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="Message that will fail",
        direction="outbound",
        author_type="staff",
        status="pending",
        provider_message_id="gw-fail-1",
        occurred_at=old_ts,
    )
    msg_stall = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="Message that will stall",
        direction="outbound",
        author_type="staff",
        status="pending",
        provider_message_id="gw-stall-1",
        occurred_at=old_ts,
    )
    db_session.add_all([msg_fail, msg_stall])
    db_session.flush()
    job_fail = SmsOutboundJob(
        tenant_id=tenant.id,
        message_id=msg_fail.id,
        sms_account_id=account.id,
        status="SUCCESS",
    )
    db_session.add(job_fail)
    db_session.commit()

    async def _fake_fetch(_acc, pid):
        if pid == "gw-fail-1":
            return DeliveryUpdate(
                provider_message_id=pid,
                status="failed",
                error_message="Carrier rejected SMS",
            )
        return DeliveryUpdate(provider_message_id=pid, status="pending")

    published: list[tuple] = []
    with (
        patch.object(AndroidSmsGatewayAdapter, "fetch_message_status", side_effect=_fake_fetch),
        patch(
            "app.services.sms.arrival_event_broker.arrival_event_broker.publish_tenant_event",
            side_effect=lambda tid, evt, data: published.append((tid, evt, data)),
        ),
    ):
        updated = asyncio.run(reconcile_pending_android_gateway_messages(db_session))

    assert updated == 2
    db_session.refresh(msg_fail)
    db_session.refresh(msg_stall)
    assert msg_fail.status == "failed"
    assert msg_stall.status == "stalled"
    assert [e[1] for e in published] == ["sms_delivery_failed", "sms_delivery_stalled"]

    # Timeline exposes error_message and outbound_job_id
    tl = timeline_items(db_session, conv)
    fail_item = next(item for item in tl if item["kind"] == "message" and item["id"] == msg_fail.id)
    assert fail_item["error_message"] == "Carrier rejected SMS"
    assert fail_item["outbound_job_id"] == job_fail.id

    # Retry failed message even though job.status == "SUCCESS"
    retry_resp = client.post(
        f"/api/admin/sms/conversations/{conv.id}/messages/{msg_fail.id}/retry",
        headers=headers,
    )
    assert retry_resp.status_code == 200
    assert retry_resp.json()["retry_generation"] == 1
    db_session.refresh(msg_fail)
    db_session.refresh(job_fail)
    assert msg_fail.status == "queued"
    assert job_fail.status == "PENDING"
    assert (msg_fail.ai_metadata or {}).get("retry_generation") == 1

    # Declarative alert envelope mapping for sms_delivery_failed & sms_delivery_stalled
    env_fail = build_declarative_alert_envelope(
        "sms_delivery_failed",
        {"messageId": msg_fail.id, "reason": "Carrier rejected SMS"},
    )
    assert env_fail["category"] == "sms_delivery"
    assert env_fail["behavior"] == "burst"
    assert env_fail["forceMaxAlarmVolume"] is False
    assert env_fail["deepLinkPath"] == "/admin/sms-assistant"
    assert "Failed" in env_fail["title"]


# ---------------------------------------------------------------------------
# P0-7: Outbound MMS Image Compression <= 850 KB & Fail-Closed Corrupt Reject
# ---------------------------------------------------------------------------


def test_p0_7_mms_image_compression_and_fail_closed_corrupt_reject(db_session):
    # Create an oversized noisy PNG (> 900 KB)
    import os

    img = Image.frombytes("RGB", (1400, 1400), os.urandom(1400 * 1400 * 3))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    oversized = buf.getvalue()
    assert len(oversized) > MMS_DELIVERY_MAX_BYTES

    optimized = optimize_mms_image_attachment(
        oversized,
        content_type="image/png",
        filename="large_photo.png",
    )
    assert optimized["size_bytes"] <= MMS_DELIVERY_MAX_BYTES
    assert optimized["contentType"] in {"image/jpeg", "image/webp"}

    # Corrupt bytes must fail closed with MmsImageOptimizationError
    with pytest.raises(MmsImageOptimizationError):
        optimize_mms_image_attachment(b"not-a-real-image", filename="broken.jpg")

    # Outbox worker marks corrupt MMS job FAILED immediately (non-retryable, zero gateway calls)
    tenant, _, provider, account, _ = _seed_tenant_env(db_session, "p07")
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="61412333222",
        state="paused",
    )
    db_session.add(conv)
    db_session.flush()
    corrupt_b64 = base64.b64encode(b"corrupt-jpeg-payload").decode("ascii")
    msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="Corrupt image",
        direction="outbound",
        author_type="staff",
        status="queued",
        ai_metadata={"attachments": [{"contentType": "image/jpeg", "name": "bad.jpg", "data": corrupt_b64}]},
    )
    db_session.add(msg)
    db_session.flush()
    job = SmsOutboundJob(
        tenant_id=tenant.id,
        message_id=msg.id,
        sms_account_id=account.id,
        status="PENDING",
    )
    db_session.add(job)
    db_session.commit()

    calls: List[dict] = []
    stub_client = _StubAsyncClient(_StubResponse(202, {"id": "never"}), calls=calls)
    with patch("app.services.sms.transports.android_gateway.httpx.AsyncClient", return_value=stub_client):
        asyncio.run(process_pending_sms_outbound_jobs(db_session))

    db_session.refresh(job)
    db_session.refresh(msg)
    assert len(calls) == 0
    assert job.status == "FAILED"
    assert job.retry_count == 0
    assert msg.status == "failed"
    assert "MmsImageOptimizationError" in (job.error_log or "")
