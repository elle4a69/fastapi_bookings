"""Comprehensive Port 3A unit & API tests for Late-Client Appointment Monitor."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json

import pytest

from app.api.routers.mobile_app import build_declarative_alert_envelope
from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import (
    AppointmentAssistantMessage,
    AppointmentWorkflowCase,
    AppointmentWorkflowEvent,
)
from app.models.booking import Booking
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.client import Client
from app.models.outbox import OutboxEvent
from app.models.provider import Provider
from app.models.schedule import BlockedTime, ProviderWorkDay
from app.models.service import Service
from app.models.short_link import ShortLink, encrypt_arrival_fragment
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.tenant import Tenant
from app.models.user import User
from app.services.booking import appointment_workflow_service as wf_svc
from app.services.booking import slot_allocation_service
from app.services.booking.appointment_workflow_service import (
    ACTIVE_APPOINTMENT_WORKFLOW_STATES,
    TERMINAL_WORKFLOW_STATES,
    AppointmentWorkflowAIError,
    AppointmentWorkflowConflictError,
    _find_alternative_slots,
    handle_client_workflow_reply,
    process_appointment_workflow_tick,
    reschedule_booking_atomically,
)
from app.services.sms.arrival_service import (
    create_arrival_session,
    handle_inbound_sms_arrival_tunnel,
    mark_customer_arrived,
)
from app.services.sms.operational_settings_service import (
    get_or_create_operational_settings,
    update_operational_settings,
)


def _auth_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def wf_env(db_session):
    """Create isolated synthetic tenants, providers, clients, SMS accounts, and bookings."""
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)

    tenant_a = Tenant(name="SYNTHETIC WF Studio A", subdomain="synthetic-wf-a")
    tenant_b = Tenant(name="SYNTHETIC WF Studio B", subdomain="synthetic-wf-b")
    db_session.add_all([tenant_a, tenant_b])
    db_session.flush()

    # Enable appointment workflow for tenant_a
    cfg_a = get_or_create_operational_settings(db_session, tenant_a.id)
    cfg_a.appointment_workflow_enabled = True
    cfg_a.appointment_grace_minutes = 5
    cfg_a.appointment_followup_interval_minutes = 10
    cfg_a.appointment_max_followups = 2
    cfg_a.appointment_no_show_threshold_minutes = 25
    cfg_a.appointment_ignore_buffer_on_late_reschedule = True
    cfg_a.appointment_auto_reschedule_enabled = True
    cfg_a.appointment_escalate_on_conflict = True
    db_session.flush()

    provider_a1 = Provider(tenant_id=tenant_a.id, name="SYNTHETIC Provider A1", active=True)
    provider_a2 = Provider(tenant_id=tenant_a.id, name="SYNTHETIC Provider A2", active=True)
    provider_b1 = Provider(tenant_id=tenant_b.id, name="SYNTHETIC Provider B1", active=True)
    db_session.add_all([provider_a1, provider_a2, provider_b1])
    db_session.flush()

    db_session.add(
        ProviderWorkDay(
            tenant_id=tenant_a.id,
            provider_id=provider_a1.id,
            weekday=now.weekday(),
            start_time="09:00",
            end_time="17:00",
            is_working=True,
        )
    )
    db_session.flush()

    admin_a = User(
        tenant_id=tenant_a.id,
        login="synthetic-wf-admin-a",
        password_hash="synthetic-not-a-credential",
        role="admin",
    )
    provider_user_a1 = User(
        tenant_id=tenant_a.id,
        login="synthetic-wf-provider-a1",
        password_hash="synthetic-not-a-credential",
        role="provider",
        provider_id=provider_a1.id,
    )
    provider_user_a2 = User(
        tenant_id=tenant_a.id,
        login="synthetic-wf-provider-a2",
        password_hash="synthetic-not-a-credential",
        role="provider",
        provider_id=provider_a2.id,
    )
    admin_b = User(
        tenant_id=tenant_b.id,
        login="synthetic-wf-admin-b",
        password_hash="synthetic-not-a-credential",
        role="admin",
    )
    db_session.add_all([admin_a, provider_user_a1, provider_user_a2, admin_b])
    db_session.flush()

    account_a1 = SmsAccount(
        tenant_id=tenant_a.id,
        provider_id=provider_a1.id,
        transport_type="simulator",
        display_name="SYNTHETIC Line A1",
        sender_address="+61000001001",
        is_enabled=True,
    )
    db_session.add(account_a1)
    db_session.flush()

    client_a1 = Client(
        tenant_id=tenant_a.id,
        name="SYNTHETIC Client A1",
        phone="+61000002001",
        email="synthetic-wf-a1@example.invalid",
        opted_out=False,
        sms_consent=True,
        active=True,
    )
    db_session.add(client_a1)
    db_session.flush()

    conv_a1 = SmsConversation(
        tenant_id=tenant_a.id,
        provider_id=provider_a1.id,
        sms_account_id=account_a1.id,
        customer_address="+61000002001",
        client_id=client_a1.id,
        state="auto-reply",
        is_blocked=False,
    )
    db_session.add(conv_a1)
    db_session.flush()

    service_a = Service(
        tenant_id=tenant_a.id,
        name="SYNTHETIC Consult",
        duration=45,
        price=100.0,
        buffer_before=15,
        buffer_after=15,
        active=True,
    )
    db_session.add(service_a)
    db_session.flush()

    booking_a1 = Booking(
        tenant_id=tenant_a.id,
        client_id=client_a1.id,
        provider_id=provider_a1.id,
        service_id=service_a.id,
        start_time=now,
        end_time=now + timedelta(minutes=45),
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add(booking_a1)
    db_session.flush()
    slot_allocation_service.create_allocations_for_booking(
        db_session,
        booking=booking_a1,
        buffer_before=15,
        buffer_after=15,
    )
    db_session.commit()

    return {
        "now": now,
        "tenant_a": tenant_a,
        "tenant_b": tenant_b,
        "cfg_a": cfg_a,
        "provider_a1": provider_a1,
        "provider_a2": provider_a2,
        "provider_b1": provider_b1,
        "admin_a": admin_a,
        "provider_user_a1": provider_user_a1,
        "provider_user_a2": provider_user_a2,
        "admin_b": admin_b,
        "account_a1": account_a1,
        "client_a1": client_a1,
        "conv_a1": conv_a1,
        "service_a": service_a,
        "booking_a1": booking_a1,
    }


def test_stage_progression_no_minus15m_followup_cadence_and_no_show(
    db_session, wf_env, monkeypatch
):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]

    drafted_calls = []

    async def _fake_openai(messages, *, response_format=None, max_tokens=260, temperature=0.2):
        drafted_calls.append(messages[-1]["content"])
        return "Hi, I noticed we're past your start time — are you on your way?"

    monkeypatch.setattr(wf_svc, "_call_openai_chat", _fake_openai)

    # 1. Opt-in disabled -> skipped unless force=True
    wf_env["cfg_a"].appointment_workflow_enabled = False
    db_session.commit()
    s_disabled = _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=6), tenant_id=tenant_a.id
        )
    )
    assert s_disabled.checked_bookings == 0
    assert s_disabled.cases_created == 0

    # Re-enable
    wf_env["cfg_a"].appointment_workflow_enabled = True
    db_session.commit()

    # 2. Stage 1 (-15m) is completely REMOVED: T-10m and T+2m do NOT open cases or send SMS
    s_before = _run(
        process_appointment_workflow_tick(
            db_session, now=start - timedelta(minutes=10), tenant_id=tenant_a.id
        )
    )
    assert s_before.checked_bookings == 0
    assert s_before.cases_created == 0
    assert s_before.check_ins_sent == 0

    s_grace = _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=2), tenant_id=tenant_a.id
        )
    )
    assert s_grace.checked_bookings == 0
    assert s_grace.cases_created == 0

    # 3. T+6m (past grace_minutes=5): opens case, drafts first-person SMS, sends nudge #1
    s1 = _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=6), tenant_id=tenant_a.id
        )
    )
    assert s1.checked_bookings == 1
    assert s1.cases_created == 1
    assert s1.late_nudges_sent == 1

    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=tenant_a.id, booking_id=booking.id)
        .one()
    )
    assert case.state == "awaiting_client_reply"
    assert case.late_nudge_count == 1
    assert case.lease_until is None
    assert len(drafted_calls) == 1

    # 4. T+8m: idempotent (followup_interval=10m not elapsed yet) -> zero duplicate SMS
    s1_dup = _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=8), tenant_id=tenant_a.id
        )
    )
    assert s1_dup.late_nudges_sent == 0
    assert (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=wf_env["conv_a1"].id, direction="outbound")
        .count()
        == 1
    )

    # 5. T+17m: followup #2 sent (hits max_followups=2)
    s2 = _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=17), tenant_id=tenant_a.id
        )
    )
    assert s2.late_nudges_sent == 1
    db_session.refresh(case)
    assert case.late_nudge_count == 2
    assert (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=wf_env["conv_a1"].id, direction="outbound")
        .count()
        == 2
    )

    # 6. T+26m: past no_show_threshold=25m -> resolved_no_show + urgent alert, NEVER auto-cancels!
    s3 = _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=26), tenant_id=tenant_a.id
        )
    )
    assert s3.escalated == 1
    db_session.refresh(case)
    db_session.refresh(booking)
    assert case.state == "resolved_no_show"
    assert case.requires_user_attention is True
    assert booking.status == BookingStatus.CONFIRMED

    alert_msg = (
        db_session.query(AppointmentAssistantMessage)
        .filter_by(tenant_id=tenant_a.id, case_id=case.id, requires_alert=True)
        .order_by(AppointmentAssistantMessage.id.desc())
        .first()
    )
    assert alert_msg is not None
    action_names = [a["action"] for a in (alert_msg.metadata_json or {}).get("actions", [])]
    assert "cancel_booking" in action_names
    assert "dismiss" in action_names

    # Verify ZERO PII in event metadata
    events = db_session.query(AppointmentWorkflowEvent).filter_by(case_id=case.id).all()
    assert len(events) >= 4
    for ev in events:
        serialized = json.dumps(ev.meta or {})
        assert wf_env["client_a1"].phone not in serialized
        assert wf_env["client_a1"].email not in serialized
        assert wf_env["client_a1"].name not in serialized


def test_openai_failure_fails_closed_with_zero_sms(db_session, wf_env, monkeypatch):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]

    async def _boom(*args, **kwargs):
        raise AppointmentWorkflowAIError("Simulated OpenAI 503")

    monkeypatch.setattr(wf_svc, "_call_openai_chat", _boom)

    summary = _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=6), tenant_id=tenant_a.id
        )
    )
    assert summary.late_nudges_sent == 0
    assert summary.escalated == 1
    assert (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=wf_env["conv_a1"].id, direction="outbound")
        .count()
        == 0
    )

    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=tenant_a.id, booking_id=booking.id)
        .one()
    )
    assert case.state == "failed"
    assert case.requires_user_attention is True
    assert case.escalation_reason == "ai_draft_failed"


def test_dual_arrival_hooks_resolve_active_workflow_case(db_session, wf_env, monkeypatch):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]
    conv = wf_env["conv_a1"]

    async def _fake_openai(*args, **kwargs):
        return "Hi, checking if you're on your way?"

    monkeypatch.setattr(wf_svc, "_call_openai_chat", _fake_openai)

    # Open active workflow case at T+6m
    _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=6), tenant_id=tenant_a.id
        )
    )
    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=tenant_a.id, booking_id=booking.id)
        .one()
    )
    assert case.state == "awaiting_client_reply"

    # Hook 1: Public web check-in (mark_customer_arrived) resolves active workflow case
    inv = create_arrival_session(
        db_session,
        tenant_id=tenant_a.id,
        booking_id=booking.id,
        conversation_id=conv.id,
        now=start,
    )
    db_session.commit()

    mark_customer_arrived(
        db_session,
        token=inv.token,
        now=start + timedelta(minutes=7),
        enforce_window=False,
    )
    db_session.commit()
    db_session.refresh(case)
    assert case.state == "resolved_arrived"
    assert case.resolution_reason == "client_arrived_web"
    assert case.requires_user_attention is False

    # Hook 2: Inbound SMS arrival tunnel resolves a second active workflow case
    booking2 = Booking(
        tenant_id=tenant_a.id,
        client_id=wf_env["client_a1"].id,
        provider_id=wf_env["provider_a1"].id,
        service_id=wf_env["service_a"].id,
        start_time=start + timedelta(hours=3),
        end_time=start + timedelta(hours=3, minutes=45),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking2)
    db_session.flush()

    case2 = AppointmentWorkflowCase(
        tenant_id=tenant_a.id,
        booking_id=booking2.id,
        provider_id=wf_env["provider_a1"].id,
        client_id=wf_env["client_a1"].id,
        conversation_id=conv.id,
        state="awaiting_client_reply",
        requires_user_attention=True,
    )
    db_session.add(case2)
    create_arrival_session(
        db_session,
        tenant_id=tenant_a.id,
        booking_id=booking2.id,
        conversation_id=conv.id,
        now=start + timedelta(hours=2, minutes=50),
    )
    db_session.commit()

    tunnel_res = handle_inbound_sms_arrival_tunnel(
        db_session,
        conversation=conv,
        inbound_body="I have arrived outside",
        now=start + timedelta(hours=3, minutes=2),
    )
    db_session.commit()
    assert tunnel_res is not None
    db_session.refresh(case2)
    assert case2.state == "resolved_arrived"
    assert case2.resolution_reason == "client_arrived_sms"


@pytest.mark.parametrize(
    "block_mode,expected_reason",
    [
        ("opted_out", "client_opted_out"),
        ("blocked_conv", "conversation_blocked"),
        ("disabled_account", "sms_account_disabled"),
        ("human_takeover", "conversation_human_takeover"),
        ("missing_phone", "client_missing_phone"),
    ],
)
def test_fail_closed_outreach_guards(db_session, wf_env, block_mode, expected_reason):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]

    if block_mode == "opted_out":
        wf_env["client_a1"].opted_out = True
    elif block_mode == "blocked_conv":
        wf_env["conv_a1"].is_blocked = True
    elif block_mode == "disabled_account":
        wf_env["account_a1"].is_enabled = False
    elif block_mode == "human_takeover":
        wf_env["conv_a1"].state = "taken-over"
    elif block_mode == "missing_phone":
        wf_env["client_a1"].phone = ""
    db_session.commit()

    summary = _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=6), tenant_id=tenant_a.id
        )
    )
    assert summary.late_nudges_sent == 0
    assert summary.escalated == 1
    assert (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=wf_env["conv_a1"].id, direction="outbound")
        .count()
        == 0
    )

    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=tenant_a.id, booking_id=booking.id)
        .one()
    )
    assert case.state == "failed"
    assert case.requires_user_attention is True
    assert case.escalation_reason == expected_reason


def test_inbound_reply_running_late_autonomous_reschedule_and_phone_scrub(
    db_session, wf_env, monkeypatch
):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]
    conv = wf_env["conv_a1"]

    # Create active arrival session + ShortLink so confirmation SMS includes /a/{code}
    inv = create_arrival_session(
        db_session,
        tenant_id=tenant_a.id,
        booking_id=booking.id,
        conversation_id=conv.id,
        now=start - timedelta(minutes=15),
    )
    short_link = ShortLink(
        tenant_id=tenant_a.id,
        code="AbC123xY",
        kind="arrival",
        encrypted_fragment=encrypt_arrival_fragment(inv.token),
        arrival_session_id=inv.session.id,
        created_at=start - timedelta(minutes=15),
    )
    db_session.add(short_link)

    case = AppointmentWorkflowCase(
        tenant_id=tenant_a.id,
        booking_id=booking.id,
        provider_id=wf_env["provider_a1"].id,
        client_id=wf_env["client_a1"].id,
        conversation_id=conv.id,
        state="awaiting_client_reply",
        monitored_start_time=start,
        late_nudge_count=1,
    )
    db_session.add(case)
    db_session.flush()

    inbound = SmsMessage(
        tenant_id=tenant_a.id,
        provider_id=wf_env["provider_a1"].id,
        sms_account_id=wf_env["account_a1"].id,
        conversation_id=conv.id,
        body="Sorry running 20 mins late, call me on 0412 345 678 if needed",
        normalized_body="sorry running 20 mins late, call me on 0412 345 678 if needed",
        direction="inbound",
        author_type="customer",
        status="received",
        occurred_at=start + timedelta(minutes=6),
        received_at=start + timedelta(minutes=6),
    )
    db_session.add(inbound)
    db_session.commit()

    async def _fake_openai(messages, *, response_format=None, max_tokens=260, temperature=0.2):
        if response_format is not None:
            return json.dumps(
                {
                    "intent": "running_late",
                    "eta_minutes": 20,
                    "requested_time_iso": None,
                    "chosen_slot_index": None,
                    "summary": "Client is running 20 minutes late.",
                }
            )
        return "No problem! I've moved your appointment to 10:30 UTC. Tap /a/AbC123xY when you arrive."

    monkeypatch.setattr(wf_svc, "_call_openai_chat", _fake_openai)

    updated = _run(
        handle_client_workflow_reply(
            db_session, conv, inbound, now=start + timedelta(minutes=6)
        )
    )
    db_session.commit()
    assert updated is not None
    db_session.refresh(booking)
    db_session.refresh(updated)

    # Booking autonomously moved to 10:30 UTC (ceil_15m(10:06 + 20m) = 10:30), CONFIRMED preserved
    assert booking.status == BookingStatus.CONFIRMED
    assert booking.start_time.replace(tzinfo=timezone.utc) == start + timedelta(minutes=30)
    assert updated.state == "monitoring"
    assert updated.late_nudge_count == 0
    # Phone number scrubbed from context_json
    assert "0412" not in json.dumps(updated.context_json or {})
    assert "[redacted-phone]" in (updated.context_json or {}).get("last_client_reply", "")

    # Confirmation SMS sent with /a/AbC123xY
    outbound = (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=conv.id, direction="outbound")
        .order_by(SmsMessage.id.desc())
        .first()
    )
    assert outbound is not None
    assert "/a/AbC123xY" in outbound.body


def test_in_call_vs_out_call_buffer_override_and_find_alternative_slots(
    db_session, wf_env
):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]

    # Place another booking at 11:30-12:15 (its 15m buffer_before occupies 11:15)
    other_start = start + timedelta(hours=1, minutes=30)
    other_end = other_start + timedelta(minutes=45)
    other = Booking(
        tenant_id=tenant_a.id,
        client_id=wf_env["client_a1"].id,
        provider_id=wf_env["provider_a1"].id,
        service_id=wf_env["service_a"].id,
        start_time=other_start,
        end_time=other_end,
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add(other)
    db_session.flush()
    slot_allocation_service.create_allocations_for_booking(
        db_session, booking=other, buffer_before=15, buffer_after=15
    )
    db_session.commit()

    # Target 10:30-11:15: with buffer_after=15m this overlaps 11:15 (CONFLICT),
    # but with ignore_buffers=True on in_call, operational window is [10:30, 11:15) -> SUCCEEDS!
    tight_start = start + timedelta(minutes=30)
    tight_end = tight_start + timedelta(minutes=45)

    with pytest.raises(AppointmentWorkflowConflictError):
        reschedule_booking_atomically(
            db_session,
            tenant_id=tenant_a.id,
            booking_id=booking.id,
            new_start=tight_start,
            new_end=tight_end,
            ignore_buffers=False,
        )

    moved = reschedule_booking_atomically(
        db_session,
        tenant_id=tenant_a.id,
        booking_id=booking.id,
        new_start=tight_start,
        new_end=tight_end,
        ignore_buffers=True,
    )
    db_session.commit()
    assert moved.start_time.replace(tzinfo=timezone.utc) == tight_start

    # Out-call booking MUST NOT ignore buffers/travel windows even when ignore_buffers=True
    wf_env["service_a"].outcall_buffer_before = 15
    wf_env["service_a"].outcall_buffer_after = 15
    booking.service_mode = "out_call"
    db_session.commit()
    with pytest.raises(AppointmentWorkflowConflictError):
        reschedule_booking_atomically(
            db_session,
            tenant_id=tenant_a.id,
            booking_id=booking.id,
            new_start=tight_start,
            new_end=tight_end,
            ignore_buffers=True,
        )

    # _find_alternative_slots excludes booking's own allocations & returns up to 3 same-day slots
    booking.service_mode = "in_call"
    db_session.commit()
    alts = _find_alternative_slots(
        db_session,
        booking=booking,
        now_utc=start + timedelta(minutes=10),
        ignore_buffers=True,
        max_slots=3,
    )
    assert len(alts) == 3
    assert all("start_time" in s and "end_time" in s for s in alts)


def test_inbound_cancel_never_auto_cancels_and_cancel_booking_full_parity(
    client, db_session, wf_env, monkeypatch
):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]
    conv = wf_env["conv_a1"]

    inv = create_arrival_session(
        db_session,
        tenant_id=tenant_a.id,
        booking_id=booking.id,
        conversation_id=conv.id,
        now=start - timedelta(minutes=15),
    )
    short_link = ShortLink(
        tenant_id=tenant_a.id,
        code="Cancel99",
        kind="arrival",
        encrypted_fragment=encrypt_arrival_fragment(inv.token),
        arrival_session_id=inv.session.id,
        created_at=start - timedelta(minutes=15),
    )
    db_session.add(short_link)

    case = AppointmentWorkflowCase(
        tenant_id=tenant_a.id,
        booking_id=booking.id,
        provider_id=wf_env["provider_a1"].id,
        client_id=wf_env["client_a1"].id,
        conversation_id=conv.id,
        state="awaiting_client_reply",
        monitored_start_time=start,
    )
    db_session.add(case)
    db_session.flush()

    inbound = SmsMessage(
        tenant_id=tenant_a.id,
        provider_id=wf_env["provider_a1"].id,
        sms_account_id=wf_env["account_a1"].id,
        conversation_id=conv.id,
        body="Sorry I can't make it today, please cancel",
        normalized_body="sorry i can't make it today, please cancel",
        direction="inbound",
        author_type="customer",
        status="received",
        occurred_at=start + timedelta(minutes=7),
        received_at=start + timedelta(minutes=7),
    )
    db_session.add(inbound)
    db_session.commit()

    async def _fake_cancel(*args, **kwargs):
        return json.dumps(
            {
                "intent": "cancel",
                "eta_minutes": None,
                "requested_time_iso": None,
                "chosen_slot_index": None,
                "summary": "Client asked to cancel.",
            }
        )

    monkeypatch.setattr(wf_svc, "_call_openai_chat", _fake_cancel)

    updated = _run(
        handle_client_workflow_reply(
            db_session, conv, inbound, now=start + timedelta(minutes=7)
        )
    )
    db_session.commit()
    db_session.refresh(booking)
    assert updated.state == "awaiting_user_decision"
    assert updated.requires_user_attention is True
    # NEVER auto-cancelled!
    assert booking.status == BookingStatus.CONFIRMED

    # Now operator clicks 1-tap cancel_booking via API -> full parity!
    resp = client.post(
        f"/api/admin/appointment-workflows/{case.id}/actions/cancel_booking",
        headers=_auth_headers(tenant_a, wf_env["admin_a"]),
        json={},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["state"] == "resolved"
    assert resp.json()["resolution_reason"] == "cancelled_by_operator"

    db_session.refresh(booking)
    db_session.refresh(inv.session)
    db_session.refresh(short_link)
    assert booking.status == BookingStatus.CANCELLED
    assert (
        db_session.query(BookingSlotAllocation)
        .filter_by(booking_id=booking.id)
        .count()
        == 0
    )
    assert inv.session.status == "closed"
    assert inv.session.closed_at is not None
    assert short_link.revoked_at is not None

    outbox = (
        db_session.query(OutboxEvent)
        .filter_by(tenant_id=tenant_a.id, type="booking.cancelled")
        .order_by(OutboxEvent.id.desc())
        .first()
    )
    assert outbox is not None


def test_atomic_reschedule_happy_path_and_conflict_rollback(db_session, wf_env):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]
    admin_a = wf_env["admin_a"]

    other_start = start + timedelta(hours=2)
    other_end = other_start + timedelta(minutes=45)
    other_booking = Booking(
        tenant_id=tenant_a.id,
        client_id=wf_env["client_a1"].id,
        provider_id=wf_env["provider_a1"].id,
        service_id=wf_env["service_a"].id,
        start_time=other_start,
        end_time=other_end,
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(other_booking)
    db_session.flush()
    slot_allocation_service.create_allocations_for_booking(
        db_session, booking=other_booking, buffer_before=15, buffer_after=15
    )
    db_session.commit()

    orig_slots = sorted(
        a.slot_start
        for a in db_session.query(BookingSlotAllocation)
        .filter_by(booking_id=booking.id)
        .all()
    )
    assert len(orig_slots) > 0

    with pytest.raises(AppointmentWorkflowConflictError):
        reschedule_booking_atomically(
            db_session,
            tenant_id=tenant_a.id,
            booking_id=booking.id,
            new_start=other_start,
            new_end=other_end,
            actor_user_id=admin_a.id,
        )
    db_session.commit()

    db_session.refresh(booking)
    assert booking.start_time.replace(tzinfo=timezone.utc) == start
    after_conflict_slots = sorted(
        a.slot_start
        for a in db_session.query(BookingSlotAllocation)
        .filter_by(booking_id=booking.id)
        .all()
    )
    assert after_conflict_slots == orig_slots

    blocked_start = start + timedelta(hours=4)
    blocked_end = blocked_start + timedelta(hours=1)
    db_session.add(
        BlockedTime(
            tenant_id=tenant_a.id,
            provider_id=wf_env["provider_a1"].id,
            start_time=blocked_start,
            end_time=blocked_end,
            reason="SYNTHETIC Break",
            active=True,
        )
    )
    db_session.commit()

    with pytest.raises(AppointmentWorkflowConflictError):
        reschedule_booking_atomically(
            db_session,
            tenant_id=tenant_a.id,
            booking_id=booking.id,
            new_start=blocked_start,
            new_end=blocked_start + timedelta(minutes=45),
            actor_user_id=admin_a.id,
        )

    happy_start = start + timedelta(hours=6)
    happy_end = happy_start + timedelta(minutes=45)
    updated_booking = reschedule_booking_atomically(
        db_session,
        tenant_id=tenant_a.id,
        booking_id=booking.id,
        new_start=happy_start,
        new_end=happy_end,
        actor_user_id=admin_a.id,
    )
    db_session.commit()

    assert updated_booking.status == BookingStatus.CONFIRMED
    assert updated_booking.start_time.replace(tzinfo=timezone.utc) == happy_start


def test_api_static_routes_provider_scoping_enquiry_and_alert_ack(
    client, db_session, wf_env, monkeypatch
):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    tenant_b = wf_env["tenant_b"]

    case = AppointmentWorkflowCase(
        tenant_id=tenant_a.id,
        booking_id=wf_env["booking_a1"].id,
        provider_id=wf_env["provider_a1"].id,
        client_id=wf_env["client_a1"].id,
        conversation_id=wf_env["conv_a1"].id,
        state="awaiting_user_decision",
        requires_user_attention=True,
        monitored_start_time=start,
    )
    db_session.add(case)
    db_session.flush()

    msg = AppointmentAssistantMessage(
        tenant_id=tenant_a.id,
        provider_id=wf_env["provider_a1"].id,
        case_id=case.id,
        booking_id=wf_env["booking_a1"].id,
        sender="assistant",
        text="Client is running late.",
        requires_alert=True,
    )
    db_session.add(msg)
    db_session.commit()

    # Static route GET /assistant/thread is NOT shadowed by /{case_id}
    res_p1_thread = client.get(
        "/api/admin/appointment-workflows/assistant/thread",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a1"]),
    )
    assert res_p1_thread.status_code == 200, res_p1_thread.text
    assert res_p1_thread.json()["unacked_alert_count"] == 1
    assert len(res_p1_thread.json()["messages"]) == 1

    # Provider A2 cannot see Provider A1's messages or cases
    res_p2_thread = client.get(
        "/api/admin/appointment-workflows/assistant/thread",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a2"]),
    )
    assert res_p2_thread.status_code == 200
    assert res_p2_thread.json()["messages"] == []

    # Tenant B admin cannot see Tenant A's thread
    res_b_thread = client.get(
        "/api/admin/appointment-workflows/assistant/thread",
        headers=_auth_headers(tenant_b, wf_env["admin_b"]),
    )
    assert res_b_thread.status_code == 200
    assert res_b_thread.json()["messages"] == []

    # Operator enquiry succeeds with OpenAI and scrubs phone numbers
    async def _fake_reply(*args, **kwargs):
        return "Booking #1 is currently awaiting your decision."

    monkeypatch.setattr(wf_svc, "_call_openai_chat", _fake_reply)
    res_enq = client.post(
        "/api/admin/appointment-workflows/assistant/message",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a1"]),
        json={"text": "Status on client 0412 345 678?", "case_id": case.id},
    )
    assert res_enq.status_code == 200, res_enq.text
    assert "0412" not in res_enq.json()["user_message"]["text"]
    assert "[redacted-phone]" in res_enq.json()["user_message"]["text"]
    assert "awaiting your decision" in res_enq.json()["assistant_message"]["text"]

    # Operator enquiry fails closed (503) when OpenAI errors
    async def _fail_reply(*args, **kwargs):
        raise AppointmentWorkflowAIError("OpenAI down")

    monkeypatch.setattr(wf_svc, "_call_openai_chat", _fail_reply)
    res_enq_fail = client.post(
        "/api/admin/appointment-workflows/assistant/message",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a1"]),
        json={"text": "Any update?"},
    )
    assert res_enq_fail.status_code == 503

    # Ack alerts
    res_ack = client.post(
        "/api/admin/appointment-workflows/alerts/ack",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a1"]),
        json={"case_id": case.id},
    )
    assert res_ack.status_code == 200, res_ack.text
    assert res_ack.json()["acked_messages"] == 1
    assert res_ack.json()["acked_cases"] == 1


def test_mobile_sse_envelope_mapping_for_workflow_alerts():
    urgent_env = build_declarative_alert_envelope(
        "appointment_workflow_alert",
        {
            "caseId": 42,
            "bookingId": 99,
            "severity": "urgent",
            "title": "Client No-Show Escalation",
            "bodyLines": ["Booking #99 is 25m late. Phone 0412 345 678"],
        },
    )
    assert urgent_env["category"] == "appointment_workflow"
    assert urgent_env["behavior"] == "continuous_until_ack"
    assert urgent_env["deepLinkPath"] == "/admin/sms-assistant?tab=workflows"
    assert urgent_env["targetAlertId"] == "workflow:42"
    assert urgent_env["ackEndpoint"] == "/api/mobile/appointment-workflows/42/ack"
    assert "0412" not in urgent_env["bodyLines"][0]

    no_case_env = build_declarative_alert_envelope(
        "appointment_workflow_alert",
        {"severity": "normal", "title": "General Workflow Alert", "bodyLines": ["Check queue."]},
    )
    assert no_case_env["ackEndpoint"] == "/api/mobile/appointment-workflows/alerts/ack"

    normal_env = build_declarative_alert_envelope(
        "appointment_workflow_alert",
        {
            "caseId": 42,
            "severity": "normal",
            "title": "Booking Rescheduled",
            "bodyLines": ["Moved to 10:30 UTC."],
        },
    )
    assert normal_env["behavior"] == "burst"
    assert normal_env["category"] == "appointment_workflow"

    acked_env = build_declarative_alert_envelope(
        "appointment_workflow_alert_acked",
        {"caseId": 42},
    )
    assert acked_env["behavior"] == "silence"
    assert acked_env["category"] == "appointment_workflow"
    assert acked_env["targetAlertId"] == "workflow:42"
    assert acked_env["ackEndpoint"] is None


def test_unlinked_provider_user_fails_closed_with_403(client, db_session, wf_env):
    """A provider-role user with provider_id=None must receive HTTP 403 on all workflow endpoints."""
    tenant_a = wf_env["tenant_a"]
    case = AppointmentWorkflowCase(
        tenant_id=tenant_a.id,
        booking_id=wf_env["booking_a1"].id,
        provider_id=wf_env["provider_a1"].id,
        client_id=wf_env["client_a1"].id,
        conversation_id=wf_env["conv_a1"].id,
        state="monitoring",
    )
    db_session.add(case)
    db_session.commit()

    unlinked_provider = User(
        tenant_id=tenant_a.id,
        login="synthetic-wf-unlinked-provider",
        password_hash="synthetic-not-a-credential",
        role="provider",
        provider_id=None,
    )
    db_session.add(unlinked_provider)
    db_session.commit()

    headers = _auth_headers(tenant_a, unlinked_provider)

    assert client.get("/api/admin/appointment-workflows", headers=headers).status_code == 403
    assert client.get("/api/admin/appointment-workflows/assistant/thread", headers=headers).status_code == 403
    assert client.post("/api/admin/appointment-workflows/assistant/message", headers=headers, json={"text": "hi"}).status_code == 403
    assert client.post("/api/admin/appointment-workflows/alerts/ack", headers=headers, json={}).status_code == 403
    assert client.post("/api/admin/appointment-workflows/run-check", headers=headers).status_code == 403
    assert client.get(f"/api/admin/appointment-workflows/{case.id}", headers=headers).status_code == 403
    assert client.post(f"/api/admin/appointment-workflows/{case.id}/actions/dismiss", headers=headers, json={}).status_code == 403
    assert "resolved_arrived" in TERMINAL_WORKFLOW_STATES
    assert "awaiting_client_reply" in ACTIVE_APPOINTMENT_WORKFLOW_STATES


def test_mobile_cookie_auth_workflow_alert_ack_and_fail_closed(client, db_session, wf_env):
    """Android/mobile cookie-authenticated user (assistant_ui_admin_session, no Authorization header)
    can acknowledge workflow alerts via emitted ackEndpoint; unauth/cross-tenant/unlinked fail closed.
    """
    tenant_a = wf_env["tenant_a"]
    tenant_b = wf_env["tenant_b"]

    case = AppointmentWorkflowCase(
        tenant_id=tenant_a.id,
        booking_id=wf_env["booking_a1"].id,
        provider_id=wf_env["provider_a1"].id,
        client_id=wf_env["client_a1"].id,
        conversation_id=wf_env["conv_a1"].id,
        state="awaiting_user_decision",
        requires_user_attention=True,
    )
    db_session.add(case)
    db_session.flush()

    msg = AppointmentAssistantMessage(
        tenant_id=tenant_a.id,
        provider_id=wf_env["provider_a1"].id,
        case_id=case.id,
        booking_id=wf_env["booking_a1"].id,
        sender="assistant",
        text="Needs attention",
        requires_alert=True,
    )
    db_session.add(msg)

    unlinked_provider = User(
        tenant_id=tenant_a.id,
        login="synthetic-wf-mobile-unlinked",
        password_hash="synthetic-not-a-credential",
        role="provider",
        provider_id=None,
    )
    db_session.add(unlinked_provider)
    db_session.commit()

    env = build_declarative_alert_envelope(
        "appointment_workflow_alert",
        {"caseId": case.id, "severity": "urgent", "bodyLines": ["Needs attention"]},
    )
    ack_url = env["ackEndpoint"]
    assert ack_url == f"/api/mobile/appointment-workflows/{case.id}/ack"

    # 1. Unauthenticated -> 401
    res_unauth = client.post(ack_url, headers={"X-Tenant": tenant_a.subdomain})
    assert res_unauth.status_code == 401

    # 2. Cross-tenant cookie -> 403
    token_b = create_access_token({"sub": str(wf_env["admin_b"].id), "tenant_id": tenant_b.id})
    client.cookies.set("assistant_ui_admin_session", token_b)
    res_cross = client.post(ack_url, headers={"X-Tenant": tenant_a.subdomain})
    assert res_cross.status_code == 403

    # 3. Unlinked provider cookie -> 403
    token_unlinked = create_access_token(
        {"sub": str(unlinked_provider.id), "tenant_id": tenant_a.id}
    )
    client.cookies.set("assistant_ui_admin_session", token_unlinked)
    res_unlinked = client.post(ack_url, headers={"X-Tenant": tenant_a.subdomain})
    assert res_unlinked.status_code == 403

    # 4. Valid cookie-only mobile user (no Authorization/X-Token header) -> 200 OK & silences alert
    token_p1 = create_access_token(
        {"sub": str(wf_env["provider_user_a1"].id), "tenant_id": tenant_a.id}
    )
    client.cookies.set("assistant_ui_admin_session", token_p1)
    res_ok = client.post(ack_url, headers={"X-Tenant": tenant_a.subdomain})
    assert res_ok.status_code == 200, res_ok.text
    assert res_ok.json()["acked_messages"] == 1
    assert res_ok.json()["acked_cases"] == 1

    db_session.refresh(case)
    db_session.refresh(msg)
    assert case.requires_user_attention is False
    assert msg.alert_acked_at is not None
    client.cookies.clear()


def test_long_eta_overdue_reconciled_outside_discovery_window(db_session, wf_env):
    """A long-ETA case whose booking.start_time aged past no_show_threshold + 5m still escalates
    when expected_arrival_at + 10m passes.
    """
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]

    case = AppointmentWorkflowCase(
        tenant_id=tenant_a.id,
        booking_id=booking.id,
        provider_id=wf_env["provider_a1"].id,
        client_id=wf_env["client_a1"].id,
        conversation_id=wf_env["conv_a1"].id,
        state="eta_received",
        reported_eta_minutes=45,
        reported_eta_at=start + timedelta(minutes=5),
        expected_arrival_at=start + timedelta(minutes=50),
    )
    db_session.add(case)
    db_session.commit()

    # T+65m: well past discovery window (25 + 5 = 30m) AND past expected_arrival_at + 10m (60m)
    summary = _run(
        process_appointment_workflow_tick(
            db_session, now=start + timedelta(minutes=65), tenant_id=tenant_a.id
        )
    )
    db_session.commit()
    assert summary.escalated == 1
    db_session.refresh(case)
    db_session.refresh(booking)
    assert case.state == "resolved_no_show"
    assert case.resolution_reason == "eta_overdue"
    assert case.requires_user_attention is True
    assert booking.status == BookingStatus.CONFIRMED
