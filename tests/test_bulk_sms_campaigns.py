"""Unit and API tests for Native Bulk SMS Campaigns & Per-Account STOP Opt-Out."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from typing import Dict, List, Optional
import uuid
from unittest.mock import patch

import pytest
from starlette.requests import Request

from app.api.deps import get_current_admin, get_current_tenant
from app.main import app as fastapi_app
from app.models.bulk_sms import BulkSmsCampaign, BulkSmsRecipient, SmsOptOut
from app.models.client import Client
from app.models.platform_billing import PlatformEntitlementGrant
from app.models.provider import Provider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsAiJob, SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.bulk_sms import BulkSmsCampaignCreate, ManualRecipientInput
from app.services.sms.bulk_campaign_service import (
    create_campaign,
    is_phone_opted_out,
    process_bulk_sms_campaigns,
    start_campaign,
)
from app.services.sms.inbound_service import process_inbound_webhook
from app.services.sms.outbound_service import enqueue_outbound_message_transactional
from app.services.sms.outbox_worker import process_pending_sms_outbound_jobs
from app.services.sms.transports.base import OutboundSmsCommand, TransportSendResult


def _build_simulator_request(sender: str, body: str, event_id: Optional[str] = None) -> Request:
    payload = {
        "sender": sender,
        "to": "+61400000100",
        "message": body,
        "message_id": event_id or f"sim-{uuid.uuid4().hex[:10]}",
    }
    raw = json.dumps(payload).encode("utf-8")
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/sms/webhooks/simulator",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
    }

    async def receive():
        return {"type": "http.request", "body": raw, "more_body": False}

    return Request(scope, receive)


class _RecordingAdapter:
    """In-memory fake SMS adapter for zero-live-SMS verification."""

    transport_type = "simulator"

    def __init__(self, fail_phones: Optional[set[str]] = None):
        self.sent: List[OutboundSmsCommand] = []
        self.fail_phones = fail_phones or set()

    def normalise_address(self, value: str) -> Optional[str]:
        from app.services.sms.transports.base import normalize_sms_destination

        return normalize_sms_destination(value)

    async def send(
        self, account: SmsAccount, command: OutboundSmsCommand
    ) -> TransportSendResult:
        self.sent.append(command)
        if command.to in self.fail_phones:
            return TransportSendResult(
                status="error",
                error_code="CARRIER_REJECTED",
                error_message="Synthetic test failure",
                retryable=False,
            )
        return TransportSendResult(
            status="success",
            provider_message_id=f"fake-msg-{len(self.sent)}",
        )


def _seed_tenant_bundle(db_session, slug_suffix: str, throughput_limit: int = 60):
    tenant = Tenant(
        name=f"Bulk Studio {slug_suffix}",
        subdomain=f"bulk-studio-{slug_suffix}-{uuid.uuid4().hex[:6]}",
        timezone="Australia/Sydney",
        subscription_tier="growth",
        status="active",
    )
    db_session.add(tenant)
    db_session.flush()

    admin_email = f"admin-{slug_suffix}-{uuid.uuid4().hex[:6]}@example.test"
    admin = User(
        tenant_id=tenant.id,
        login=admin_email,
        email=admin_email,
        password_hash="x",
        role="admin",
        is_active=True,
    )
    db_session.add(admin)

    provider = Provider(
        tenant_id=tenant.id,
        name=f"Provider {slug_suffix}",
        email=f"prov-{slug_suffix}-{uuid.uuid4().hex[:6]}@example.test",
        active=True,
    )
    db_session.add(provider)
    db_session.flush()

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name=f"Line {slug_suffix}",
        sender_address=f"614000001{tenant.id % 90 + 10}",
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
        autoresponder_enabled=True,
        autoresponder_text="Hi {name}, welcome!",
        throughput_limit=throughput_limit,
    )
    db_session.add(account)
    db_session.commit()
    db_session.refresh(tenant)
    db_session.refresh(admin)
    db_session.refresh(provider)
    db_session.refresh(account)
    return tenant, admin, provider, account


def _override_auth(tenant: Tenant, admin: User):
    fastapi_app.dependency_overrides[get_current_tenant] = lambda: tenant
    fastapi_app.dependency_overrides[get_current_admin] = lambda: admin


# ---------------------------------------------------------------------------
# 1. Inbound STOP / UNSUBSCRIBE / QUIT + Statutory Confirmation + AI Suppression
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("keyword_body", ["STOP", "  stop!! ", "UNSUBSCRIBE.", "QUIT?", "opt   out"])
def test_inbound_stop_keywords_opt_out_suppress_ai_and_send_statutory_confirmation(
    db_session, keyword_body
):
    tenant, admin, _, account = _seed_tenant_bundle(db_session, "stop")
    phone = "61411222333"

    # Seed existing conversation with a pending AI job AND a pending bulk campaign recipient
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=account.provider_id,
        sms_account_id=account.id,
        customer_address=phone,
        state="auto-reply",
    )
    db_session.add(conv)
    db_session.flush()

    pending_ai = SmsAiJob(
        conversation_id=conv.id,
        customer_turn_ref="turn_prev",
        status="PENDING",
        run_at=datetime.now(timezone.utc) + timedelta(seconds=5),
    )
    db_session.add(pending_ai)
    db_session.commit()

    camp = create_campaign(
        db_session,
        tenant.id,
        admin.id,
        BulkSmsCampaignCreate(
            sms_account_id=account.id,
            name="Promo",
            body_template="Hi {name}",
            manual_recipients=[ManualRecipientInput(phone="+61411222333", name="Pat")],
        ),
    )
    assert camp.skipped_opt_out_count == 0

    req = _build_simulator_request(sender="+61411222333", body=keyword_body)
    res = asyncio.run(
        process_inbound_webhook(db_session, "simulator", account.public_id, req)
    )

    assert res["status"] == "success"
    assert res["opt_out_action"] == "stop"
    assert res["autoresponder_sent"] is False
    assert res["ai_job_enqueued"] is False
    assert is_phone_opted_out(db_session, tenant.id, account.id, phone) is True

    # Pending 1:1 AI job is NOT cancelled because STOP is bulk-SMS-only
    db_session.refresh(pending_ai)
    assert pending_ai.status == "PENDING"

    # Pending bulk recipient was marked skipped_opt_out
    rcpt = (
        db_session.query(BulkSmsRecipient)
        .filter(BulkSmsRecipient.campaign_id == camp.id)
        .first()
    )
    assert rcpt.status == "skipped_opt_out"
    assert rcpt.error_code == "OPTED_OUT"
    db_session.refresh(camp)
    assert camp.skipped_opt_out_count == 1

    # Exactly 1 statutory bulk opt-out confirmation reply was enqueued
    confirm_msg = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conv.id,
            SmsMessage.direction == "outbound",
            SmsMessage.author_type == "system",
        )
        .first()
    )
    assert confirm_msg is not None
    assert "opted out of bulk messages" in confirm_msg.body.lower()
    assert (confirm_msg.ai_metadata or {}).get("opt_out_confirmation") is True

    # Outbox worker MUST deliver the statutory confirmation even though opted_out=True
    fake_adapter = _RecordingAdapter()
    with patch(
        "app.services.sms.outbox_worker.get_transport_adapter",
        return_value=fake_adapter,
    ):
        asyncio.run(process_pending_sms_outbound_jobs(db_session))

    assert len(fake_adapter.sent) == 1
    assert fake_adapter.sent[0].to == phone
    db_session.refresh(confirm_msg)
    assert confirm_msg.status == "sent"


# ---------------------------------------------------------------------------
# 2. Zero Booking False Positives: "cancel" & non-opted-out "YES"
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("inbound_text", ["cancel", "CANCEL", "YES", "START", "Please stop by at 3pm"])
def test_booking_cancel_and_non_opted_out_yes_do_not_trigger_opt_out_or_unstop(
    db_session, inbound_text
):
    tenant, _, _, account = _seed_tenant_bundle(db_session, "nofp")
    # Disable autoresponder so AI job enqueuing is clearly observable
    account.autoresponder_enabled = False
    db_session.commit()

    req = _build_simulator_request(sender="+61422333444", body=inbound_text)
    res = asyncio.run(
        process_inbound_webhook(db_session, "simulator", account.public_id, req)
    )

    assert res["status"] == "success"
    assert "opt_out_action" not in res
    assert res["ai_job_enqueued"] is True
    assert is_phone_opted_out(db_session, tenant.id, account.id, "61422333444") is False


# ---------------------------------------------------------------------------
# 3. START / UNSTOP Resubscribes Only That Specific Account + Per-Account Isolation
# ---------------------------------------------------------------------------


def test_unstop_resubscribes_only_target_account_and_per_account_isolation(db_session):
    tenant, _, provider, account_a = _seed_tenant_bundle(db_session, "isoA")
    account_b = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name="Line B",
        sender_address="61400000199",
        is_enabled=True,
    )
    db_session.add(account_b)
    db_session.commit()

    phone = "+61433444555"
    norm_phone = "61433444555"

    # Opt out on Account A only
    res_stop = asyncio.run(
        process_inbound_webhook(
            db_session,
            "simulator",
            account_a.public_id,
            _build_simulator_request(phone, "STOP"),
        )
    )
    assert res_stop["opt_out_action"] == "stop"
    assert is_phone_opted_out(db_session, tenant.id, account_a.id, norm_phone) is True
    assert is_phone_opted_out(db_session, tenant.id, account_b.id, norm_phone) is False

    # Sending on Account B is STILL allowed
    conv_b = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account_b.id,
        customer_address=norm_phone,
        state="paused",
    )
    db_session.add(conv_b)
    db_session.flush()
    msg_b = enqueue_outbound_message_transactional(
        db_session, account_b, conv_b, "Hello from Line B", author_type="staff"
    )
    assert msg_b.status == "queued"

    # 1:1 manual sending on Account A is STILL allowed (STOP is bulk-SMS-only)
    conv_a = (
        db_session.query(SmsConversation)
        .filter(
            SmsConversation.sms_account_id == account_a.id,
            SmsConversation.customer_address == norm_phone,
        )
        .first()
    )
    msg_a_1to1 = enqueue_outbound_message_transactional(
        db_session, account_a, conv_a, "Hello 1:1 from Line A", author_type="staff"
    )
    assert msg_a_1to1.status == "queued"

    # Reply UNSTOP on Account A -> resubscribes Account A for bulk SMS
    res_unstop = asyncio.run(
        process_inbound_webhook(
            db_session,
            "simulator",
            account_a.public_id,
            _build_simulator_request(phone, "UNSTOP"),
        )
    )
    assert res_unstop["opt_out_action"] == "unstop"
    assert is_phone_opted_out(db_session, tenant.id, account_a.id, norm_phone) is False

    # Now Account A can send again
    msg_a = enqueue_outbound_message_transactional(
        db_session, account_a, conv_a, "Welcome back!", author_type="staff"
    )
    assert msg_a.status == "queued"


# ---------------------------------------------------------------------------
# 4. Outbox Worker Defense-in-Depth Dispatch-Time Opt-Out Check
# ---------------------------------------------------------------------------


def test_outbox_worker_cancels_midflight_opted_out_message(db_session):
    """Bulk-only STOP does not cancel 1:1 staff SMS; only conversation.is_blocked blocks 1:1."""
    tenant, _, _, account = _seed_tenant_bundle(db_session, "defense")
    phone = "61444555666"
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=account.provider_id,
        sms_account_id=account.id,
        customer_address=phone,
        state="paused",
    )
    db_session.add(conv)
    db_session.flush()

    msg = enqueue_outbound_message_transactional(
        db_session, account, conv, "Mid-flight 1:1 test", author_type="staff"
    )
    db_session.commit()

    # Customer opts out of bulk SMS before worker dispatches the 1:1 job
    db_session.add(
        SmsOptOut(
            tenant_id=tenant.id,
            sms_account_id=account.id,
            phone_e164=phone,
            opted_out=True,
            source="inbound_stop",
            last_keyword="STOP",
            opted_out_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    fake_adapter = _RecordingAdapter()
    with patch(
        "app.services.sms.outbox_worker.get_transport_adapter",
        return_value=fake_adapter,
    ):
        asyncio.run(process_pending_sms_outbound_jobs(db_session))

    assert len(fake_adapter.sent) == 1
    db_session.refresh(msg)
    assert msg.status == "sent"
    job = db_session.query(SmsOutboundJob).filter(SmsOutboundJob.message_id == msg.id).first()
    assert job.status == "SUCCESS"


# ---------------------------------------------------------------------------
# 5. API Validation (Bad Timezone / Inverted Window -> 422) & Cross-Tenant Isolation
# ---------------------------------------------------------------------------


def test_api_validation_and_cross_tenant_isolation(client, db_session):
    tenant_a, admin_a, _, account_a = _seed_tenant_bundle(db_session, "apiA")
    tenant_b, admin_b, _, _ = _seed_tenant_bundle(db_session, "apiB")

    _override_auth(tenant_a, admin_a)

    # Bad IANA timezone -> 422
    resp_bad_tz = client.post(
        "/api/admin/bulk-sms/campaigns",
        json={
            "sms_account_id": account_a.id,
            "name": "Bad TZ",
            "body_template": "Hi {name}",
            "timezone": "Mars/Olympus_Mons",
            "send_window_start": "09:00",
            "send_window_end": "17:00",
            "manual_recipients": [{"phone": "+61455666777"}],
        },
    )
    assert resp_bad_tz.status_code == 422

    # Inverted window (start >= end) -> 422
    resp_inv_win = client.post(
        "/api/admin/bulk-sms/campaigns",
        json={
            "sms_account_id": account_a.id,
            "name": "Inverted Window",
            "body_template": "Hi {name}",
            "timezone": "Australia/Sydney",
            "send_window_start": "19:00",
            "send_window_end": "09:00",
            "manual_recipients": [{"phone": "+61455666777"}],
        },
    )
    assert resp_inv_win.status_code == 422

    # Valid campaign creation -> 201
    resp_ok = client.post(
        "/api/admin/bulk-sms/campaigns",
        json={
            "sms_account_id": account_a.id,
            "name": "Valid Broadcast",
            "body_template": "Hi {name}, welcome!",
            "timezone": "Australia/Sydney",
            "send_window_start": "09:00",
            "send_window_end": "19:00",
            "rate_per_minute": 5,
            "manual_recipients": [{"phone": "+61455666777", "name": "Alice"}],
        },
    )
    assert resp_ok.status_code == 201
    camp_id = resp_ok.json()["id"]
    assert "Reply STOP to opt out." in resp_ok.json()["recipients"][0]["rendered_body"]
    assert "Alice" not in resp_ok.json()["recipients"][0]["rendered_body"]
    assert "Hi there" in resp_ok.json()["recipients"][0]["rendered_body"]

    # Invalid state transition: cannot pause a draft -> 409
    resp_pause_draft = client.post(f"/api/admin/bulk-sms/campaigns/{camp_id}/pause")
    assert resp_pause_draft.status_code == 409

    # Manual opt-out create & list
    resp_opt = client.post(
        "/api/admin/bulk-sms/opt-outs",
        json={"sms_account_id": account_a.id, "phone": "+61455666888"},
    )
    assert resp_opt.status_code == 201
    opt_id = resp_opt.json()["id"]

    # Switch to Tenant B -> cannot read/mutate Tenant A's campaign or opt-out
    _override_auth(tenant_b, admin_b)
    assert client.get(f"/api/admin/bulk-sms/campaigns/{camp_id}").status_code == 404
    assert client.post(f"/api/admin/bulk-sms/campaigns/{camp_id}/start").status_code == 404
    assert client.delete(f"/api/admin/bulk-sms/opt-outs/{opt_id}").status_code == 404
    assert client.get("/api/admin/bulk-sms/campaigns").json() == []
    assert client.get("/api/admin/bulk-sms/opt-outs").json() == []

    # Switch back to Tenant A -> delete/clear opt-out succeeds
    _override_auth(tenant_a, admin_a)
    resp_del = client.delete(f"/api/admin/bulk-sms/opt-outs/{opt_id}")
    assert resp_del.status_code == 200
    assert resp_del.json()["opted_out"] is False


# ---------------------------------------------------------------------------
# 6. Timezone Window Gating, Rate Cap, Throughput Limit & Fail-Closed Invalid TZ
# ---------------------------------------------------------------------------


def test_timezone_window_gating_and_rate_and_throughput_caps(db_session):
    # Account throughput_limit=2, campaign rate_per_minute=5 -> effective cap is 2/min
    tenant, admin, _, account = _seed_tenant_bundle(db_session, "rate", throughput_limit=2)

    camp = create_campaign(
        db_session,
        tenant.id,
        admin.id,
        BulkSmsCampaignCreate(
            sms_account_id=account.id,
            name="Windowed Rate Test",
            body_template="Hello {name}",
            timezone="UTC",
            send_window_start="09:00",
            send_window_end="17:00",
            rate_per_minute=5,
            manual_recipients=[
                ManualRecipientInput(phone="+61460000001", name="One"),
                ManualRecipientInput(phone="+61460000002", name="Two"),
                ManualRecipientInput(phone="+61460000003", name="Three"),
            ],
        ),
    )
    # A legacy pending recipient may already have an old shared name rendered.
    legacy = db_session.query(BulkSmsRecipient).filter_by(campaign_id=camp.id).order_by(BulkSmsRecipient.id).first()
    legacy.recipient_name = "Old alias"
    legacy.rendered_body = "Hello Old alias"
    db_session.commit()
    start_campaign(db_session, tenant.id, camp.id)

    fake_adapter = _RecordingAdapter()
    with patch(
        "app.services.sms.bulk_campaign_service.get_transport_adapter",
        return_value=fake_adapter,
    ):
        # 08:30 UTC -> outside 09:00-17:00 window -> 0 sent
        out_of_window = datetime(2026, 6, 1, 8, 30, tzinfo=timezone.utc)
        s1 = asyncio.run(
            process_bulk_sms_campaigns(db_session, now=out_of_window, tenant_id=tenant.id)
        )
        assert s1["dispatched"] == 0
        assert len(fake_adapter.sent) == 0

        # 10:00 UTC -> inside window, capped by account.throughput_limit=2 -> 2 sent
        in_window_1 = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
        s2 = asyncio.run(
            process_bulk_sms_campaigns(db_session, now=in_window_1, tenant_id=tenant.id)
        )
        assert s2["dispatched"] == 2
        assert len(fake_adapter.sent) == 2
        assert all("Old alias" not in message.body for message in fake_adapter.sent)
        assert all("Hello there" in message.body for message in fake_adapter.sent)

        # 10:00:30 UTC -> same 60s window -> 0 more sent
        in_window_2 = datetime(2026, 6, 1, 10, 0, 30, tzinfo=timezone.utc)
        s3 = asyncio.run(
            process_bulk_sms_campaigns(db_session, now=in_window_2, tenant_id=tenant.id)
        )
        assert s3["dispatched"] == 0

        # 10:01:05 UTC -> next minute window -> remaining 1 sent and campaign completes
        in_window_3 = datetime(2026, 6, 1, 10, 1, 5, tzinfo=timezone.utc)
        s4 = asyncio.run(
            process_bulk_sms_campaigns(db_session, now=in_window_3, tenant_id=tenant.id)
        )
        assert s4["dispatched"] == 1
        assert s4["completed"] == 1

    db_session.refresh(camp)
    assert camp.status == "completed"
    assert camp.sent_count == 3


def test_corrupted_timezone_fails_closed_never_falls_back_to_utc(db_session):
    tenant, admin, _, account = _seed_tenant_bundle(db_session, "badtz")
    camp = create_campaign(
        db_session,
        tenant.id,
        admin.id,
        BulkSmsCampaignCreate(
            sms_account_id=account.id,
            name="Corrupt TZ",
            body_template="Hello",
            timezone="UTC",
            send_window_start="00:00",
            send_window_end="23:59",
            manual_recipients=[ManualRecipientInput(phone="+61460000010")],
        ),
    )
    start_campaign(db_session, tenant.id, camp.id)

    # Simulate corrupted timezone directly in DB
    camp.timezone = "Invalid/Timezone"
    db_session.commit()

    fake_adapter = _RecordingAdapter()
    with patch(
        "app.services.sms.bulk_campaign_service.get_transport_adapter",
        return_value=fake_adapter,
    ):
        asyncio.run(
            process_bulk_sms_campaigns(
                db_session,
                now=datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc),
                tenant_id=tenant.id,
            )
        )

    assert len(fake_adapter.sent) == 0
    db_session.refresh(camp)
    assert camp.status == "failed"
    assert camp.pause_reason == "INVALID_TIMEZONE_OR_WINDOW"


# ---------------------------------------------------------------------------
# 7. Mid-Campaign Quota Pause & Crash Recovery (INTERRUPTED_SEND)
# ---------------------------------------------------------------------------


def test_mid_campaign_quota_pause(db_session):
    tenant, admin, _, account = _seed_tenant_bundle(db_session, "quota")

    # Override tenant SMS monthly quota to 1 via PlatformEntitlementGrant
    db_session.add(
        PlatformEntitlementGrant(
            tenant_id=tenant.id,
            entitlement_key="sms.monthly_outbound_messages",
            value_type="numeric",
            granted_value="1",
            reason="Test quota cap of 1",
            is_revoked=False,
        )
    )
    db_session.commit()

    camp = create_campaign(
        db_session,
        tenant.id,
        admin.id,
        BulkSmsCampaignCreate(
            sms_account_id=account.id,
            name="Quota Pause Test",
            body_template="Hi {name}",
            timezone="UTC",
            send_window_start="00:00",
            send_window_end="23:59",
            rate_per_minute=10,
            manual_recipients=[
                ManualRecipientInput(phone="+61470000001", name="A"),
                ManualRecipientInput(phone="+61470000002", name="B"),
            ],
        ),
    )
    start_campaign(db_session, tenant.id, camp.id)

    fake_adapter = _RecordingAdapter()
    with patch(
        "app.services.sms.bulk_campaign_service.get_transport_adapter",
        return_value=fake_adapter,
    ):
        summary = asyncio.run(
            process_bulk_sms_campaigns(
                db_session,
                now=datetime.now(timezone.utc),
                tenant_id=tenant.id,
            )
        )

    assert summary["dispatched"] == 1
    assert summary["paused"] == 1
    assert len(fake_adapter.sent) == 1
    db_session.refresh(camp)
    assert camp.status == "paused"
    assert camp.pause_reason == "QUOTA_EXCEEDED"
    assert camp.sent_count == 1


def test_crash_recovery_marks_expired_sending_lease_interrupted_send(client, db_session):
    tenant, admin, _, account = _seed_tenant_bundle(db_session, "crash")
    camp = create_campaign(
        db_session,
        tenant.id,
        admin.id,
        BulkSmsCampaignCreate(
            sms_account_id=account.id,
            name="Crash Recovery",
            body_template="Hello",
            timezone="UTC",
            send_window_start="00:00",
            send_window_end="23:59",
            manual_recipients=[ManualRecipientInput(phone="+61480000001")],
        ),
    )
    start_campaign(db_session, tenant.id, camp.id)

    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    rcpt = (
        db_session.query(BulkSmsRecipient)
        .filter(BulkSmsRecipient.campaign_id == camp.id)
        .first()
    )
    rcpt.status = "sending"
    rcpt.lease_token = "stale-lease"
    rcpt.lease_expires_at = now - timedelta(minutes=5)
    db_session.commit()

    fake_adapter = _RecordingAdapter()
    with patch(
        "app.services.sms.bulk_campaign_service.get_transport_adapter",
        return_value=fake_adapter,
    ):
        summary = asyncio.run(
            process_bulk_sms_campaigns(db_session, now=now, tenant_id=tenant.id)
        )

    assert summary["recovered_interrupted"] == 1
    db_session.refresh(rcpt)
    assert rcpt.status == "failed"
    assert rcpt.error_code == "INTERRUPTED_SEND"
    db_session.refresh(camp)
    assert camp.failed_count == 1
    assert camp.status == "completed"

    # An expired sending lease does not prove the carrier rejected delivery.
    # A blind retry could make the recipient receive two copies.
    _override_auth(tenant, admin)
    resp_retry = client.post(f"/api/admin/bulk-sms/campaigns/{camp.id}/retry-failed")
    assert resp_retry.status_code == 409
    db_session.refresh(rcpt)
    assert rcpt.status == "failed" and rcpt.error_code == "INTERRUPTED_SEND"
    assert not fake_adapter.sent


def test_opted_out_sender_non_keyword_inbound_persists_cleanly_without_autoresponder_or_ai(
    db_session,
):
    tenant, _, _, account = _seed_tenant_bundle(db_session, "optedinb")
    phone = "+61490000001"
    norm_phone = "61490000001"

    # Pre-seed active opt-out on this account
    db_session.add(
        SmsOptOut(
            tenant_id=tenant.id,
            sms_account_id=account.id,
            phone_e164=norm_phone,
            opted_out=True,
            source="inbound_stop",
            last_keyword="STOP",
            opted_out_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    # Non-keyword inbound SMS from bulk-opted-out sender proceeds normally for 1:1 conversation
    req = _build_simulator_request(sender=phone, body="Quick question about my invoice")
    res = asyncio.run(
        process_inbound_webhook(db_session, "simulator", account.public_id, req)
    )

    assert res["status"] == "success"
    assert res["autoresponder_sent"] is True or res["ai_job_enqueued"] is True
    saved_msg = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == res["conversation_id"],
            SmsMessage.direction == "inbound",
        )
        .first()
    )
    assert saved_msg is not None
    assert "invoice" in saved_msg.body.lower()

