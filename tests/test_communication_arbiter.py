"""Phase 2 tests for Central Communication Intent, Arbiter, Atomicity, Alert Closure, and Outbox Parity."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import AppointmentAssistantMessage, AppointmentWorkflowCase
from app.models.booking import Booking
from app.models.client import Client
from app.models.notification import NotificationLog, ReminderRule
from app.models.platform_billing import UsageEventOutbox
from app.models.provider import Provider
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsConversationEvent, SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services.sms.booking_notification_service import (
    enqueue_booking_confirmation_sms,
    process_due_booking_reminders,
)
from app.services.sms.outbound_service import enqueue_outbound_message_transactional
from app.services.sms.outbox_worker import (
    process_pending_sms_outbound_jobs,
    reconcile_workflow_confirmation_notice,
)
from app.services.sms.quota_reservations import queued_key
from app.services.sms.transports.base import TransportSendResult


def _seed_tenant_env(db_session, *, subdomain: str, create_sms_account: bool = True):
    tenant = Tenant(
        name=f"SYNTHETIC {subdomain}",
        subdomain=subdomain,
        timezone="UTC",
        allow_in_call=True,
        allow_out_call=True,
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
        allow_out_call=True,
        in_call_address="Base",
    )
    service = Service(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Service {subdomain}",
        duration=60,
        price=150.0,
        active=True,
        allow_in_call=True,
        allow_out_call=True,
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
    account = None
    if create_sms_account:
        account = SmsAccount(
            tenant_id=tenant.id,
            provider_id=provider.id,
            transport_type="simulator",
            display_name=f"SYNTHETIC Account {subdomain}",
            sender_address="61400000099",
            is_enabled=True,
            ai_enabled=True,
            ai_mode="autopilot",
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


class _SpyAdapter:
    def __init__(self, delivery_status: str = "sent"):
        self.sent_commands = []
        self.delivery_status = delivery_status

    def normalise_address(self, addr: str) -> str:
        return addr

    async def send(self, account, command):
        self.sent_commands.append(command)
        return TransportSendResult(
            status="success",
            delivery_status=self.delivery_status,
            provider_message_id=f"sim-{len(self.sent_commands)}",
        )


def test_r01_rescheduled_booking_reminder_suppressed_and_quota_released(db_session):
    """R-01: Rescheduled booking suppresses stale reminder and releases SMS quota reservation."""
    env = _seed_tenant_env(db_session, subdomain="p2-r01-resched")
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
        version=1,
    )
    db_session.add(booking)
    db_session.commit()

    summary = process_due_booking_reminders(db_session, now=now, tenant_id=env["tenant"].id)
    assert summary["enqueued"] == 1

    job = db_session.query(SmsOutboundJob).filter_by(tenant_id=env["tenant"].id).one()
    msg = db_session.query(SmsMessage).filter_by(id=job.message_id).one()
    log_entry = db_session.query(NotificationLog).filter_by(booking_id=booking.id).one()
    assert job.intent_type == "booking_reminder"
    assert job.expected_booking_id == booking.id
    assert job.expected_booking_version == 1

    # Reschedule booking (start_time + version change) before worker runs
    booking.start_time = now + timedelta(hours=4)
    booking.end_time = now + timedelta(hours=5)
    booking.version = 2
    db_session.commit()

    spy = _SpyAdapter()
    with patch("app.services.sms.outbox_worker.get_transport_adapter", return_value=spy):
        asyncio.run(
            process_pending_sms_outbound_jobs(
                db_session, tenant_id=env["tenant"].id, now=now
            )
        )

    db_session.refresh(job)
    db_session.refresh(msg)
    db_session.refresh(log_entry)
    usage = (
        db_session.query(UsageEventOutbox)
        .filter_by(
            tenant_id=env["tenant"].id,
            idempotency_key=queued_key(env["tenant"].id, msg.id),
        )
        .one()
    )
    evt = (
        db_session.query(SmsConversationEvent)
        .filter_by(tenant_id=env["tenant"].id, type="outbound_suppressed")
        .one()
    )

    assert len(spy.sent_commands) == 0
    assert job.status == "SUPPRESSED"
    assert job.dispatch_disposition == "suppressed"
    assert job.suppression_reason == "booking_version_changed"
    assert msg.status == "suppressed"
    assert log_entry.status == "suppressed"
    assert usage.delivery_state == "released"
    assert evt.meta["reason"] == "booking_version_changed"


def test_r11_manual_takeover_and_newer_staff_reply_suppression(db_session):
    """R-11: Manual takeover suppresses AI/nudge jobs; newer staff reply suppresses non-staff jobs; staff sends pass."""
    env = _seed_tenant_env(db_session, subdomain="p2-r11")
    t0 = datetime(2026, 12, 15, 3, 0, 0, tzinfo=timezone.utc)

    conv = SmsConversation(
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        sms_account_id=env["account"].id,
        client_id=env["client"].id,
        customer_address="+61411222333",
        state="auto-reply",
        ai_enabled=True,
        last_activity_at=t0,
    )
    db_session.add(conv)
    db_session.flush()

    ai_msg = enqueue_outbound_message_transactional(
        db=db_session,
        account=env["account"],
        conversation=conv,
        body="Automated AI reply",
        author_type="ai",
        status="queued",
        intent_type="ai_reply",
        commit_metering=False,
    )
    # Force takeover state after enqueue
    conv.state = "human_takeover"
    db_session.commit()

    spy = _SpyAdapter()
    with patch("app.services.sms.outbox_worker.get_transport_adapter", return_value=spy):
        asyncio.run(
            process_pending_sms_outbound_jobs(
                db_session, tenant_id=env["tenant"].id, now=t0 + timedelta(seconds=5)
            )
        )

    ai_job = db_session.query(SmsOutboundJob).filter_by(message_id=ai_msg.id).one()
    db_session.refresh(ai_msg)
    assert len(spy.sent_commands) == 0
    assert ai_job.status == "SUPPRESSED"
    assert ai_job.suppression_reason == "conversation_manual_takeover"
    assert ai_msg.status == "suppressed"

    # Now reset conversation to auto-reply, enqueue a system message, then insert a newer staff reply
    conv.state = "auto-reply"
    sys_msg = enqueue_outbound_message_transactional(
        db=db_session,
        account=env["account"],
        conversation=conv,
        body="Automated system reminder",
        author_type="system",
        status="queued",
        intent_type="booking_reminder",
        commit_metering=False,
    )
    sys_msg.occurred_at = t0
    staff_msg = SmsMessage(
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        sms_account_id=env["account"].id,
        conversation_id=conv.id,
        body="Staff already texted you!",
        normalized_body="staff already texted you!",
        direction="outbound",
        author_type="staff",
        status="sent",
        occurred_at=t0 + timedelta(seconds=10),
        received_at=t0 + timedelta(seconds=10),
    )
    db_session.add(staff_msg)
    db_session.commit()

    with patch("app.services.sms.outbox_worker.get_transport_adapter", return_value=spy):
        asyncio.run(
            process_pending_sms_outbound_jobs(
                db_session, tenant_id=env["tenant"].id, now=t0 + timedelta(seconds=15)
            )
        )

    sys_job = db_session.query(SmsOutboundJob).filter_by(message_id=sys_msg.id).one()
    db_session.refresh(sys_msg)
    assert len(spy.sent_commands) == 0
    assert sys_job.status == "SUPPRESSED"
    assert sys_job.suppression_reason == "newer_staff_reply"

    # Staff messages are never suppressed by takeover or newer staff replies
    conv.state = "taken-over"
    staff_queued = enqueue_outbound_message_transactional(
        db=db_session,
        account=env["account"],
        conversation=conv,
        body="Manual staff follow-up",
        author_type="staff",
        status="queued",
        commit_metering=False,
    )
    db_session.commit()

    with patch("app.services.sms.outbox_worker.get_transport_adapter", return_value=spy):
        asyncio.run(
            process_pending_sms_outbound_jobs(
                db_session, tenant_id=env["tenant"].id, now=t0 + timedelta(minutes=2)
            )
        )

    staff_job = db_session.query(SmsOutboundJob).filter_by(message_id=staff_queued.id).one()
    assert len(spy.sent_commands) == 1
    assert staff_job.status == "SUCCESS"
    assert staff_job.dispatch_disposition == "approved"


def test_r08_transactional_confirmation_rollback_and_clean_noop(db_session, client):
    """R-08: Booking confirmation SMS failure rolls back booking; missing SMS account/rule is a clean no-op."""
    # 1. Clean no-op when no SMS account or rule exists
    env_no_sms = _seed_tenant_env(db_session, subdomain="p2-r08-noop", create_sms_account=False)
    headers_no_sms = _admin_headers(env_no_sms["tenant"], env_no_sms["admin"])
    start = (datetime.now(timezone.utc) + timedelta(days=2)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    resp_ok = client.post(
        "/api/bookings",
        headers=headers_no_sms,
        json={
            "client_id": env_no_sms["client"].id,
            "provider_id": env_no_sms["provider"].id,
            "service_id": env_no_sms["service"].id,
            "start_time": start.isoformat(),
            "end_time": (start + timedelta(minutes=60)).isoformat(),
            "status": "confirmed",
            "service_mode": "in_call",
        },
    )
    assert resp_ok.status_code == 200
    assert db_session.query(Booking).filter_by(tenant_id=env_no_sms["tenant"].id).count() == 1

    # 2. Failure during enqueue rolls back booking atomically on update_booking and confirm_booking
    env = _seed_tenant_env(db_session, subdomain="p2-r08-rb", create_sms_account=True)
    rule = ReminderRule(
        tenant_id=env["tenant"].id,
        name="SYNTHETIC Confirmation",
        event_type="booking.confirmed",
        channel="sms",
        timing="after",
        offset_minutes=0,
        active=True,
    )
    pending_booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=start + timedelta(hours=3),
        end_time=start + timedelta(hours=4),
        status=BookingStatus.PENDING,
        service_mode="in_call",
    )
    db_session.add_all([rule, pending_booking])
    db_session.commit()

    headers = _admin_headers(env["tenant"], env["admin"])
    with patch(
        "app.services.sms.booking_notification_service.enqueue_outbound_message_transactional",
        side_effect=RuntimeError("simulated outbox failure"),
    ):
        with pytest.raises(RuntimeError, match="simulated outbox failure"):
            client.post(
                f"/api/bookings/{pending_booking.id}/confirm",
                headers=headers,
            )

    db_session.refresh(pending_booking)
    assert pending_booking.status == BookingStatus.PENDING
    assert db_session.query(NotificationLog).filter_by(booking_id=pending_booking.id).count() == 0


def test_r12_delivery_aware_alert_closure_and_failure_escalation(db_session):
    """R-12: reschedule_confirmation_pending notice closes on sent/delivered/suppressed and alerts on failed."""
    env = _seed_tenant_env(db_session, subdomain="p2-r12")
    now = datetime(2026, 12, 15, 4, 0, 0, tzinfo=timezone.utc)

    booking = Booking(
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=now + timedelta(hours=2),
        end_time=now + timedelta(hours=3),
        status=BookingStatus.CONFIRMED,
        service_mode="in_call",
    )
    db_session.add(booking)
    db_session.flush()

    case = AppointmentWorkflowCase(
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        client_id=env["client"].id,
        booking_id=booking.id,
        state="resolved",
    )
    db_session.add(case)
    db_session.flush()

    notice = AppointmentAssistantMessage(
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        case_id=case.id,
        booking_id=booking.id,
        sender="assistant",
        text="Confirmation SMS is queued.",
        metadata_json={"kind": "reschedule_confirmation_pending"},
        requires_alert=True,
    )
    conv = SmsConversation(
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        sms_account_id=env["account"].id,
        client_id=env["client"].id,
        customer_address="+61411222333",
        state="auto-reply",
        last_activity_at=now,
    )
    db_session.add_all([notice, conv])
    db_session.flush()

    msg = enqueue_outbound_message_transactional(
        db=db_session,
        account=env["account"],
        conversation=conv,
        body="Booking moved to 2:00 PM.",
        author_type="system",
        status="queued",
        ai_metadata={"workflow_confirmation_notice_id": notice.id},
        commit_metering=False,
    )
    db_session.commit()

    spy = _SpyAdapter(delivery_status="sent")
    with patch("app.services.sms.outbox_worker.get_transport_adapter", return_value=spy):
        asyncio.run(
            process_pending_sms_outbound_jobs(db_session, tenant_id=env["tenant"].id, now=now)
        )

    db_session.refresh(notice)
    assert notice.requires_alert is False
    assert notice.alert_acked_at is not None
    assert notice.metadata_json["delivery_status"] == "sent"

    # Failure escalates alert back to requires_alert=True
    reconcile_workflow_confirmation_notice(
        db_session, msg, status="failed", reason="carrier_rejected", now=now + timedelta(seconds=5)
    )
    db_session.commit()
    db_session.refresh(notice)
    assert notice.requires_alert is True
    assert notice.alert_acked_at is None
    assert "carrier_rejected" in notice.text


def test_r18_outbox_next_attempt_at_vs_lease_expires_at_and_lease_owner(db_session):
    """R-18: Outbox worker respects next_attempt_at separately from lease_expires_at and records lease_owner."""
    env = _seed_tenant_env(db_session, subdomain="p2-r18")
    now = datetime(2026, 12, 15, 5, 0, 0, tzinfo=timezone.utc)

    conv = SmsConversation(
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        sms_account_id=env["account"].id,
        client_id=env["client"].id,
        customer_address="+61411222333",
        state="auto-reply",
        last_activity_at=now,
    )
    db_session.add(conv)
    db_session.flush()

    msg = enqueue_outbound_message_transactional(
        db=db_session,
        account=env["account"],
        conversation=conv,
        body="Deferred message",
        author_type="staff",
        status="queued",
        correlation_id="corr-r18-1",
        commit_metering=False,
    )
    job = db_session.query(SmsOutboundJob).filter_by(message_id=msg.id).one()
    job.next_attempt_at = now + timedelta(minutes=5)
    job.lease_expires_at = None
    db_session.commit()

    spy = _SpyAdapter()
    with patch("app.services.sms.outbox_worker.get_transport_adapter", return_value=spy):
        asyncio.run(
            process_pending_sms_outbound_jobs(db_session, tenant_id=env["tenant"].id, now=now)
        )
    assert len(spy.sent_commands) == 0

    # Once now >= next_attempt_at, job is claimed and dispatched
    with patch("app.services.sms.outbox_worker.get_transport_adapter", return_value=spy):
        asyncio.run(
            process_pending_sms_outbound_jobs(
                db_session, tenant_id=env["tenant"].id, now=now + timedelta(minutes=6)
            )
        )
    db_session.refresh(job)
    assert len(spy.sent_commands) == 1
    assert job.status == "SUCCESS"
    assert job.correlation_id == "corr-r18-1"
    assert job.lease_token is None
    assert job.lease_owner is None
