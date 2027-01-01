"""Phase 0 baseline defect reproduction suite (strict xfail on baseline).

Each test uses isolated synthetic fixtures and local test transports only (zero
network calls) and asserts the *desired* post-remediation invariant so that it
deterministically XFAILs on the current baseline.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy.exc import IntegrityError

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import AppointmentWorkflowCase
from app.models.booking import Booking
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.client import Client
from app.models.notification import NotificationLog, ReminderRule
from app.models.outbox import OutboxEvent
from app.models.provider import Provider
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services.booking import appointment_workflow_service as wf_svc
from app.services.booking import itinerary_service
from app.services.booking import slot_allocation_service
from app.services.booking.appointment_workflow_service import reschedule_booking_atomically
from app.services.booking.itinerary_service import recalculate_provider_itinerary
from app.services.sms.arrival_service import create_arrival_session
from app.services.sms.booking_notification_service import process_due_booking_reminders
from app.services.sms.outbox_worker import process_pending_sms_outbound_jobs
from app.services.sms.transports.base import TransportSendResult


def _seed_base_tenant(
    db_session,
    *,
    subdomain: str,
    tz: str = "Australia/Hobart",
    allow_out_call: bool = True,
):
    tenant = Tenant(
        name=f"SYNTHETIC {subdomain}",
        subdomain=subdomain,
        timezone=tz,
        allow_in_call=True,
        allow_out_call=allow_out_call,
        address="Base",
        latitude=0.0,
        longitude=0.0,
    )
    db_session.add(tenant)
    db_session.flush()

    admin = User(
        tenant_id=tenant.id,
        login=f"admin-{subdomain}@example.com",
        email=f"admin-{subdomain}@example.com",
        password_hash="synthetic-not-a-credential",
        role="admin",
        is_active=True,
    )
    provider = Provider(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Provider {subdomain}",
        active=True,
        allow_in_call=True,
        allow_out_call=allow_out_call,
        in_call_address="Base",
    )
    service = Service(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Service {subdomain}",
        duration=60,
        price=150.0,
        active=True,
        allow_in_call=True,
        allow_out_call=allow_out_call,
        deposit_amount=0.0,
    )
    client = Client(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Client {subdomain}",
        phone="0411222333",
        active=True,
    )
    db_session.add_all([admin, provider, service, client])
    db_session.flush()

    db_session.add(
        ServiceProvider(tenant_id=tenant.id, provider_id=provider.id, service_id=service.id)
    )
    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name=f"SYNTHETIC Account {subdomain}",
        sender_address="61400000099",
        is_enabled=True,
        ai_enabled=False,
        ai_mode="off",
    )
    db_session.add(account)
    db_session.commit()
    return {
        "tenant": tenant,
        "admin": admin,
        "provider": provider,
        "service": service,
        "client": client,
        "account": account,
    }


def _admin_headers(tenant: Tenant, user: User) -> dict[str, str]:
    token = create_access_token(
        {"sub": str(user.id), "role": user.role, "tenant_id": tenant.id}
    )
    return {
        "Authorization": f"Bearer {token}",
        "X-Tenant": tenant.subdomain,
        "X-Token": token,
    }


@pytest.mark.xfail(strict=True, reason="Baseline defect R-01 — target Phase 1")
def test_r01_cancelled_booking_reminder_suppressed_by_outbox_worker(db_session):
    """R-01: Queued reminder SMS must NOT be dispatched after booking is cancelled."""
    env = _seed_base_tenant(db_session, subdomain="p0-r01")
    now = datetime(2026, 12, 15, 2, 0, 0, tzinfo=timezone.utc)

    rule = ReminderRule(
        tenant_id=env["tenant"].id,
        name="SYNTHETIC 60m Reminder",
        event_type="booking.start",
        channel="sms",
        timing="before",
        offset_minutes=60,
        active=True,
    )
    db_session.add(rule)

    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=now + timedelta(minutes=30),
        end_time=now + timedelta(minutes=90),
        created_at=now - timedelta(hours=3),
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add(booking)
    db_session.commit()

    summary = process_due_booking_reminders(
        db_session, now=now, tenant_id=env["tenant"].id
    )
    assert summary["enqueued"] == 1

    job = db_session.query(SmsOutboundJob).filter_by(tenant_id=env["tenant"].id).one()
    msg = db_session.query(SmsMessage).filter_by(id=job.message_id).one()
    assert job.status == "PENDING"

    # Cancel booking before outbox worker dispatches the queued reminder
    booking.status = BookingStatus.CANCELLED
    db_session.commit()

    sent_calls = []

    class _SpyAdapter:
        def normalise_address(self, addr: str) -> str:
            return addr

        async def send(self, account, command):
            sent_calls.append(command)
            return TransportSendResult(
                status="success",
                delivery_status="sent",
                provider_message_id="sim-r01",
            )

    with patch(
        "app.services.sms.outbox_worker.get_transport_adapter",
        return_value=_SpyAdapter(),
    ):
        asyncio.run(
            process_pending_sms_outbound_jobs(
                db_session, tenant_id=env["tenant"].id, now=now
            )
        )

    db_session.refresh(job)
    db_session.refresh(msg)
    assert len(sent_calls) == 0
    assert msg.status != "sent"
    assert job.status != "SUCCESS"


@pytest.mark.xfail(strict=True, reason="Baseline defect R-05 — target Phase 2")
def test_r05_hobart_morning_reschedule_uses_tenant_local_date_for_itinerary(
    db_session, monkeypatch
):
    """R-05: Rescheduling an Australia/Hobart morning booking passes tenant-local date to itinerary."""
    env = _seed_base_tenant(db_session, subdomain="p0-r05", tz="Australia/Hobart")

    # 2026-12-15 09:00 AEDT (UTC+11) == 2026-12-14 22:00 UTC (previous UTC calendar date)
    orig_start = datetime(2026, 12, 14, 22, 0, 0, tzinfo=timezone.utc)
    orig_end = orig_start + timedelta(minutes=60)
    new_start = datetime(2026, 12, 14, 23, 0, 0, tzinfo=timezone.utc)
    new_end = new_start + timedelta(minutes=60)

    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=orig_start,
        end_time=orig_end,
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add(booking)
    db_session.commit()
    slot_allocation_service.create_allocations_for_booking(db_session, booking=booking)
    db_session.commit()

    recorded_dates: list[date] = []
    real_recalc = wf_svc.recalculate_provider_itinerary

    def _spy_recalc(db, provider_id, target_date, *args, **kwargs):
        recorded_dates.append(
            target_date.date() if isinstance(target_date, datetime) else target_date
        )
        return real_recalc(db, provider_id, target_date, *args, **kwargs)

    monkeypatch.setattr(wf_svc, "recalculate_provider_itinerary", _spy_recalc)

    reschedule_booking_atomically(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=booking.id,
        new_start=new_start,
        new_end=new_end,
        ignore_buffers=False,
    )

    assert date(2026, 12, 15) in recorded_dates


@pytest.mark.xfail(strict=True, reason="Baseline defect R-06 — target Phase 2")
def test_r06_reschedule_ignore_buffers_incall_reconciles_new_date_itinerary(
    db_session, monkeypatch
):
    """R-06: reschedule_booking_atomically(..., ignore_buffers=True) on in-call booking reconciles new_date."""
    env = _seed_base_tenant(db_session, subdomain="p0-r06", tz="UTC")

    orig_start = datetime(2026, 12, 15, 10, 0, 0, tzinfo=timezone.utc)
    orig_end = orig_start + timedelta(minutes=60)
    new_start = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)
    new_end = new_start + timedelta(minutes=60)

    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=orig_start,
        end_time=orig_end,
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add(booking)
    db_session.commit()
    slot_allocation_service.create_allocations_for_booking(db_session, booking=booking)
    db_session.commit()

    recorded_dates: list[date] = []
    real_recalc = wf_svc.recalculate_provider_itinerary

    def _spy_recalc(db, provider_id, target_date, *args, **kwargs):
        recorded_dates.append(
            target_date.date() if isinstance(target_date, datetime) else target_date
        )
        return real_recalc(db, provider_id, target_date, *args, **kwargs)

    monkeypatch.setattr(wf_svc, "recalculate_provider_itinerary", _spy_recalc)

    reschedule_booking_atomically(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=booking.id,
        new_start=new_start,
        new_end=new_end,
        ignore_buffers=True,
    )

    assert date(2026, 12, 15) in recorded_dates


@pytest.mark.xfail(strict=True, reason="Baseline defect R-08 — target Phase 1")
def test_r08_booking_confirmation_sms_failure_does_not_silently_commit_and_swallow(
    db_session, client
):
    """R-08: Failure in enqueue_booking_confirmation_sms must fail atomically or persist a durable follow-up."""
    env = _seed_base_tenant(db_session, subdomain="p0-r08")
    rule = ReminderRule(
        tenant_id=env["tenant"].id,
        name="SYNTHETIC Confirmation",
        event_type="booking.confirmed",
        channel="sms",
        timing="after",
        offset_minutes=0,
        active=True,
    )
    db_session.add(rule)
    db_session.commit()

    start = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    end = start + timedelta(minutes=60)
    headers = _admin_headers(env["tenant"], env["admin"])

    with patch(
        "app.services.sms.booking_notification_service.enqueue_outbound_message_transactional",
        side_effect=RuntimeError("simulated outbox failure"),
    ):
        resp = client.post(
            "/api/bookings",
            headers=headers,
            json={
                "client_id": env["client"].id,
                "provider_id": env["provider"].id,
                "service_id": env["service"].id,
                "start_time": start.isoformat(),
                "end_time": end.isoformat(),
                "status": "confirmed",
                "service_mode": "in_call",
            },
        )

    bookings_count = db_session.query(Booking).filter_by(tenant_id=env["tenant"].id).count()
    sms_jobs_count = db_session.query(SmsOutboundJob).filter_by(tenant_id=env["tenant"].id).count()
    notif_logs_count = db_session.query(NotificationLog).count()
    retry_outbox_count = (
        db_session.query(OutboxEvent)
        .filter(
            OutboxEvent.tenant_id == env["tenant"].id,
            OutboxEvent.event_type != "booking.created",
        )
        .count()
    )

    # Desired invariant: either request failed atomically (no committed booking) OR
    # a durable SMS/notification/outbox follow-up record exists instead of silent swallow.
    assert (
        (resp.status_code >= 500 and bookings_count == 0)
        or sms_jobs_count > 0
        or notif_logs_count > 0
        or retry_outbox_count > 0
    )


def test_r09_noshow_releases_slot_allocations_and_reconciles_workflow_and_arrival(
    db_session, client
):
    """R-09: POST /api/bookings/{id}/noshow must release slots and reconcile workflow case & arrival session."""
    env = _seed_base_tenant(db_session, subdomain="p0-r09")
    start = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    end = start + timedelta(minutes=60)

    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=start,
        end_time=end,
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add(booking)
    db_session.flush()
    slot_allocation_service.create_allocations_for_booking(db_session, booking=booking)

    conv = SmsConversation(
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        sms_account_id=env["account"].id,
        client_id=env["client"].id,
        customer_address="+61411222333",
        state="auto-reply",
        source="sms",
    )
    db_session.add(conv)
    db_session.flush()

    case = AppointmentWorkflowCase(
        tenant_id=env["tenant"].id,
        booking_id=booking.id,
        provider_id=env["provider"].id,
        client_id=env["client"].id,
        conversation_id=conv.id,
        state="monitoring",
        monitored_start_time=start,
    )
    db_session.add(case)

    invitation = create_arrival_session(
        db_session,
        tenant_id=env["tenant"].id,
        conversation_id=conv.id,
        booking_id=booking.id,
        now=start - timedelta(minutes=10),
    )
    db_session.commit()

    headers = _admin_headers(env["tenant"], env["admin"])
    resp = client.post(f"/api/bookings/{booking.id}/noshow", headers=headers)
    assert resp.status_code == 200

    remaining_slots = (
        db_session.query(BookingSlotAllocation)
        .filter(BookingSlotAllocation.booking_id == booking.id)
        .count()
    )
    db_session.refresh(case)
    arrival_sess = (
        db_session.query(SmsArrivalSession)
        .filter(SmsArrivalSession.id == invitation.session.id)
        .one()
    )

    assert remaining_slots == 0
    assert case.state != "monitoring"
    assert arrival_sess.status in {"closed", "expired"} or arrival_sess.closed_at is not None


@pytest.mark.xfail(strict=True, reason="Baseline defect R-16 — target Phase 2")
def test_r16_itinerary_integrity_error_does_not_rollback_caller_transaction(
    db_session, monkeypatch
):
    """R-16: IntegrityError in recalculate_provider_itinerary must not rollback caller's uncommitted work."""
    env = _seed_base_tenant(db_session, subdomain="p0-r16", tz="UTC")
    start = datetime(2026, 12, 16, 10, 0, 0, tzinfo=timezone.utc)
    end = start + timedelta(minutes=60)

    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=start,
        end_time=end,
        status=BookingStatus.CONFIRMED,
        service_mode="out_call",
        service_address="Base",
    )
    db_session.add(booking)
    db_session.commit()

    # Caller performs uncommitted work in the active transaction
    provider = env["provider"]
    provider.name = "UNCOMMITTED_CALLER_CHANGE"
    db_session.flush()

    def _raise_slot_conflict(*args, **kwargs):
        raise IntegrityError(
            "INSERT INTO booking_slot_allocations",
            {},
            Exception(
                "UNIQUE constraint failed: booking_slot_allocations.provider_id, booking_slot_allocations.slot_start"
            ),
        )

    monkeypatch.setattr(
        itinerary_service, "_synchronize_booking_slot_allocations", _raise_slot_conflict
    )

    recalculate_provider_itinerary(
        db_session,
        provider_id=provider.id,
        target_date=date(2026, 12, 16),
    )

    # Desired invariant: caller's uncommitted change survives inside the outer transaction
    current_name = (
        db_session.query(Provider.name).filter(Provider.id == provider.id).scalar()
    )
    assert current_name == "UNCOMMITTED_CALLER_CHANGE"
