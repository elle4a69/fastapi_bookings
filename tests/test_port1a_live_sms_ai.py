"""Comprehensive Port 1A tests: Live SMS AI, Inbox Controls, Bulk Context, Safety & Isolation."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import status

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import AppointmentWorkflowCase
from app.models.booking import Booking
from app.models.bulk_sms import BulkSmsCampaign, BulkSmsRecipient
from app.models.client import Client
from app.models.outbox import OutboxEvent
from app.models.provider import Provider
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsAiJob, SmsConversationEvent, SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services.assistant.runtime_context import RuntimeContext
from app.services.assistant.runtime_service import TOOL_SERVER_BOUND_KEYS
from app.services.assistant.tools import (
    ALLOWED_TOOL_NAMES,
    AssistantToolEngine,
    get_assistant_tool_definitions,
)
from app.services.booking.appointment_workflow_service import has_active_appointment_workflow_case
from app.services.sms.ai_orchestrator import (
    human_replied_after,
    is_latest_customer_turn,
    process_pending_sms_ai_jobs,
    run_ai_orchestration,
)
from app.services.sms.bulk_campaign_service import (
    build_recent_bulk_campaign_context,
    has_recent_bulk_sms_sent_to_phone,
)
from app.services.sms.inbound_service import is_allowed_au_mobile_sender
from app.services.sms.operations_service import (
    MMS_MAX_BYTES,
    detect_mms_image_type,
    load_mms_image_bytes,
    validate_and_save_mms_image,
)
from app.services.sms.outbound_service import (
    identical_ai_reply_exists_for_customer_turn,
    sanitize_outgoing_urls,
    suppress_recently_sent_links,
    suppress_unrequested_payment_details,
    unsafe_ai_reply_reason,
)
from app.services.sms.outbox_worker import process_pending_sms_outbound_jobs


@pytest.fixture
def port1a_env(db_session):
    """Seed two isolated tenants with admin users, providers, services, accounts, and conversations."""
    t1 = Tenant(
        name="Alpha Studio",
        subdomain="alpha-studio-p1a",
        timezone="Australia/Sydney",
        allow_in_call=True,
        allow_out_call=True,
    )
    t2 = Tenant(
        name="Beta Studio",
        subdomain="beta-studio-p1a",
        timezone="Australia/Melbourne",
        allow_in_call=True,
        allow_out_call=True,
    )
    db_session.add_all([t1, t2])
    db_session.flush()

    u1 = User(
        tenant_id=t1.id,
        login="admin-p1a-t1@example.com",
        email="admin-p1a-t1@example.com",
        password_hash="x",
        role="admin",
        is_active=True,
    )
    u2 = User(
        tenant_id=t2.id,
        login="admin-p1a-t2@example.com",
        email="admin-p1a-t2@example.com",
        password_hash="x",
        role="admin",
        is_active=True,
    )
    db_session.add_all([u1, u2])
    db_session.flush()

    p1 = Provider(tenant_id=t1.id, name="Ava", active=True, allow_in_call=True, allow_out_call=True)
    p2 = Provider(tenant_id=t2.id, name="Blake", active=True, allow_in_call=True, allow_out_call=True)
    db_session.add_all([p1, p2])
    db_session.flush()

    s1 = Service(
        tenant_id=t1.id,
        name="Signature Session",
        duration=60,
        price=200.0,
        active=True,
        allow_in_call=True,
        allow_out_call=True,
        deposit_amount=0.0,
    )
    s2 = Service(
        tenant_id=t2.id,
        name="Other Session",
        duration=45,
        price=150.0,
        active=True,
        allow_in_call=True,
        allow_out_call=False,
        deposit_amount=0.0,
    )
    db_session.add_all([s1, s2])
    db_session.flush()

    db_session.add_all(
        [
            ServiceProvider(tenant_id=t1.id, provider_id=p1.id, service_id=s1.id),
            ServiceProvider(tenant_id=t2.id, provider_id=p2.id, service_id=s2.id),
        ]
    )

    c1 = Client(tenant_id=t1.id, name="Jordan", phone="61411000111", active=True)
    c2 = Client(tenant_id=t2.id, name="Casey", phone="61422000222", active=True)
    db_session.add_all([c1, c2])
    db_session.flush()

    acc1 = SmsAccount(
        tenant_id=t1.id,
        provider_id=p1.id,
        transport_type="simulator",
        display_name="Alpha Line",
        sender_address="61499000111",
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
        autoresponder_enabled=False,
        autoresponder_cooldown_days=30,
        autoresponder_delay_seconds=0,
        ai_debounce_min_seconds=30,
        ai_debounce_max_seconds=120,
        restrict_au_mobile_only=True,
    )
    acc2 = SmsAccount(
        tenant_id=t2.id,
        provider_id=p2.id,
        transport_type="simulator",
        display_name="Beta Line",
        sender_address="61499000222",
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
    )
    db_session.add_all([acc1, acc2])
    db_session.flush()

    conv1 = SmsConversation(
        tenant_id=t1.id,
        provider_id=p1.id,
        sms_account_id=acc1.id,
        customer_address="61411000111",
        client_id=c1.id,
        state="auto-reply",
        ai_enabled=True,
        unread_count=0,
    )
    conv2 = SmsConversation(
        tenant_id=t2.id,
        provider_id=p2.id,
        sms_account_id=acc2.id,
        customer_address="61422000222",
        client_id=c2.id,
        state="auto-reply",
        ai_enabled=True,
        unread_count=0,
    )
    db_session.add_all([conv1, conv2])
    db_session.commit()

    tok1 = create_access_token({"sub": str(u1.id)})
    tok2 = create_access_token({"sub": str(u2.id)})

    return {
        "t1": t1,
        "t2": t2,
        "u1": u1,
        "u2": u2,
        "p1": p1,
        "p2": p2,
        "s1": s1,
        "s2": s2,
        "c1": c1,
        "c2": c2,
        "acc1": acc1,
        "acc2": acc2,
        "conv1": conv1,
        "conv2": conv2,
        "headers1": {"X-Token": tok1, "X-Tenant": t1.subdomain},
        "headers2": {"X-Token": tok2, "X-Tenant": t2.subdomain},
    }


def test_outbox_worker_runs_ai_and_arrival_when_outbound_queue_empty(db_session, port1a_env):
    """Blocker 2: outbox_worker must NOT return early when SmsOutboundJob queue is empty."""
    ai_mock = AsyncMock()
    arrival_mock = MagicMock()
    bulk_mock = AsyncMock()

    with (
        patch("app.services.sms.ai_orchestrator.process_pending_sms_ai_jobs", ai_mock),
        patch("app.services.sms.arrival_service.process_repeated_arrival_alerts", arrival_mock),
        patch("app.services.sms.bulk_campaign_service.process_bulk_sms_campaigns", bulk_mock),
    ):
        asyncio.run(process_pending_sms_outbound_jobs(db_session))

    ai_mock.assert_awaited_once()
    arrival_mock.assert_called_once()
    bulk_mock.assert_awaited_once()


def test_ai_job_claim_transitions_to_processing_and_uses_tool_runtime(db_session, port1a_env):
    """Claimed SmsAiJob transitions to PROCESSING before LLM and runs with use_tool_runtime=True."""
    conv = port1a_env["conv1"]
    acc = port1a_env["acc1"]
    now = datetime.now(timezone.utc)

    inbound = SmsMessage(
        tenant_id=conv.tenant_id,
        provider_id=conv.provider_id,
        sms_account_id=acc.id,
        conversation_id=conv.id,
        body="Hi, any times tomorrow?",
        direction="inbound",
        author_type="customer",
        status="received",
        customer_turn_ref="turn_claim_1",
        occurred_at=now - timedelta(seconds=10),
        received_at=now - timedelta(seconds=10),
    )
    db_session.add(inbound)
    db_session.flush()

    job = SmsAiJob(
        tenant_id=conv.tenant_id,
        conversation_id=conv.id,
        customer_turn_ref="turn_claim_1",
        job_type="ai_reply",
        source_message_id=inbound.id,
        status="PENDING",
        run_at=now - timedelta(seconds=1),
    )
    db_session.add(job)
    db_session.commit()

    observed = {}

    async def fake_orch(db, account, conversation, turn_ref, ai_mode="autopilot", use_tool_runtime=False, source_message_id=None):
        refreshed = db.query(SmsAiJob).filter(SmsAiJob.id == job.id).first()
        observed["status_during_orch"] = refreshed.status
        observed["use_tool_runtime"] = use_tool_runtime
        observed["source_message_id"] = source_message_id
        return True

    with patch("app.services.sms.ai_orchestrator.run_ai_orchestration", side_effect=fake_orch):
        asyncio.run(process_pending_sms_ai_jobs(db_session))

    assert observed["status_during_orch"] == "PROCESSING"
    assert observed["use_tool_runtime"] is True
    assert observed["source_message_id"] == inbound.id
    db_session.refresh(job)
    assert job.status == "PROCESSED"


def test_au_mobile_sender_filter_and_outbound_safety_filters(db_session, port1a_env):
    """Verify AU mobile prefix filter + all 5 outbound safety filters."""
    assert is_allowed_au_mobile_sender("+61411222333") is True
    assert is_allowed_au_mobile_sender("0411 222 333") is True
    assert is_allowed_au_mobile_sender("+14155551234") is False
    assert is_allowed_au_mobile_sender("AlphaSender") is False

    # 1. sanitize_outgoing_urls
    sanitized = sanitize_outgoing_urls("Check https://example.com/book. — thanks!")
    assert "https://" not in sanitized
    assert "example.com/book" in sanitized
    assert "—" not in sanitized

    # 2. suppress_unrequested_payment_details
    assert "cash" not in suppress_unrequested_payment_details("It is $200, cash on arrival only.", "How much is 1 hour?").lower()
    assert "cash" in suppress_unrequested_payment_details("It is $200, cash on arrival only.", "Can I pay by card or cash?").lower()

    # 3. suppress_recently_sent_links
    conv = port1a_env["conv1"]
    now = datetime.now(timezone.utc)
    prior_out = SmsMessage(
        tenant_id=conv.tenant_id,
        provider_id=conv.provider_id,
        sms_account_id=conv.sms_account_id,
        conversation_id=conv.id,
        body="See details at example.com/rates",
        direction="outbound",
        author_type="ai",
        status="sent",
        occurred_at=now - timedelta(minutes=5),
    )
    filtered = suppress_recently_sent_links("Sure! Visit example.com/rates for info.", [prior_out], "Thanks!")
    assert "example.com/rates" not in filtered
    kept = suppress_recently_sent_links("Sure! Visit example.com/rates for info.", [prior_out], "Can you send the link again?")
    assert "example.com/rates" in kept

    # 4. unsafe_ai_reply_reason
    assert unsafe_ai_reply_reason("Under platform rules I cannot share that") == "internal-instruction-leak"
    assert unsafe_ai_reply_reason("Let me check") == "generic-holding-reply"
    assert unsafe_ai_reply_reason("Sorry, that slot is no longer available", requested_booking_confirmed=True) == "contradicts-customer-booking"
    assert unsafe_ai_reply_reason("Booked you in for 2pm tomorrow!") is None

    # 5. identical_ai_reply_exists_for_customer_turn
    db_session.add(
        SmsMessage(
            tenant_id=conv.tenant_id,
            provider_id=conv.provider_id,
            sms_account_id=conv.sms_account_id,
            conversation_id=conv.id,
            body="See you at 2pm!",
            direction="outbound",
            author_type="ai",
            status="sent",
            occurred_at=now,
        )
    )
    db_session.commit()
    assert identical_ai_reply_exists_for_customer_turn(db_session, conv.id, now - timedelta(seconds=5), "See you at 2pm") is True
    assert identical_ai_reply_exists_for_customer_turn(db_session, conv.id, now - timedelta(seconds=5), "Different reply") is False


def test_bulk_campaign_context_and_recent_suppression(db_session, port1a_env):
    """BulkSmsRecipient lookup works tenant-scoped and builds clean Tier 9 context."""
    t1 = port1a_env["t1"]
    t2 = port1a_env["t2"]
    acc1 = port1a_env["acc1"]
    conv1 = port1a_env["conv1"]
    now = datetime.now(timezone.utc)

    campaign = BulkSmsCampaign(
        tenant_id=t1.id,
        sms_account_id=acc1.id,
        name="Weekend Promo",
        body_template="Hey! I have Friday spots open.",
        status="completed",
        sent_count=1,
        last_dispatched_at=now - timedelta(hours=2),
    )
    db_session.add(campaign)
    db_session.flush()

    rcpt = BulkSmsRecipient(
        tenant_id=t1.id,
        campaign_id=campaign.id,
        phone_e164=conv1.customer_address,
        rendered_body="Hey! I have Friday spots open.\nReply STOP to opt out.",
        status="sent",
        sent_at=now - timedelta(hours=2),
    )
    db_session.add(rcpt)
    db_session.commit()

    assert has_recent_bulk_sms_sent_to_phone(db_session, t1.id, acc1.id, conv1.customer_address) is True
    assert has_recent_bulk_sms_sent_to_phone(db_session, t2.id, acc1.id, conv1.customer_address) is False

    ctx = build_recent_bulk_campaign_context(db_session, t1.id, acc1.id, conv1.customer_address)
    assert "Hey! I have Friday spots open." in ctx
    assert "Reply STOP to opt out" not in ctx
    assert build_recent_bulk_campaign_context(db_session, t2.id, acc1.id, conv1.customer_address) == ""


def test_manual_reply_preserves_ai_enabled_and_enforces_human_replied_after(client, db_session, port1a_env):
    """Manual staff reply must NOT force auto-takeover, must cancel pending AI jobs, and trigger human_replied_after."""
    conv = port1a_env["conv1"]
    acc = port1a_env["acc1"]
    now = datetime.now(timezone.utc)

    inbound = SmsMessage(
        tenant_id=conv.tenant_id,
        provider_id=conv.provider_id,
        sms_account_id=acc.id,
        conversation_id=conv.id,
        body="Are you open?",
        direction="inbound",
        author_type="customer",
        status="received",
        customer_turn_ref="turn_staff_1",
        occurred_at=now - timedelta(seconds=30),
        received_at=now - timedelta(seconds=30),
    )
    db_session.add(inbound)
    job = SmsAiJob(
        tenant_id=conv.tenant_id,
        conversation_id=conv.id,
        customer_turn_ref="turn_staff_1",
        status="PENDING",
    )
    db_session.add(job)
    db_session.commit()

    resp = client.post(
        f"/api/admin/sms/conversations/{conv.id}/messages",
        json={"body": "Yes, open until 7pm!", "client_request_id": "req-staff-1"},
        headers=port1a_env["headers1"],
    )
    assert resp.status_code == status.HTTP_200_OK

    db_session.refresh(conv)
    db_session.refresh(job)
    assert conv.ai_enabled is True
    assert conv.state == "auto-reply"
    assert job.status == "CANCELLED"
    assert human_replied_after(db_session, conv.id, inbound.occurred_at) is True


def test_seven_new_tools_registered_and_single_step_autopilot_booking(db_session, port1a_env):
    """All 7 new tools registered in ALLOWED_TOOL_NAMES & TOOL_SERVER_BOUND_KEYS; autopilot single-step booking requires availability evidence."""
    expected_new = {
        "get_current_time",
        "list_booking_services",
        "get_times_today",
        "get_times_tomorrow",
        "get_next_available",
        "check_exact_time",
        "signal_customer_arrival",
    }
    assert expected_new.issubset(ALLOWED_TOOL_NAMES)
    for name in expected_new:
        assert name in TOOL_SERVER_BOUND_KEYS

    engine = AssistantToolEngine(allow_booking_mutations=True)
    ctx = RuntimeContext(
        tenant_id=port1a_env["t1"].id,
        provider_id=port1a_env["p1"].id,
        channel_type="sms",
        channel_account_id=port1a_env["acc1"].id,
        conversation_id=port1a_env["conv1"].id,
    )
    ctx.set_flag("turn_ref", "turn_auto_1")
    ctx.set_flag("auto_confirm_in_autopilot", True)

    # 1. get_current_time & list_booking_services work scoped to tenant 1
    time_res = engine.execute_tool("get_current_time", {}, ctx, db_session)
    assert time_res["success"] is True
    assert time_res["timezone"] == "Australia/Sydney"

    svc_res = engine.execute_tool("list_booking_services", {}, ctx, db_session)
    assert svc_res["success"] is True
    assert [s["name"] for s in svc_res["services"]] == ["Signature Session"]

    # 2. Autopilot propose_booking WITHOUT prior availability evidence MUST fail closed
    target_iso = f"{(datetime.now(timezone.utc) + timedelta(days=3)).date().isoformat()}T14:00:00"
    blocked_res = engine.execute_tool(
        "propose_booking",
        {"service_id": port1a_env["s1"].id, "start_time": target_iso},
        ctx,
        db_session,
    )
    assert blocked_res["success"] is False
    assert "availability" in blocked_res["error"].lower()

    # 3. After checking availability, autopilot propose_booking confirms atomically in 1 step + emits OutboxEvent
    avail_res = engine.execute_tool(
        "check_exact_time",
        {"service_id": str(port1a_env["s1"].id), "start_time": target_iso},
        ctx,
        db_session,
    )
    assert avail_res["success"] is True

    confirm_res = engine.execute_tool(
        "propose_booking",
        {"service_id": port1a_env["s1"].id, "start_time": target_iso},
        ctx,
        db_session,
    )
    assert confirm_res["success"] is True
    assert confirm_res["status"] == "confirmed"
    assert confirm_res["booking_id"] is not None

    outbox = (
        db_session.query(OutboxEvent)
        .filter(OutboxEvent.tenant_id == port1a_env["t1"].id, OutboxEvent.type == "booking.created")
        .first()
    )
    assert outbox is not None


def test_signal_customer_arrival_and_workflow_hard_stop(db_session, port1a_env):
    """signal_customer_arrival marks arrival session; active workflow case triggers has_active_appointment_workflow_case."""
    now = datetime.now(timezone.utc)
    booking = Booking(
        tenant_id=port1a_env["t1"].id,
        client_id=port1a_env["c1"].id,
        provider_id=port1a_env["p1"].id,
        service_id=port1a_env["s1"].id,
        start_time=now + timedelta(minutes=15),
        end_time=now + timedelta(minutes=75),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking)
    db_session.commit()

    engine = AssistantToolEngine(allow_booking_mutations=True)
    ctx = RuntimeContext(
        tenant_id=port1a_env["t1"].id,
        provider_id=port1a_env["p1"].id,
        channel_type="sms",
        channel_account_id=port1a_env["acc1"].id,
        conversation_id=port1a_env["conv1"].id,
    )
    arr_res = engine.execute_tool("signal_customer_arrival", {"note": "Outside now"}, ctx, db_session)
    assert arr_res["success"] is True
    assert arr_res["status"] == "arrived"

    assert has_active_appointment_workflow_case(
        db_session,
        tenant_id=port1a_env["t1"].id,
        conversation_id=port1a_env["conv1"].id,
    ) is False

    wf_case = AppointmentWorkflowCase(
        tenant_id=port1a_env["t1"].id,
        booking_id=booking.id,
        provider_id=port1a_env["p1"].id,
        client_id=port1a_env["c1"].id,
        conversation_id=port1a_env["conv1"].id,
        state="monitoring",
    )
    db_session.add(wf_case)
    db_session.commit()

    assert has_active_appointment_workflow_case(
        db_session,
        tenant_id=port1a_env["t1"].id,
        conversation_id=port1a_env["conv1"].id,
    ) is True


def test_mms_upload_validation_and_tenant_scoped_media_fetch(client, db_session, port1a_env, tmp_path, monkeypatch):
    """MMS upload validates <=5MB, magic bytes, stores on disk (no base64 in DB), and enforces tenant isolation + headers."""
    monkeypatch.setenv("MMS_MEDIA_DIR", str(tmp_path))
    conv1 = port1a_env["conv1"]

    # 1. Invalid magic bytes rejected with 422
    bad_resp = client.post(
        f"/api/admin/sms/conversations/{conv1.id}/messages/mms",
        files={"file": ("evil.jpg", b"not-a-real-jpeg-payload", "image/jpeg")},
        data={"caption": "bad"},
        headers=port1a_env["headers1"],
    )
    assert bad_resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    # 2. Oversized (>5MB) rejected with 413
    oversized = b"\xff\xd8\xff" + (b"\x00" * (MMS_MAX_BYTES + 10))
    big_resp = client.post(
        f"/api/admin/sms/conversations/{conv1.id}/messages/mms",
        files={"file": ("huge.jpg", oversized, "image/jpeg")},
        headers=port1a_env["headers1"],
    )
    assert big_resp.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE

    # 3. Valid PNG succeeds, stores lightweight metadata on disk, serves with no-store + nosniff
    valid_png = b"\x89PNG\r\n\x1a\n" + (b"\x00" * 64)
    ok_resp = client.post(
        f"/api/admin/sms/conversations/{conv1.id}/messages/mms",
        files={"file": ("photo.png", valid_png, "image/png")},
        data={"caption": "Entrance photo", "client_request_id": "mms-req-1"},
        headers=port1a_env["headers1"],
    )
    assert ok_resp.status_code == status.HTTP_200_OK
    msg_id = ok_resp.json()["id"]

    msg_row = db_session.query(SmsMessage).filter(SmsMessage.id == msg_id).first()
    att = msg_row.ai_metadata["attachments"][0]
    assert "media_rel_path" in att
    assert "data" not in att  # No base64 bloat in Postgres JSON

    # Tenant 1 can fetch media with security headers
    media_resp = client.get(
        f"/api/admin/sms/conversations/{conv1.id}/messages/{msg_id}/media",
        headers=port1a_env["headers1"],
    )
    assert media_resp.status_code == status.HTTP_200_OK
    assert media_resp.content == valid_png
    assert media_resp.headers.get("cache-control") == "no-store"
    assert media_resp.headers.get("x-content-type-options") == "nosniff"

    # Tenant 2 CANNOT fetch Tenant 1's media (404 isolation)
    cross_resp = client.get(
        f"/api/admin/sms/conversations/{conv1.id}/messages/{msg_id}/media",
        headers=port1a_env["headers2"],
    )
    assert cross_resp.status_code == status.HTTP_404_NOT_FOUND


def test_soft_delete_and_catch_up_endpoints(client, db_session, port1a_env):
    """DELETE soft-deletes conversation (hiding from list & cancelling AI jobs); POST /catch-up enforces autopilot gate."""
    conv1 = port1a_env["conv1"]
    acc1 = port1a_env["acc1"]

    # 1. Catch-up fails closed with 409 when in draft mode
    acc1.ai_mode = "draft"
    db_session.commit()
    resp_draft = client.post("/api/admin/sms/conversations/catch-up", json={}, headers=port1a_env["headers1"])
    assert resp_draft.status_code == status.HTTP_409_CONFLICT

    # 2. Catch-up succeeds with processed=False when no unanswered messages exist in autopilot
    acc1.ai_mode = "autopilot"
    db_session.commit()
    resp_empty = client.post("/api/admin/sms/conversations/catch-up", json={}, headers=port1a_env["headers1"])
    assert resp_empty.status_code == status.HTTP_200_OK
    assert resp_empty.json()["processed"] is False

    # 3. Soft-delete cancels pending AI jobs and removes conversation from list
    job = SmsAiJob(
        tenant_id=conv1.tenant_id,
        conversation_id=conv1.id,
        customer_turn_ref="turn_del_1",
        status="PENDING",
    )
    db_session.add(job)
    db_session.commit()

    # Cross-tenant delete fails with 404
    assert (
        client.delete(
            f"/api/admin/sms/conversations/{conv1.id}",
            headers=port1a_env["headers2"],
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )

    del_resp = client.delete(
        f"/api/admin/sms/conversations/{conv1.id}",
        headers=port1a_env["headers1"],
    )
    assert del_resp.status_code == status.HTTP_200_OK
    db_session.refresh(conv1)
    db_session.refresh(job)
    assert conv1.deleted_at is not None
    assert job.status == "CANCELLED"

    listed = client.get("/api/admin/sms/conversations", headers=port1a_env["headers1"]).json()
    assert not any(c["id"] == conv1.id for c in listed)


def test_suppress_recently_sent_links_time_window_dangling_colon_and_identity_bypass(port1a_env):
    """Verify >24h link retention, dangling-colon retention, identity/bio bypass, and <24h suppression."""
    from types import SimpleNamespace

    conv = port1a_env["conv1"]
    now = datetime(2026, 6, 15, 12, 0, 0, tzinfo=timezone.utc)

    old_out = SmsMessage(
        tenant_id=conv.tenant_id,
        provider_id=conv.provider_id,
        sms_account_id=conv.sms_account_id,
        conversation_id=conv.id,
        body="See details at example.com/rates",
        direction="outbound",
        author_type="ai",
        status="sent",
        occurred_at=now - timedelta(hours=25),
    )
    recent_out = SmsMessage(
        tenant_id=conv.tenant_id,
        provider_id=conv.provider_id,
        sms_account_id=conv.sms_account_id,
        conversation_id=conv.id,
        body="See details at example.com/rates",
        direction="outbound",
        author_type="ai",
        status="sent",
        occurred_at=now - timedelta(hours=2),
    )
    timeless_out = SimpleNamespace(
        direction="outbound",
        status="sent",
        body="See details at example.com/rates",
    )

    # 1. >24h link retention: prior link older than 24h is NOT suppressed
    retained_old = suppress_recently_sent_links(
        "Sure! Visit example.com/rates for info.",
        [old_out],
        "Thanks!",
        reference_time=now,
    )
    assert "example.com/rates" in retained_old

    # 2. <24h duplicate suppression: recent link IS suppressed when unrequested and no dangling colon
    suppressed_recent = suppress_recently_sent_links(
        "Sure! Visit example.com/rates for info.",
        [recent_out],
        "Thanks!",
        reference_time=now,
    )
    assert "example.com/rates" not in suppressed_recent

    # Timestamp-less history messages are still treated as recent
    suppressed_timeless = suppress_recently_sent_links(
        "Sure! Visit example.com/rates for info.",
        [timeless_out],
        "Thanks!",
        reference_time=now,
    )
    assert "example.com/rates" not in suppressed_timeless

    # 3. Dangling-colon retention: never strip a URL if removal leaves a trailing colon
    kept_colon = suppress_recently_sent_links(
        "You can check my profile here: example.com/rates",
        [recent_out],
        "Sounds good",
        reference_time=now,
    )
    assert kept_colon == "You can check my profile here: example.com/rates"

    # 4. Identity / bio / profile request bypasses recent suppression
    for prompt in (
        "Sorry, who is this?",
        "Who's this?",
        "Sorry I can't remember",
        "Can you send me your bio?",
        "Profile please",
    ):
        kept_identity = suppress_recently_sent_links(
            "Hi! It's Ava, see example.com/rates for my details.",
            [recent_out],
            prompt,
            reference_time=now,
        )
        assert "example.com/rates" in kept_identity, f"Expected link retained for prompt: {prompt!r}"
