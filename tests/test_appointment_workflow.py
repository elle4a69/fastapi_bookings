"""Comprehensive unit & API tests for Native Autonomous Appointment Monitoring Workflows."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

import pytest

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import (
    AppointmentWorkflowCase,
    AppointmentWorkflowEvent,
)
from app.models.booking import Booking
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.client import Client
from app.models.outbox import OutboxEvent
from app.models.provider import Provider
from app.models.schedule import BlockedTime
from app.models.service import Service
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.tenant import Tenant
from app.models.user import User
from app.services.booking import slot_allocation_service
from app.services.booking.appointment_workflow_service import (
    AppointmentWorkflowConflictError,
    handle_inbound_sms_for_workflow,
    process_appointment_workflow_checks,
    reschedule_booking_atomically,
)


def _auth_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }


@pytest.fixture
def wf_env(db_session):
    """Create isolated synthetic tenants, providers, clients, SMS accounts, and bookings."""
    now = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)

    tenant_a = Tenant(name="SYNTHETIC WF Studio A", subdomain="synthetic-wf-a")
    tenant_b = Tenant(name="SYNTHETIC WF Studio B", subdomain="synthetic-wf-b")
    db_session.add_all([tenant_a, tenant_b])
    db_session.flush()

    provider_a1 = Provider(tenant_id=tenant_a.id, name="SYNTHETIC Provider A1", active=True)
    provider_a2 = Provider(tenant_id=tenant_a.id, name="SYNTHETIC Provider A2", active=True)
    provider_b1 = Provider(tenant_id=tenant_b.id, name="SYNTHETIC Provider B1", active=True)
    db_session.add_all([provider_a1, provider_a2, provider_b1])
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


def test_deterministic_stage_progression_and_idempotency(db_session, wf_env):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]

    # T-25m: booking discovered, case opened in monitoring, no SMS sent yet
    s0 = process_appointment_workflow_checks(
        db_session, now=start - timedelta(minutes=25), tenant_id=tenant_a.id
    )
    db_session.commit()
    assert s0.checked_bookings == 1
    assert s0.cases_created == 1
    assert s0.check_ins_sent == 0

    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=tenant_a.id, booking_id=booking.id)
        .one()
    )
    assert case.state == "monitoring"

    # T-10m: check-in sent
    s1 = process_appointment_workflow_checks(
        db_session, now=start - timedelta(minutes=10), tenant_id=tenant_a.id
    )
    db_session.commit()
    assert s1.check_ins_sent == 1
    db_session.refresh(case)
    assert case.state == "check_in_sent"
    assert case.check_in_prompt_sent_at is not None

    # Re-running at T-8m must be 100% idempotent (zero duplicate cases/events/SMS)
    s1_dup = process_appointment_workflow_checks(
        db_session, now=start - timedelta(minutes=8), tenant_id=tenant_a.id
    )
    db_session.commit()
    assert s1_dup.cases_created == 0
    assert s1_dup.check_ins_sent == 0
    assert (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=wf_env["conv_a1"].id, direction="outbound")
        .count()
        == 1
    )

    # T+6m: late nudge sent -> running_late
    s2 = process_appointment_workflow_checks(
        db_session, now=start + timedelta(minutes=6), tenant_id=tenant_a.id
    )
    db_session.commit()
    assert s2.late_nudges_sent == 1
    db_session.refresh(case)
    assert case.state == "running_late"
    assert case.late_nudge_count == 1
    assert (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=wf_env["conv_a1"].id, direction="outbound")
        .count()
        == 2
    )

    # T+16m: escalated (booking must NEVER be auto-cancelled or auto-rescheduled)
    s3 = process_appointment_workflow_checks(
        db_session, now=start + timedelta(minutes=16), tenant_id=tenant_a.id
    )
    db_session.commit()
    assert s3.escalated == 1
    db_session.refresh(case)
    db_session.refresh(booking)
    assert case.state == "escalated"
    assert case.escalation_reason == "late_threshold_exceeded"
    assert booking.status == BookingStatus.CONFIRMED

    # Verify zero PII in event metadata
    events = db_session.query(AppointmentWorkflowEvent).filter_by(case_id=case.id).all()
    assert len(events) >= 4
    for ev in events:
        serialized = json.dumps(ev.meta or {})
        assert wf_env["client_a1"].phone not in serialized
        assert wf_env["client_a1"].email not in serialized
        assert wf_env["client_a1"].name not in serialized


def test_arrival_v2_cross_suppression_skips_and_auto_resolves(db_session, wf_env):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]
    conv = wf_env["conv_a1"]

    # Case opened at T-10m
    process_appointment_workflow_checks(
        db_session, now=start - timedelta(minutes=10), tenant_id=tenant_a.id
    )
    db_session.commit()
    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=tenant_a.id, booking_id=booking.id)
        .one()
    )
    assert case.state == "check_in_sent"

    # Client checks in via Arrival v2 before T+5m
    arrival = SmsArrivalSession(
        booking_id=booking.id,
        conversation_id=conv.id,
        arrived_at=start + timedelta(minutes=1),
    )
    db_session.add(arrival)
    db_session.commit()

    # T+6m sweep auto-resolves and sends ZERO late nudge
    summary = process_appointment_workflow_checks(
        db_session, now=start + timedelta(minutes=6), tenant_id=tenant_a.id
    )
    db_session.commit()
    assert summary.auto_resolved == 1
    assert summary.late_nudges_sent == 0
    db_session.refresh(case)
    assert case.state == "resolved"
    assert case.resolution_reason == "client_arrived"


@pytest.mark.parametrize(
    "block_mode,expected_reason",
    [
        ("opted_out", "client_opted_out"),
        ("blocked_conv", "conversation_blocked"),
        ("disabled_account", "sms_account_disabled"),
    ],
)
def test_fail_closed_outreach_escalates_without_faking_success(
    db_session, wf_env, block_mode, expected_reason
):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]

    if block_mode == "opted_out":
        wf_env["client_a1"].opted_out = True
    elif block_mode == "blocked_conv":
        wf_env["conv_a1"].is_blocked = True
    elif block_mode == "disabled_account":
        wf_env["account_a1"].is_enabled = False
    db_session.commit()

    summary = process_appointment_workflow_checks(
        db_session, now=start - timedelta(minutes=10), tenant_id=tenant_a.id
    )
    db_session.commit()

    assert summary.check_ins_sent == 0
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
    assert case.state == "escalated"
    assert case.escalation_reason == expected_reason

    fail_event = (
        db_session.query(AppointmentWorkflowEvent)
        .filter_by(case_id=case.id, event_type="outreach_failed")
        .first()
    )
    assert fail_event is not None
    assert fail_event.meta["reason"] == expected_reason


def test_inbound_sms_eta_and_reschedule_parsing(db_session, wf_env):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]
    conv = wf_env["conv_a1"]

    process_appointment_workflow_checks(
        db_session, now=start - timedelta(minutes=10), tenant_id=tenant_a.id
    )
    db_session.commit()
    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=tenant_a.id, booking_id=booking.id)
        .one()
    )

    # Customer replies with explicit ETA
    msg_eta = SmsMessage(
        tenant_id=tenant_a.id,
        provider_id=wf_env["provider_a1"].id,
        sms_account_id=wf_env["account_a1"].id,
        conversation_id=conv.id,
        body="Sorry stuck in traffic, about 12 mins away!",
        normalized_body="sorry stuck in traffic, about 12 mins away!",
        direction="inbound",
        author_type="customer",
        status="received",
        occurred_at=start + timedelta(minutes=2),
        received_at=start + timedelta(minutes=2),
    )
    db_session.add(msg_eta)
    db_session.flush()

    updated = handle_inbound_sms_for_workflow(db_session, conv, msg_eta)
    db_session.commit()
    assert updated is not None
    assert updated.state == "eta_received"
    assert updated.reported_eta_minutes == 12
    assert updated.expected_arrival_at is not None

    # Customer later asks to reschedule -> must escalate, NEVER auto-reschedule
    msg_resched = SmsMessage(
        tenant_id=tenant_a.id,
        provider_id=wf_env["provider_a1"].id,
        sms_account_id=wf_env["account_a1"].id,
        conversation_id=conv.id,
        body="Actually can we reschedule to later today?",
        normalized_body="actually can we reschedule to later today?",
        direction="inbound",
        author_type="customer",
        status="received",
        occurred_at=start + timedelta(minutes=4),
        received_at=start + timedelta(minutes=4),
    )
    db_session.add(msg_resched)
    db_session.flush()

    updated2 = handle_inbound_sms_for_workflow(db_session, conv, msg_resched)
    db_session.commit()
    db_session.refresh(booking)
    assert updated2 is not None
    assert updated2.state == "escalated"
    assert updated2.escalation_reason == "client_requested_reschedule"
    assert booking.status == BookingStatus.CONFIRMED
    assert booking.start_time.replace(tzinfo=timezone.utc) == start


def test_atomic_reschedule_happy_path_and_conflict_rollback(db_session, wf_env):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    booking = wf_env["booking_a1"]
    admin_a = wf_env["admin_a"]

    # Create a second booking at 12:00-12:45 on the same provider to force a collision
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

    # 1a. Exact start-time conflict against other_booking -> raises conflict AND preserves original slots!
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

    # 1b. Partial overlap conflict against other_booking's BookingSlotAllocation -> raises conflict AND preserves original slots!
    with pytest.raises(AppointmentWorkflowConflictError):
        reschedule_booking_atomically(
            db_session,
            tenant_id=tenant_a.id,
            booking_id=booking.id,
            new_start=other_start + timedelta(minutes=15),
            new_end=other_end + timedelta(minutes=15),
            actor_user_id=admin_a.id,
        )
    db_session.commit()

    db_session.refresh(booking)
    assert booking.start_time.replace(tzinfo=timezone.utc) == start
    assert booking.status == BookingStatus.CONFIRMED
    after_conflict_slots = sorted(
        a.slot_start
        for a in db_session.query(BookingSlotAllocation)
        .filter_by(booking_id=booking.id)
        .all()
    )
    assert after_conflict_slots == orig_slots

    # 2. Conflict against active BlockedTime -> raises conflict AND preserves original slots!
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

    # 3. Happy path: move to 16:00-16:45 (same day, clear window) -> keeps CONFIRMED & emits outbox event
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
    assert updated_booking.end_time.replace(tzinfo=timezone.utc) == happy_end

    outbox_ev = (
        db_session.query(OutboxEvent)
        .filter_by(tenant_id=tenant_a.id, type="booking.rescheduled")
        .order_by(OutboxEvent.id.desc())
        .first()
    )
    assert outbox_ev is not None
    assert outbox_ev.data()["status"] == BookingStatus.CONFIRMED.value


def test_api_tenant_and_provider_isolation_and_actions(client, db_session, wf_env):
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]
    tenant_b = wf_env["tenant_b"]

    process_appointment_workflow_checks(
        db_session, now=start - timedelta(minutes=10), tenant_id=tenant_a.id
    )
    db_session.commit()
    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=tenant_a.id, booking_id=wf_env["booking_a1"].id)
        .one()
    )

    # Tenant B admin cannot see Tenant A's case
    res_b_list = client.get(
        "/api/admin/appointment-workflows",
        headers=_auth_headers(tenant_b, wf_env["admin_b"]),
    )
    assert res_b_list.status_code == 200
    assert res_b_list.json() == []

    res_b_detail = client.get(
        f"/api/admin/appointment-workflows/{case.id}",
        headers=_auth_headers(tenant_b, wf_env["admin_b"]),
    )
    assert res_b_detail.status_code == 404

    # Provider A2 in Tenant A cannot see or mutate Provider A1's case
    res_p2_list = client.get(
        "/api/admin/appointment-workflows",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a2"]),
    )
    assert res_p2_list.status_code == 200
    assert res_p2_list.json() == []

    res_p2_detail = client.get(
        f"/api/admin/appointment-workflows/{case.id}",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a2"]),
    )
    assert res_p2_detail.status_code == 404

    # Provider A1 CAN see and record ETA, pause, and resolve their own case
    res_p1_detail = client.get(
        f"/api/admin/appointment-workflows/{case.id}",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a1"]),
    )
    assert res_p1_detail.status_code == 200
    assert res_p1_detail.json()["id"] == case.id

    res_eta = client.post(
        f"/api/admin/appointment-workflows/{case.id}/eta",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a1"]),
        json={"eta_minutes": 15},
    )
    assert res_eta.status_code == 200
    assert res_eta.json()["state"] == "eta_received"
    assert res_eta.json()["reported_eta_minutes"] == 15

    res_pause = client.post(
        f"/api/admin/appointment-workflows/{case.id}/pause",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a1"]),
        json={"paused": True},
    )
    assert res_pause.status_code == 200
    assert res_pause.json()["automation_paused"] is True

    # Manual nudge on opted-out client fails closed with 409
    wf_env["client_a1"].opted_out = True
    db_session.commit()
    res_nudge_blocked = client.post(
        f"/api/admin/appointment-workflows/{case.id}/nudge",
        headers=_auth_headers(tenant_a, wf_env["provider_user_a1"]),
        json={},
    )
    assert res_nudge_blocked.status_code == 409

    # Resolve with mark_no_show=False
    res_resolve = client.post(
        f"/api/admin/appointment-workflows/{case.id}/resolve",
        headers=_auth_headers(tenant_a, wf_env["admin_a"]),
        json={"resolution_reason": "client_arrived_manual", "mark_no_show": False},
    )
    assert res_resolve.status_code == 200
    assert res_resolve.json()["state"] == "resolved"


def test_unlinked_provider_user_fails_closed_with_403(client, db_session, wf_env):
    """A provider-role user with provider_id=None must receive HTTP 403 on all workflow endpoints."""
    start = wf_env["now"]
    tenant_a = wf_env["tenant_a"]

    process_appointment_workflow_checks(
        db_session, now=start - timedelta(minutes=10), tenant_id=tenant_a.id
    )
    db_session.commit()
    case = (
        db_session.query(AppointmentWorkflowCase)
        .filter_by(tenant_id=tenant_a.id, booking_id=wf_env["booking_a1"].id)
        .one()
    )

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
    assert client.get(f"/api/admin/appointment-workflows/{case.id}", headers=headers).status_code == 403
    assert client.post("/api/admin/appointment-workflows/run-check", headers=headers).status_code == 403
    assert (
        client.post(
            f"/api/admin/appointment-workflows/{case.id}/eta",
            headers=headers,
            json={"eta_minutes": 10},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/api/admin/appointment-workflows/{case.id}/pause",
            headers=headers,
            json={"paused": True},
        ).status_code
        == 403
    )
