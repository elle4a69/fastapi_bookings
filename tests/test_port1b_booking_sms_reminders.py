"""Comprehensive Port 1B tests: Booking Confirmation SMS, Scheduled Reminders, Arrival Short Links & SmsAccount Controls."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import status

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.booking import Booking
from app.models.bulk_sms import SmsOptOut
from app.models.client import Client
from app.models.notification import NotificationLog, NotificationTemplate, ReminderRule
from app.models.provider import Provider
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.short_link import ShortLink
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsConversationEvent, SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services.assistant.runtime_context import RuntimeContext
from app.services.sms.ai_orchestrator import run_ai_orchestration
from app.services.sms.arrival_service import create_arrival_session
from app.services.sms.booking_notification_service import (
    enqueue_booking_confirmation_sms,
    process_due_booking_reminders,
    select_sms_account_for_booking,
)
from app.services.sms.short_link_service import (
    create_arrival_short_link,
    get_active_arrival_short_link,
)


@pytest.fixture
def port1b_env(db_session):
    """Seed two isolated tenants with providers, services, clients, and SMS accounts."""
    t1 = Tenant(
        name="Luna Studio",
        subdomain="luna-studio-p1b",
        timezone="Australia/Hobart",
        allow_in_call=True,
        allow_out_call=True,
    )
    t2 = Tenant(
        name="Sol Studio",
        subdomain="sol-studio-p1b",
        timezone="Australia/Sydney",
        allow_in_call=True,
        allow_out_call=True,
    )
    db_session.add_all([t1, t2])
    db_session.flush()

    u1 = User(
        tenant_id=t1.id,
        login="admin-p1b-t1@example.com",
        email="admin-p1b-t1@example.com",
        password_hash="x",
        role="admin",
        is_active=True,
    )
    u2 = User(
        tenant_id=t2.id,
        login="admin-p1b-t2@example.com",
        email="admin-p1b-t2@example.com",
        password_hash="x",
        role="admin",
        is_active=True,
    )
    db_session.add_all([u1, u2])
    db_session.flush()

    p1 = Provider(tenant_id=t1.id, name="Tori", active=True, allow_in_call=True, allow_out_call=True)
    p2 = Provider(tenant_id=t2.id, name="Maya", active=True, allow_in_call=True, allow_out_call=True)
    db_session.add_all([p1, p2])
    db_session.flush()

    s1 = Service(
        tenant_id=t1.id,
        name="Deep Tissue 60",
        duration=60,
        price=180.0,
        active=True,
        allow_in_call=True,
        allow_out_call=True,
        deposit_amount=0.0,
    )
    s2 = Service(
        tenant_id=t2.id,
        name="Relaxation 60",
        duration=60,
        price=160.0,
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

    c1 = Client(tenant_id=t1.id, name="Alex", phone="0411222333", active=True)
    c2 = Client(tenant_id=t2.id, name="Sam", phone="0499888777", active=True)
    db_session.add_all([c1, c2])
    db_session.flush()

    acc1 = SmsAccount(
        tenant_id=t1.id,
        provider_id=p1.id,
        transport_type="simulator",
        display_name="Tori Primary",
        sender_address="61400000001",
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
    )
    acc2 = SmsAccount(
        tenant_id=t2.id,
        provider_id=p2.id,
        transport_type="simulator",
        display_name="Maya Primary",
        sender_address="61400000002",
        is_enabled=True,
        ai_enabled=False,
        ai_mode="off",
    )
    db_session.add_all([acc1, acc2])
    db_session.commit()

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
    }


def _auth_headers(user: User, tenant: Tenant) -> dict[str, str]:
    token = create_access_token(
        {
            "sub": str(user.id),
            "role": user.role,
            "tenant_id": tenant.id,
        }
    )
    return {
        "Authorization": f"Bearer {token}",
        "X-Tenant": tenant.subdomain,
    }


def _create_booking(
    db_session,
    *,
    tenant: Tenant,
    client: Client,
    provider: Provider,
    service: Service,
    start_time: datetime,
    created_at: datetime | None = None,
    booking_status: BookingStatus = BookingStatus.CONFIRMED,
) -> Booking:
    booking = Booking(
        tenant_id=tenant.id,
        client_id=client.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=start_time,
        end_time=start_time + timedelta(minutes=service.duration),
        status=booking_status,
        service_mode="in_call",
    )
    if created_at is not None:
        booking.created_at = created_at
    db_session.add(booking)
    db_session.commit()
    db_session.refresh(booking)
    return booking


def test_confirmation_sms_opt_in_toggle_and_arrival_short_link(db_session, port1b_env):
    """Confirmation SMS is strictly opt-in; when active it issues `/a/{code}`, renders tokens, and deduplicates."""
    now = datetime.now(timezone.utc)
    booking = _create_booking(
        db_session,
        tenant=port1b_env["t1"],
        client=port1b_env["c1"],
        provider=port1b_env["p1"],
        service=port1b_env["s1"],
        start_time=now + timedelta(hours=5),
    )

    # 1. No active confirmation rule -> does NOT enqueue
    res_no_rule = enqueue_booking_confirmation_sms(db_session, booking, base_url="https://book.example.com", now=now)
    assert res_no_rule["enqueued"] is False
    assert res_no_rule["reason"] == "no_active_rule"
    assert db_session.query(SmsMessage).count() == 0

    # 2. Inactive rule -> still does NOT enqueue
    rule = ReminderRule(
        tenant_id=port1b_env["t1"].id,
        name="SMS Confirmation",
        event_type="booking.confirmed",
        channel="sms",
        timing="after",
        offset_minutes=0,
        active=False,
    )
    db_session.add(rule)
    db_session.commit()
    res_inactive = enqueue_booking_confirmation_sms(db_session, booking, base_url="https://book.example.com", now=now)
    assert res_inactive["enqueued"] is False
    assert res_inactive["reason"] == "no_active_rule"

    # 3. Activate rule with custom template omitting {arrival_link} -> auto-appends /a/{code}
    tmpl = NotificationTemplate(
        tenant_id=port1b_env["t1"].id,
        code="sms_confirm_custom",
        name="Custom SMS Confirmation",
        channel="sms",
        body="Hi {name}, your {service} with {provider} is locked in {when} ({date}).",
        active=True,
    )
    db_session.add(tmpl)
    db_session.flush()
    rule.template_id = tmpl.id
    rule.active = True
    db_session.commit()

    res_ok = enqueue_booking_confirmation_sms(db_session, booking, base_url="https://book.example.com", now=now)
    assert res_ok["enqueued"] is True
    assert res_ok["arrival_link"].startswith("book.example.com/a/")

    msg = db_session.query(SmsMessage).filter(SmsMessage.id == res_ok["message_id"]).first()
    assert msg is not None
    assert "Hi Alex, your Deep Tissue 60 with Tori is locked in" in msg.body
    assert res_ok["arrival_link"] in msg.body
    assert msg.status == "queued"

    # Conversation linked to client_id
    conv = db_session.query(SmsConversation).filter(SmsConversation.id == msg.conversation_id).first()
    assert conv is not None
    assert conv.client_id == port1b_env["c1"].id

    # SmsArrivalSession + encrypted ShortLink exist
    arrival_sess = db_session.query(SmsArrivalSession).filter(SmsArrivalSession.booking_id == booking.id).first()
    assert arrival_sess is not None
    short_link = get_active_arrival_short_link(
        db_session,
        tenant_id=port1b_env["t1"].id,
        arrival_session_id=arrival_sess.id,
        now=now,
    )
    assert short_link is not None
    assert short_link.code in res_ok["arrival_link"]

    # Outbound job created
    assert db_session.query(SmsOutboundJob).filter(SmsOutboundJob.message_id == msg.id).count() == 1

    # 4. Idempotent replay -> blocked by NotificationLog.dedupe_key
    res_dup = enqueue_booking_confirmation_sms(db_session, booking, base_url="https://book.example.com", now=now)
    assert res_dup["enqueued"] is False
    assert res_dup["reason"] == "already_sent"
    assert db_session.query(SmsMessage).count() == 1


def test_arrival_short_link_reuses_existing_session_without_409(db_session, port1b_env):
    """If an SmsArrivalSession + ShortLink already exist for a booking, confirmation reuses them instead of failing."""
    now = datetime.now(timezone.utc)
    booking = _create_booking(
        db_session,
        tenant=port1b_env["t1"],
        client=port1b_env["c1"],
        provider=port1b_env["p1"],
        service=port1b_env["s1"],
        start_time=now + timedelta(hours=4),
    )
    conv = SmsConversation(
        tenant_id=port1b_env["t1"].id,
        provider_id=port1b_env["p1"].id,
        sms_account_id=port1b_env["acc1"].id,
        client_id=port1b_env["c1"].id,
        customer_address="61411222333",
        state="auto-reply",
    )
    db_session.add(conv)
    db_session.flush()

    invitation = create_arrival_session(
        db_session,
        tenant_id=port1b_env["t1"].id,
        conversation_id=conv.id,
        booking_id=booking.id,
        now=now,
    )
    existing_short = create_arrival_short_link(
        db_session,
        tenant_id=port1b_env["t1"].id,
        arrival_session_id=invitation.session.id,
        raw_token=invitation.token,
        expires_at=invitation.expires_at,
        commit=True,
        now=now,
    )

    rule = ReminderRule(
        tenant_id=port1b_env["t1"].id,
        name="SMS Confirmation",
        event_type="booking.confirmed",
        channel="sms",
        timing="after",
        offset_minutes=0,
        active=True,
    )
    db_session.add(rule)
    db_session.commit()

    res = enqueue_booking_confirmation_sms(db_session, booking, base_url="https://book.example.com", now=now)
    assert res["enqueued"] is True
    assert res["arrival_link"] == f"book.example.com/a/{existing_short.code}"
    assert db_session.query(SmsArrivalSession).filter(SmsArrivalSession.booking_id == booking.id).count() == 1
    assert db_session.query(ShortLink).filter(ShortLink.arrival_session_id == invitation.session.id).count() == 1


def test_autopilot_short_circuits_only_when_confirmation_sms_enqueued(db_session, port1b_env):
    """ai_orchestrator short-circuits duplicate LLM reply ONLY if confirmation_sms_enqueued is True."""
    now = datetime.now(timezone.utc)
    conv = SmsConversation(
        tenant_id=port1b_env["t1"].id,
        provider_id=port1b_env["p1"].id,
        sms_account_id=port1b_env["acc1"].id,
        client_id=port1b_env["c1"].id,
        customer_address="61411222333",
        state="auto-reply",
    )
    db_session.add(conv)
    db_session.flush()

    inbound = SmsMessage(
        tenant_id=port1b_env["t1"].id,
        provider_id=port1b_env["p1"].id,
        sms_account_id=port1b_env["acc1"].id,
        conversation_id=conv.id,
        body="Book me in for 3pm today please",
        normalized_body="book me in for 3pm today please",
        direction="inbound",
        author_type="customer",
        status="received",
        occurred_at=now,
        received_at=now,
    )
    db_session.add(inbound)
    db_session.commit()

    # Case A: confirmation_sms_enqueued=True -> short-circuits duplicate AI reply
    ctx_enqueued = RuntimeContext(tenant_id=port1b_env["t1"].id, provider_id=port1b_env["p1"].id)
    ctx_enqueued.add_tool_execution(
        tool_name="propose_booking",
        arguments={},
        result={"success": True, "booking_id": 777, "confirmation_sms_enqueued": True},
        success=True,
    )
    turn_enqueued = SimpleNamespace(
        reply_text="All booked for 3pm!",
        executed_tools=["propose_booking"],
        runtime_context=ctx_enqueued,
    )

    with patch("app.core.config.settings.OPENAI_API_KEY", "test-key"), patch(
        "app.services.sms.ai_orchestrator.run_assistant_runtime_sms_turn",
        return_value=turn_enqueued,
    ):
        ok = asyncio.run(
            run_ai_orchestration(
                db=db_session,
                account=port1b_env["acc1"],
                conversation=conv,
                turn_ref="turn-short-circuit",
                source_message_id=inbound.id,
                use_tool_runtime=True,
            )
        )
    assert ok is True
    assert db_session.query(SmsMessage).filter(SmsMessage.author_type == "ai").count() == 0
    assert (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "ai_reply_short_circuited_confirmation_sms",
        )
        .count()
        == 1
    )

    # Case B: confirmation_sms_enqueued=False -> MUST NOT short-circuit (customer gets LLM reply)
    ctx_not_enqueued = RuntimeContext(tenant_id=port1b_env["t1"].id, provider_id=port1b_env["p1"].id)
    ctx_not_enqueued.add_tool_execution(
        tool_name="propose_booking",
        arguments={},
        result={"success": True, "booking_id": 778, "confirmation_sms_enqueued": False},
        success=True,
    )
    turn_not_enqueued = SimpleNamespace(
        reply_text="You're all booked in for 3pm today!",
        executed_tools=["propose_booking"],
        runtime_context=ctx_not_enqueued,
    )

    with patch("app.core.config.settings.OPENAI_API_KEY", "test-key"), patch(
        "app.services.sms.ai_orchestrator.run_assistant_runtime_sms_turn",
        return_value=turn_not_enqueued,
    ):
        ok2 = asyncio.run(
            run_ai_orchestration(
                db=db_session,
                account=port1b_env["acc1"],
                conversation=conv,
                turn_ref="turn-no-short-circuit",
                source_message_id=inbound.id,
                use_tool_runtime=True,
            )
        )
    assert ok2 is True
    ai_msgs = db_session.query(SmsMessage).filter(SmsMessage.author_type == "ai").all()
    assert len(ai_msgs) == 1
    assert "3pm today" in ai_msgs[0].body


def test_due_booking_reminders_lead_time_idempotency_reschedule_quiet_hours_and_stop(
    db_session, port1b_env
):
    """Verify 60-min reminder worker: lead-time guard, idempotency, reschedule reset, quiet hours, and STOP opt-out."""
    # Use a deterministic UTC time: 14:00 UTC -> 00:00 or 01:00 Hobart, so pick 02:00 UTC (12:00/13:00 Hobart)
    base_now = datetime(2026, 6, 15, 2, 0, 0, tzinfo=timezone.utc)

    rule = ReminderRule(
        tenant_id=port1b_env["t1"].id,
        name="60-Min Reminder",
        event_type="booking.start",
        channel="sms",
        timing="before",
        offset_minutes=60,
        active=True,
    )
    db_session.add(rule)
    db_session.commit()

    # 1. Booking starting in 45 mins, created 5 hours ago -> QUALIFIES
    b_due = _create_booking(
        db_session,
        tenant=port1b_env["t1"],
        client=port1b_env["c1"],
        provider=port1b_env["p1"],
        service=port1b_env["s1"],
        start_time=base_now + timedelta(minutes=45),
        created_at=base_now - timedelta(hours=5),
    )

    # 2. Booking starting in 50 mins, created only 30 mins ago -> SKIPPED by 120-min anti-spam lead-time guard
    c_short_lead = Client(tenant_id=port1b_env["t1"].id, name="ShortLead", phone="0411333444", active=True)
    db_session.add(c_short_lead)
    db_session.flush()
    b_short_lead = _create_booking(
        db_session,
        tenant=port1b_env["t1"],
        client=c_short_lead,
        provider=port1b_env["p1"],
        service=port1b_env["s1"],
        start_time=base_now + timedelta(minutes=50),
        created_at=base_now - timedelta(minutes=30),
    )

    # 3. Booking for blocked conversation -> SKIPPED (bulk-only STOP does not block transactional reminders)
    c_blocked = Client(tenant_id=port1b_env["t1"].id, name="BlockedClient", phone="0411555666", active=True)
    db_session.add(c_blocked)
    db_session.flush()
    db_session.add(
        SmsConversation(
            tenant_id=port1b_env["t1"].id,
            provider_id=port1b_env["p1"].id,
            sms_account_id=port1b_env["acc1"].id,
            client_id=c_blocked.id,
            customer_address="61411555666",
            state="paused",
            is_blocked=True,
        )
    )
    db_session.commit()
    _create_booking(
        db_session,
        tenant=port1b_env["t1"],
        client=c_blocked,
        provider=port1b_env["p1"],
        service=port1b_env["s1"],
        start_time=base_now + timedelta(minutes=40),
        created_at=base_now - timedelta(hours=4),
    )

    # Run #1: only b_due gets a reminder
    res1 = process_due_booking_reminders(db_session, now=base_now, base_url="https://book.example.com")
    assert res1["enqueued"] == 1
    assert res1["skipped"] == 2
    assert db_session.query(NotificationLog).count() == 1
    assert db_session.query(SmsMessage).count() == 1

    # Run #2 (idempotency): nothing new enqueued
    res2 = process_due_booking_reminders(db_session, now=base_now + timedelta(minutes=5), base_url="https://book.example.com")
    assert res2["enqueued"] == 0
    assert db_session.query(SmsMessage).count() == 1

    # Reschedule reset: move b_due to a new start_time (+3 hours) and advance clock to 30 mins before new start
    new_start = base_now + timedelta(hours=3)
    b_due.start_time = new_start
    b_due.end_time = new_start + timedelta(minutes=60)
    db_session.commit()

    res_rescheduled = process_due_booking_reminders(
        db_session,
        now=new_start - timedelta(minutes=30),
        base_url="https://book.example.com",
    )
    assert res_rescheduled["enqueued"] == 1
    assert db_session.query(NotificationLog).count() == 2
    assert db_session.query(SmsMessage).count() == 2

    # Quiet hours deferral: configure quiet hours covering 11:00–13:00 Hobart (01:00–03:00 UTC in June AEST UTC+10)
    acc1 = port1b_env["acc1"]
    acc1.quiet_hours_start = "11:00"
    acc1.quiet_hours_end = "13:00"
    db_session.commit()

    c_quiet = Client(tenant_id=port1b_env["t1"].id, name="QuietClient", phone="0411777888", active=True)
    db_session.add(c_quiet)
    db_session.flush()
    b_quiet = _create_booking(
        db_session,
        tenant=port1b_env["t1"],
        client=c_quiet,
        provider=port1b_env["p1"],
        service=port1b_env["s1"],
        # 13:30 Hobart = 03:30 UTC
        start_time=datetime(2026, 6, 15, 3, 30, 0, tzinfo=timezone.utc),
        created_at=datetime(2026, 6, 14, 12, 0, 0, tzinfo=timezone.utc),
    )

    # At 02:45 UTC (12:45 Hobart — INSIDE quiet hours, 45 min before start): deferred WITHOUT writing NotificationLog
    res_quiet = process_due_booking_reminders(
        db_session,
        now=datetime(2026, 6, 15, 2, 45, 0, tzinfo=timezone.utc),
        base_url="https://book.example.com",
    )
    assert res_quiet["deferred_quiet_hours"] >= 1
    assert db_session.query(NotificationLog).filter(NotificationLog.booking_id == b_quiet.id).count() == 0

    # At 03:05 UTC (13:05 Hobart — AFTER quiet hours end, 25 min before start): now enqueued!
    res_after_quiet = process_due_booking_reminders(
        db_session,
        now=datetime(2026, 6, 15, 3, 5, 0, tzinfo=timezone.utc),
        base_url="https://book.example.com",
    )
    assert res_after_quiet["enqueued"] == 1
    assert db_session.query(NotificationLog).filter(NotificationLog.booking_id == b_quiet.id).count() == 1


def test_cross_tenant_isolation_for_reminders_and_accounts(db_session, port1b_env):
    """Tenant 1 reminder rules and SMS accounts must never fire for Tenant 2 bookings."""
    base_now = datetime(2026, 6, 15, 2, 0, 0, tzinfo=timezone.utc)

    # Active confirmation + reminder rules ONLY on Tenant 1
    db_session.add_all(
        [
            ReminderRule(
                tenant_id=port1b_env["t1"].id,
                name="T1 Confirm",
                event_type="booking.confirmed",
                channel="sms",
                timing="after",
                offset_minutes=0,
                active=True,
            ),
            ReminderRule(
                tenant_id=port1b_env["t1"].id,
                name="T1 Reminder",
                event_type="booking.start",
                channel="sms",
                timing="before",
                offset_minutes=60,
                active=True,
            ),
        ]
    )
    db_session.commit()

    # Tenant 2 booking starting in 30 mins
    b_t2 = _create_booking(
        db_session,
        tenant=port1b_env["t2"],
        client=port1b_env["c2"],
        provider=port1b_env["p2"],
        service=port1b_env["s2"],
        start_time=base_now + timedelta(minutes=30),
        created_at=base_now - timedelta(hours=5),
    )

    # Confirmation SMS on T2 booking must NOT fire using T1's rule
    res_confirm = enqueue_booking_confirmation_sms(db_session, b_t2, now=base_now)
    assert res_confirm["enqueued"] is False
    assert res_confirm["reason"] == "no_active_rule"

    # Reminder scan must NOT fire for T2 booking
    res_rem = process_due_booking_reminders(db_session, now=base_now)
    assert res_rem["enqueued"] == 0

    # Account selection for T2 booking returns only T2's account
    selected = select_sms_account_for_booking(db_session, b_t2)
    assert selected is not None
    assert selected.tenant_id == port1b_env["t2"].id
    assert selected.id == port1b_env["acc2"].id


def test_sms_account_timing_and_safety_fields_crud(client, db_session, port1b_env):
    """Verify SmsAccount timing, quiet hours, debounce, cooldown, and AU mobile safety fields via API."""
    headers = _auth_headers(port1b_env["u1"], port1b_env["t1"])
    acc1 = port1b_env["acc1"]

    # Update all Port 1B timing & safety fields
    update_payload = {
        "quiet_hours_start": "21:30",
        "quiet_hours_end": "08:00",
        "throughput_limit": 45,
        "catchup_cutoff_days": 14,
        "autoresponder_cooldown_days": 7,
        "autoresponder_delay_seconds": 15,
        "ai_debounce_min_seconds": 20,
        "ai_debounce_max_seconds": 90,
        "restrict_au_mobile_only": False,
    }
    resp = client.put(f"/api/admin/sms/accounts/{acc1.id}", json=update_payload, headers=headers)
    assert resp.status_code == status.HTTP_200_OK, resp.text
    body = resp.json()
    for key, expected in update_payload.items():
        assert body[key] == expected

    # Invalid HH:MM rejected (422)
    bad_time = client.put(
        f"/api/admin/sms/accounts/{acc1.id}",
        json={"quiet_hours_start": "25:99"},
        headers=headers,
    )
    assert bad_time.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    # Inverted debounce bounds rejected (422)
    bad_debounce = client.put(
        f"/api/admin/sms/accounts/{acc1.id}",
        json={"ai_debounce_min_seconds": 100, "ai_debounce_max_seconds": 30},
        headers=headers,
    )
    assert bad_debounce.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY

    # Cross-tenant access blocked (404)
    t2_headers = _auth_headers(port1b_env["u2"], port1b_env["t2"])
    cross = client.put(
        f"/api/admin/sms/accounts/{acc1.id}",
        json={"throughput_limit": 10},
        headers=t2_headers,
    )
    assert cross.status_code == status.HTTP_404_NOT_FOUND


def test_admin_booking_confirm_endpoint_triggers_confirmation_sms(client, db_session, port1b_env):
    """Confirming a pending booking via POST /api/admin/bookings/{id}/confirm enqueues confirmation SMS when opted-in."""
    headers = _auth_headers(port1b_env["u1"], port1b_env["t1"])
    now = datetime.now(timezone.utc)

    db_session.add(
        ReminderRule(
            tenant_id=port1b_env["t1"].id,
            name="Instant Confirmation",
            event_type="booking.confirmed",
            channel="sms",
            timing="after",
            offset_minutes=0,
            active=True,
        )
    )
    db_session.commit()

    pending_booking = _create_booking(
        db_session,
        tenant=port1b_env["t1"],
        client=port1b_env["c1"],
        provider=port1b_env["p1"],
        service=port1b_env["s1"],
        start_time=now + timedelta(hours=6),
        booking_status=BookingStatus.PENDING,
    )

    resp = client.post(f"/api/admin/bookings/{pending_booking.id}/confirm", headers=headers)
    assert resp.status_code == status.HTTP_200_OK, resp.text
    assert resp.json()["data"]["status"] == "confirmed"

    # Confirmation SMS + NotificationLog enqueued
    logs = db_session.query(NotificationLog).filter(NotificationLog.booking_id == pending_booking.id).all()
    assert len(logs) == 1
    assert logs[0].channel == "sms"
    assert "/a/" in logs[0].body
    assert db_session.query(SmsMessage).count() == 1
