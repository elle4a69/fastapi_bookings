"""Phase B regression test suite: Multi-Client Overlap & Overrun Juggling Engine."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json

import pytest

from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import (
    AppointmentAssistantMessage,
    AppointmentWorkflowCase,
    AppointmentWorkflowEvent,
)
from app.models.booking import Booking
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.client import Client
from app.models.provider import Provider
from app.models.schedule import ProviderWorkDay
from app.models.service import Service
from app.models.short_link import ShortLink, encrypt_arrival_fragment
from app.models.simulation import SimulationActor, SimulationSession
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalMessage, SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.tenant import Tenant
from app.services.booking import appointment_workflow_service as wf_svc
from app.services.booking import slot_allocation_service
from app.services.booking.appointment_workflow_service import (
    AppointmentWorkflowAIError,
    _assert_discreet_overrun_copy,
    _is_shift_conflict_free,
    _mentions_other_appointment,
    _resolve_provider_day_window,
    handle_client_workflow_reply,
    has_active_appointment_workflow_case,
    process_appointment_workflow_tick,
    reschedule_booking_atomically,
    resolve_case_on_arrival,
)
from app.services.simulation import lifecycle_runner
from app.services.sms.operational_settings_service import get_or_create_operational_settings


def _run(coro):
    return asyncio.run(coro)


def _create_booking_with_slots(
    db_session,
    *,
    tenant_id: int,
    provider_id: int,
    client: Client,
    service: Service,
    start_time: datetime,
    end_time: datetime,
) -> Booking:
    booking = Booking(
        tenant_id=tenant_id,
        provider_id=provider_id,
        client_id=client.id,
        service_id=service.id,
        start_time=start_time,
        end_time=end_time,
        status=BookingStatus.CONFIRMED,
        client_name=client.name,
        service_mode="in_call",
    )
    db_session.add(booking)
    db_session.flush()
    slot_allocation_service.create_allocations_for_booking(
        db_session,
        booking=booking,
        buffer_before=service.buffer_before or 0,
        buffer_after=service.buffer_after or 0,
    )
    db_session.flush()
    return booking


@pytest.fixture
def overrun_env(db_session):
    """Isolated synthetic environment with Australia/Hobart timezone and Clients A, B, C."""
    # Tuesday 2026-12-15 13:00 AEDT (UTC+11) == 2026-12-15 02:00 UTC
    base_utc = datetime(2026, 12, 15, 2, 0, 0, tzinfo=timezone.utc)

    tenant = Tenant(
        name="SYNTHETIC Hobart Studio",
        subdomain="synthetic-hobart-overrun",
        timezone="Australia/Hobart",
        is_sandbox=True,
    )
    other_tenant = Tenant(
        name="SYNTHETIC Other Studio",
        subdomain="synthetic-other-overrun",
        timezone="Australia/Hobart",
    )
    db_session.add_all([tenant, other_tenant])
    db_session.flush()

    cfg = get_or_create_operational_settings(db_session, tenant.id)
    cfg.appointment_workflow_enabled = True
    cfg.appointment_grace_minutes = 5
    cfg.appointment_followup_interval_minutes = 10
    cfg.appointment_max_followups = 2
    cfg.appointment_no_show_threshold_minutes = 25
    cfg.appointment_ignore_buffer_on_late_reschedule = True
    cfg.appointment_auto_reschedule_enabled = True
    cfg.appointment_escalate_on_conflict = True
    db_session.flush()

    provider = Provider(tenant_id=tenant.id, name="Tori", active=True)
    other_provider = Provider(tenant_id=other_tenant.id, name="Other", active=True)
    db_session.add_all([provider, other_provider])
    db_session.flush()

    # Local Hobart weekday for 2026-12-15 is Tuesday (weekday=1), working 09:00-17:00 AEDT
    db_session.add(
        ProviderWorkDay(
            tenant_id=tenant.id,
            provider_id=provider.id,
            weekday=1,
            start_time="09:00",
            end_time="17:00",
            is_working=True,
        )
    )
    db_session.flush()

    service = Service(
        tenant_id=tenant.id,
        name="Relaxation Session",
        duration=60,
        price=200.0,
        buffer_before=0,
        buffer_after=0,
        active=True,
    )
    db_session.add(service)
    db_session.flush()

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name="SYNTHETIC Line",
        sender_address="+61491570000",
        is_enabled=True,
    )
    db_session.add(account)
    db_session.flush()

    client_a = Client(
        tenant_id=tenant.id,
        name="SecretClientAlpha",
        phone="+61491570101",
        email="alpha@example.invalid",
        opted_out=False,
        sms_consent=True,
        active=True,
    )
    client_b = Client(
        tenant_id=tenant.id,
        name="Benny",
        phone="+61491570102",
        email="benny@example.invalid",
        opted_out=False,
        sms_consent=True,
        active=True,
    )
    client_c = Client(
        tenant_id=tenant.id,
        name="Charlie",
        phone="+61491570103",
        email="charlie@example.invalid",
        opted_out=False,
        sms_consent=True,
        active=True,
    )
    db_session.add_all([client_a, client_b, client_c])
    db_session.flush()

    conv_b = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        client_id=client_b.id,
        customer_address=client_b.phone,
        state="auto-reply",
        last_activity_at=base_utc,
    )
    db_session.add(conv_b)
    db_session.flush()

    # Client A: 13:00-14:00 AEDT (02:00-03:00 UTC), entered room 15m late (02:15 UTC) -> effective end 03:15 UTC
    booking_a = _create_booking_with_slots(
        db_session,
        tenant_id=tenant.id,
        provider_id=provider.id,
        client=client_a,
        service=service,
        start_time=base_utc,
        end_time=base_utc + timedelta(minutes=60),
    )
    sess_a = SmsArrivalSession(
        booking_id=booking_a.id,
        conversation_id=conv_b.id,
        token="tok_a_overrun",
        status="in_room",
        arrived_at=base_utc + timedelta(minutes=12),
        acknowledged_at=base_utc + timedelta(minutes=13),
        room_details_sent_at=base_utc + timedelta(minutes=15),
        expires_at=base_utc + timedelta(hours=4),
    )
    db_session.add(sess_a)

    # Client B: 14:00-15:00 AEDT (03:00-04:00 UTC) -> collides with Client A's 03:15 UTC room end!
    booking_b = _create_booking_with_slots(
        db_session,
        tenant_id=tenant.id,
        provider_id=provider.id,
        client=client_b,
        service=service,
        start_time=base_utc + timedelta(minutes=60),
        end_time=base_utc + timedelta(minutes=120),
    )
    db_session.commit()

    return {
        "base_utc": base_utc,
        "tenant": tenant,
        "other_tenant": other_tenant,
        "provider": provider,
        "other_provider": other_provider,
        "service": service,
        "account": account,
        "client_a": client_a,
        "client_b": client_b,
        "client_c": client_c,
        "conv_b": conv_b,
        "booking_a": booking_a,
        "sess_a": sess_a,
        "booking_b": booking_b,
    }


def test_proactive_overrun_detection_discretion_and_step2_guard(db_session, overrun_env, monkeypatch):
    """Test 1 & 4a: Proactive overrun detection (<=30m), zero Client A leakage, and Step 2 skip."""
    captured_prompts = []

    async def fake_openai(messages, **kwargs):
        captured_prompts.append(messages)
        return "Hey Benny, I'm running about 15 mins behind getting ready — would 2:15 PM work instead?"

    monkeypatch.setattr(wf_svc, "_call_openai_chat", fake_openai)

    # 13:50 AEDT (02:50 UTC) — 10m before Client B's 14:00 AEDT start
    now_utc = overrun_env["base_utc"] + timedelta(minutes=50)
    summary = _run(
        process_appointment_workflow_tick(
            db_session, now=now_utc, tenant_id=overrun_env["tenant"].id
        )
    )
    assert summary.check_ins_sent == 1
    assert len(captured_prompts) == 1

    # Verify ZERO Client A context leaked into prompt
    prompt_blob = json.dumps(captured_prompts[0])
    assert "SecretClientAlpha" not in prompt_blob
    assert "1:00 PM" not in prompt_blob
    assert "alpha@example.invalid" not in prompt_blob

    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(booking_id=overrun_env["booking_b"].id)
        .one()
    )
    assert case.state == "awaiting_client_reply"
    assert (case.context_json or {}).get("workflow_kind") == "provider_overrun_delay"
    assert case.proposed_start_time.replace(tzinfo=timezone.utc) == overrun_env["base_utc"] + timedelta(minutes=75)

    # Event is PII-free
    ev = (
        db_session.query(AppointmentWorkflowEvent)
        .filter_by(case_id=case.id, event_type="overrun_delay_proposed")
        .one()
    )
    assert "SecretClientAlpha" not in json.dumps(ev.meta or {})
    assert "booking_a" not in json.dumps(ev.meta or {})

    # Blocking Audit Correction #1: Advance past grace_minutes (14:10 AEDT) — Step 2 MUST skip!
    later_utc = overrun_env["base_utc"] + timedelta(minutes=70)
    _run(
        process_appointment_workflow_tick(
            db_session, now=later_utc, tenant_id=overrun_env["tenant"].id
        )
    )
    db_session.refresh(case)
    assert case.state == "awaiting_client_reply"
    assert case.late_nudge_count == 0
    outbound_count = (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=overrun_env["conv_b"].id, direction="outbound")
        .count()
    )
    assert outbound_count == 1


def test_arrived_waiting_client_b_mirror_and_arrival_guard(db_session, overrun_env, monkeypatch):
    """Test 2: Already-arrived waiting Client B gets arrival chat mirror & is NOT prematurely resolved."""
    async def fake_openai(messages, **kwargs):
        return "Hey Benny, I'm running 15 mins behind getting ready — is 2:15 PM okay?"

    monkeypatch.setattr(wf_svc, "_call_openai_chat", fake_openai)

    now_utc = overrun_env["base_utc"] + timedelta(minutes=55)
    arrival_b = SmsArrivalSession(
        booking_id=overrun_env["booking_b"].id,
        conversation_id=overrun_env["conv_b"].id,
        token="tok_b_waiting",
        status="arrived",
        arrived_at=now_utc - timedelta(minutes=2),
        deferred_wait_msg_due_at=now_utc + timedelta(minutes=3),
        expires_at=now_utc + timedelta(hours=4),
    )
    db_session.add(arrival_b)
    db_session.commit()

    _run(
        process_appointment_workflow_tick(
            db_session, now=now_utc, tenant_id=overrun_env["tenant"].id
        )
    )
    db_session.refresh(arrival_b)
    assert arrival_b.deferred_wait_msg_due_at is None

    mirrored = (
        db_session.query(SmsArrivalMessage)
        .filter_by(arrival_session_id=arrival_b.id, sender_type="system")
        .all()
    )
    assert len(mirrored) == 1
    assert "2:15 PM" in mirrored[0].body

    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(booking_id=overrun_env["booking_b"].id)
        .one()
    )
    assert case.state == "awaiting_client_reply"

    # Calling resolve_case_on_arrival while room_details_sent_at is None MUST NOT close case
    res = resolve_case_on_arrival(
        db_session,
        tenant_id=overrun_env["tenant"].id,
        booking_id=overrun_env["booking_b"].id,
        now=now_utc + timedelta(minutes=1),
        arrival_session_id=arrival_b.id,
    )
    assert res is None
    db_session.refresh(case)
    assert case.state == "awaiting_client_reply"

    # Once room_details_sent_at IS set, resolve_case_on_arrival resolves cleanly
    arrival_b.room_details_sent_at = now_utc + timedelta(minutes=20)
    db_session.flush()
    res_after = resolve_case_on_arrival(
        db_session,
        tenant_id=overrun_env["tenant"].id,
        booking_id=overrun_env["booking_b"].id,
        now=now_utc + timedelta(minutes=20),
        arrival_session_id=arrival_b.id,
    )
    assert res_after is not None
    assert res_after.state == "resolved_arrived"


def test_idempotency_reopen_resolved_and_skip_paused(db_session, overrun_env, monkeypatch):
    """Test 3 & Audit Correction #4: At-most-once SMS, reopen prior resolved row, skip paused."""
    calls = 0

    async def fake_openai(messages, **kwargs):
        nonlocal calls
        calls += 1
        return "Hey Benny, running about 15 mins behind getting ready — does 2:15 PM work?"

    monkeypatch.setattr(wf_svc, "_call_openai_chat", fake_openai)
    now_utc = overrun_env["base_utc"] + timedelta(minutes=50)

    # Pre-seed a prior resolved_arrived row for booking_b (testing UniqueConstraint reopen)
    prior_case = AppointmentWorkflowCase(
        tenant_id=overrun_env["tenant"].id,
        booking_id=overrun_env["booking_b"].id,
        provider_id=overrun_env["provider"].id,
        client_id=overrun_env["client_b"].id,
        conversation_id=overrun_env["conv_b"].id,
        state="resolved_arrived",
        resolved_at=now_utc - timedelta(minutes=10),
        resolution_reason="client_arrived",
        monitored_start_time=overrun_env["booking_b"].start_time,
        context_json={},
    )
    db_session.add(prior_case)
    db_session.commit()

    # Tick 1 reopens cleanly
    _run(process_appointment_workflow_tick(db_session, now=now_utc, tenant_id=overrun_env["tenant"].id))
    # Tick 2 & 3 are strictly idempotent
    _run(process_appointment_workflow_tick(db_session, now=now_utc + timedelta(seconds=20), tenant_id=overrun_env["tenant"].id))
    _run(process_appointment_workflow_tick(db_session, now=now_utc + timedelta(seconds=40), tenant_id=overrun_env["tenant"].id))

    assert calls == 1
    db_session.refresh(prior_case)
    assert prior_case.state == "awaiting_client_reply"
    assert prior_case.resolved_at is None
    assert prior_case.resolution_reason is None
    assert has_active_appointment_workflow_case(
        db_session,
        tenant_id=overrun_env["tenant"].id,
        conversation_id=overrun_env["conv_b"].id,
    )

    # Verify automation_paused=True is never clobbered
    prior_case.automation_paused = True
    prior_case.context_json = {}
    prior_case.state = "monitoring"
    db_session.commit()
    _run(process_appointment_workflow_tick(db_session, now=now_utc + timedelta(minutes=1), tenant_id=overrun_env["tenant"].id))
    db_session.refresh(prior_case)
    assert prior_case.state == "monitoring"
    assert calls == 1


@pytest.mark.parametrize(
    "leaky_text",
    [
        "Sorry, my previous client ran over so I need 15 minutes.",
        "Hi, I'm finishing up with someone right now, can we do 2:15?",
        "Running a bit late because my earlier session went long.",
        "Sorry, another appointment ran over!",
    ],
)
def test_discretion_guard_fails_closed(db_session, overrun_env, monkeypatch, leaky_text):
    """Test 4b: Leaky LLM drafts fail closed with AppointmentWorkflowAIError and zero SMS."""
    with pytest.raises(AppointmentWorkflowAIError):
        _assert_discreet_overrun_copy(leaky_text)

    async def leaky_openai(messages, **kwargs):
        return leaky_text

    monkeypatch.setattr(wf_svc, "_call_openai_chat", leaky_openai)
    now_utc = overrun_env["base_utc"] + timedelta(minutes=50)
    _run(process_appointment_workflow_tick(db_session, now=now_utc, tenant_id=overrun_env["tenant"].id))

    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(booking_id=overrun_env["booking_b"].id)
        .one()
    )
    assert case.state == "failed"
    assert case.escalation_reason == "ai_draft_failed"
    assert (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=overrun_env["conv_b"].id, direction="outbound")
        .count()
        == 0
    )


def test_accept_delay_atomic_reschedule_and_mentions_fix(db_session, overrun_env, monkeypatch):
    """Test 5 + Audit Corrections #2, #3, #6: Hobart timezone, mentions fix, atomic shift + /a/{code}."""
    monkeypatch.setattr(wf_svc, "try_arrival_decision_guard", lambda *a, **k: True)

    # Audit Correction #2: _resolve_provider_day_window resolves Hobart daytime cleanly
    hobart_date = datetime(2026, 12, 15, 3, 15, tzinfo=timezone.utc)
    is_working, ws, we = _resolve_provider_day_window(
        db_session, provider=overrun_env["provider"], target_date=hobart_date
    )
    assert is_working is True
    assert ws <= hobart_date <= we

    # Seed arrival session + active ShortLink for booking_b
    now_utc = overrun_env["base_utc"] + timedelta(minutes=50)
    arrival_b = SmsArrivalSession(
        booking_id=overrun_env["booking_b"].id,
        conversation_id=overrun_env["conv_b"].id,
        token="tok_b_confirm",
        status="pending",
        expires_at=now_utc + timedelta(hours=4),
    )
    db_session.add(arrival_b)
    db_session.flush()
    db_session.add(
        ShortLink(
            tenant_id=overrun_env["tenant"].id,
            code="ARR123",
            arrival_session_id=arrival_b.id,
            encrypted_fragment=encrypt_arrival_fragment("tok_b_confirm"),
        )
    )
    db_session.commit()

    async def fake_openai(messages, **kwargs):
        if kwargs.get("response_format"):
            return json.dumps(
                {
                    "intent": "accept_delay",
                    "eta_minutes": None,
                    "requested_time_iso": None,
                    "chosen_slot_index": None,
                    "summary": "Client accepted the 15-minute delay.",
                }
            )
        return "Awesome, see you at 2:15 PM! Tap here when you arrive: /a/ARR123"

    monkeypatch.setattr(wf_svc, "_call_openai_chat", fake_openai)

    # Trigger overrun outreach
    _run(process_appointment_workflow_tick(db_session, now=now_utc, tenant_id=overrun_env["tenant"].id))
    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(booking_id=overrun_env["booking_b"].id)
        .one()
    )
    assert case.state == "awaiting_client_reply"

    # Audit Correction #6: mentioning the proposed 2:15pm time is NOT treated as another appointment
    assert (
        _mentions_other_appointment(
            db_session,
            body="No worries, 2:15pm appointment is fine!",
            booking=overrun_env["booking_b"],
            case=case,
        )
        is False
    )

    # Persist inbound reply & handle
    inbound = SmsMessage(
        tenant_id=overrun_env["tenant"].id,
        provider_id=overrun_env["provider"].id,
        conversation_id=overrun_env["conv_b"].id,
        sms_account_id=overrun_env["account"].id,
        direction="inbound",
        author_type="customer",
        body="No worries, 2:15pm appointment is fine!",
        occurred_at=now_utc + timedelta(minutes=2),
        status="received",
    )
    db_session.add(inbound)
    db_session.commit()

    recalc_dates = []
    orig_recalc = wf_svc.recalculate_provider_itinerary

    def spy_recalc(db, *, provider_id, target_date, **kwargs):
        recalc_dates.append(target_date)
        return orig_recalc(db, provider_id=provider_id, target_date=target_date, **kwargs)

    monkeypatch.setattr(wf_svc, "recalculate_provider_itinerary", spy_recalc)

    res_case = _run(
        handle_client_workflow_reply(
            db_session, overrun_env["conv_b"], inbound, now=now_utc + timedelta(minutes=2)
        )
    )
    db_session.commit()
    assert res_case is not None

    db_session.refresh(overrun_env["booking_b"])
    db_session.refresh(res_case)
    expected_new_start = overrun_env["base_utc"] + timedelta(minutes=75)
    assert overrun_env["booking_b"].start_time.replace(tzinfo=timezone.utc) == expected_new_start
    assert res_case.state == "monitoring"
    assert (res_case.context_json or {}).get("workflow_kind") is None
    assert (res_case.context_json or {}).get("overrun_juggle_completed") is True

    # Audit Correction #3: standard reschedule recalculates itinerary on tenant-local date (Hobart)
    reschedule_booking_atomically(
        db_session,
        tenant_id=overrun_env["tenant"].id,
        booking_id=overrun_env["booking_b"].id,
        new_start=expected_new_start + timedelta(minutes=15),
        new_end=expected_new_start + timedelta(minutes=75),
        ignore_buffers=False,
        keep_monitoring=True,
    )
    assert expected_new_start.date() in recalc_dates

    # Confirmation SMS includes /a/ARR123 and was mirrored to arrival chat
    outbound_msgs = (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=overrun_env["conv_b"].id, direction="outbound")
        .order_by(SmsMessage.id.asc())
        .all()
    )
    assert len(outbound_msgs) == 2
    assert "/a/ARR123" in outbound_msgs[-1].body
    assert (
        db_session.query(SmsArrivalMessage)
        .filter_by(arrival_session_id=arrival_b.id, sender_type="system")
        .count()
        == 2
    )


def test_client_c_cascade_collision_offers_alternatives_or_fails_closed(db_session, overrun_env, monkeypatch):
    """Test 6 + Audit Correction #5: Client C collision offers alternatives or fails closed."""
    base_utc = overrun_env["base_utc"]
    # Client C immediately back-to-back at 15:00-16:00 AEDT (04:00-05:00 UTC)
    _create_booking_with_slots(
        db_session,
        tenant_id=overrun_env["tenant"].id,
        provider_id=overrun_env["provider"].id,
        client=overrun_env["client_c"],
        service=overrun_env["service"],
        start_time=base_utc + timedelta(minutes=120),
        end_time=base_utc + timedelta(minutes=180),
    )
    db_session.commit()

    # Audit Correction #5: _is_shift_conflict_free detects collision with Client C
    assert (
        _is_shift_conflict_free(
            db_session,
            booking_b=overrun_env["booking_b"],
            proposed_start=base_utc + timedelta(minutes=75),
            proposed_end=base_utc + timedelta(minutes=135),
            ignore_buffers=True,
        )
        is False
    )

    async def fake_openai(messages, **kwargs):
        return "Hey Benny, I got held up getting ready — could we move to 4:00 PM today instead?"

    monkeypatch.setattr(wf_svc, "_call_openai_chat", fake_openai)
    now_utc = base_utc + timedelta(minutes=50)
    _run(process_appointment_workflow_tick(db_session, now=now_utc, tenant_id=overrun_env["tenant"].id))

    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(booking_id=overrun_env["booking_b"].id)
        .one()
    )
    assert case.state == "negotiating"
    assert len(case.offered_slots_json or []) >= 1

    # Now fill the rest of the day (16:00-17:00 AEDT) so zero slots remain -> fail closed!
    _create_booking_with_slots(
        db_session,
        tenant_id=overrun_env["tenant"].id,
        provider_id=overrun_env["provider"].id,
        client=overrun_env["client_c"],
        service=overrun_env["service"],
        start_time=base_utc + timedelta(minutes=180),
        end_time=base_utc + timedelta(minutes=240),
    )
    # Reset case idempotency to simulate fresh overrun with zero remaining slots
    db_session.query(AppointmentWorkflowEvent).filter_by(case_id=case.id).delete()
    case.context_json = {}
    case.state = "monitoring"
    db_session.commit()

    prev_sms_count = (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=overrun_env["conv_b"].id, direction="outbound")
        .count()
    )
    _run(process_appointment_workflow_tick(db_session, now=now_utc + timedelta(minutes=1), tenant_id=overrun_env["tenant"].id))
    db_session.refresh(case)
    assert case.state == "awaiting_user_decision"
    assert case.escalation_reason == "overrun_conflict_no_slots"
    assert case.requires_user_attention is True
    # Zero additional SMS sent when no slots exist
    assert (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=overrun_env["conv_b"].id, direction="outbound")
        .count()
        == prev_sms_count
    )


def test_client_b_declines_delay(db_session, overrun_env, monkeypatch):
    """Test 7: Client B declines delay -> offers alternatives or fails closed when none."""
    monkeypatch.setattr(wf_svc, "try_arrival_decision_guard", lambda *a, **k: True)
    now_utc = overrun_env["base_utc"] + timedelta(minutes=50)

    async def fake_openai(messages, **kwargs):
        if kwargs.get("response_format"):
            return json.dumps(
                {
                    "intent": "decline_delay",
                    "eta_minutes": None,
                    "requested_time_iso": None,
                    "chosen_slot_index": None,
                    "summary": "Client cannot make the proposed delayed time.",
                }
            )
        return "Totally understand Benny! I have 2:15 PM or 2:30 PM free today — do either work?"

    monkeypatch.setattr(wf_svc, "_call_openai_chat", fake_openai)
    _run(process_appointment_workflow_tick(db_session, now=now_utc, tenant_id=overrun_env["tenant"].id))

    inbound = SmsMessage(
        tenant_id=overrun_env["tenant"].id,
        provider_id=overrun_env["provider"].id,
        conversation_id=overrun_env["conv_b"].id,
        sms_account_id=overrun_env["account"].id,
        direction="inbound",
        author_type="customer",
        body="Sorry I can't do 2:15, do you have anything later?",
        occurred_at=now_utc + timedelta(minutes=2),
        status="received",
    )
    db_session.add(inbound)
    db_session.commit()

    res_case = _run(
        handle_client_workflow_reply(
            db_session, overrun_env["conv_b"], inbound, now=now_utc + timedelta(minutes=2)
        )
    )
    db_session.commit()
    assert res_case is not None
    assert res_case.state == "negotiating"
    assert len(res_case.offered_slots_json or []) >= 1


def test_disabled_account_pre_openai_guard_and_tenant_isolation(db_session, overrun_env, monkeypatch):
    """Test 8: Disabled SmsAccount fails closed with ZERO OpenAI calls; cross-tenant isolated."""
    openai_calls = 0

    async def spy_openai(messages, **kwargs):
        nonlocal openai_calls
        openai_calls += 1
        return "Should never be called"

    monkeypatch.setattr(wf_svc, "_call_openai_chat", spy_openai)
    overrun_env["account"].is_enabled = False
    db_session.commit()

    now_utc = overrun_env["base_utc"] + timedelta(minutes=50)
    _run(process_appointment_workflow_tick(db_session, now=now_utc, tenant_id=overrun_env["tenant"].id))

    assert openai_calls == 0
    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(booking_id=overrun_env["booking_b"].id)
        .one()
    )
    assert case.state == "failed"
    assert case.escalation_reason == "sms_account_disabled"
    assert (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=overrun_env["conv_b"].id, direction="outbound")
        .count()
        == 0
    )

    # Cross-tenant tick on other_tenant creates zero cases on other_tenant
    _run(process_appointment_workflow_tick(db_session, now=now_utc, tenant_id=overrun_env["other_tenant"].id))
    assert (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=overrun_env["other_tenant"].id)
        .count()
        == 0
    )


def test_lifecycle_runner_overrun_reply_and_next_action_sync(db_session, overrun_env, monkeypatch):
    """Test 9: lifecycle_runner routes overrun_delay_reply & syncs actor.next_action_at."""
    now_utc = overrun_env["base_utc"] + timedelta(minutes=50)
    booking_b = overrun_env["booking_b"]

    sim_session = SimulationSession(
        tenant_id=overrun_env["tenant"].id,
        status="running",
        virtual_now=now_utc,
        run_epoch=1,
    )
    db_session.add(sim_session)
    db_session.flush()

    actor = SimulationActor(
        tenant_id=overrun_env["tenant"].id,
        session_id=sim_session.id,
        persona_key="casual_polite",
        display_name="Benny",
        phone=overrun_env["client_b"].phone,
        behavior_profile="on_time",
        stage="booking_confirmed",
        conversation_id=overrun_env["conv_b"].id,
        booking_id=booking_b.id,
        next_action_at=booking_b.start_time - timedelta(minutes=2),
        turn_count=2,
        max_turns=10,
        metadata_json={"synced_booking_start_time": booking_b.start_time.isoformat()},
    )
    db_session.add(actor)

    case = AppointmentWorkflowCase(
        tenant_id=overrun_env["tenant"].id,
        booking_id=booking_b.id,
        provider_id=overrun_env["provider"].id,
        client_id=overrun_env["client_b"].id,
        conversation_id=overrun_env["conv_b"].id,
        state="awaiting_client_reply",
        monitored_start_time=booking_b.start_time,
        proposed_start_time=booking_b.start_time + timedelta(minutes=15),
        proposed_end_time=booking_b.end_time + timedelta(minutes=15),
        context_json={"workflow_kind": "provider_overrun_delay"},
    )
    db_session.add(case)
    db_session.commit()

    captured_intents = []

    async def spy_reply(db, session, account, actor_obj, vnow, *, intent="booking"):
        captured_intents.append(intent)

    monkeypatch.setattr(lifecycle_runner, "_handle_conversational_reply", spy_reply)

    # Progress actor -> must invoke overrun_delay_reply
    _run(lifecycle_runner._progress_actors(db_session, sim_session, overrun_env["account"], now_utc))
    assert captured_intents == ["overrun_delay_reply"]

    # Shift booking forward by +15m -> actor.next_action_at must shift by +15m
    orig_next_action = actor.next_action_at.replace(tzinfo=timezone.utc)
    booking_b.start_time = booking_b.start_time + timedelta(minutes=15)
    booking_b.end_time = booking_b.end_time + timedelta(minutes=15)
    db_session.commit()

    lifecycle_runner._sync_actor_next_action_for_reschedule(db_session, sim_session, actor, now_utc)
    db_session.refresh(actor)
    assert actor.next_action_at.replace(tzinfo=timezone.utc) == orig_next_action + timedelta(minutes=15)
    assert (actor.metadata_json or {}).get("synced_booking_start_time") == booking_b.start_time.replace(tzinfo=timezone.utc).isoformat()
