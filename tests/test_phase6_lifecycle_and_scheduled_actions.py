"""Phase 6 verification tests: Lifecycle Corrections, R-07 Room End & Durable Scheduled Actions."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, inspect

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.booking import Booking, ServiceMode
from app.models.client import Client
from app.models.disruption import (
    BookingLifecycleCorrection,
    ClientCommitment,
    OperatorScheduledAction,
)
from app.models.outbox import BookingEvent, OutboxEvent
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
from app.services.booking.disruption_engine import (
    DisruptionAuthorityError,
    DisruptionConflictError,
    DisruptionValidationError,
)
from app.services.booking.lifecycle_correction_service import record_lifecycle_correction
from app.services.booking.operational_window import normalize_to_utc
from app.services.booking.operations_policy_service import upsert_policy
from app.services.booking.scheduled_action_service import (
    cancel_scheduled_action,
    create_scheduled_action,
    list_scheduled_actions,
    process_due_scheduled_actions,
)
from app.services.sms.arrival_service import (
    _effective_room_end,
    find_in_room_arrival_session,
    process_arrival_lifecycle_tick,
    process_repeated_arrival_alerts,
)


def _auth_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }


def _seed_phase6_env(db_session, *, subdomain: str):
    tenant = Tenant(
        name=f"SYNTHETIC {subdomain}",
        subdomain=subdomain,
        timezone="UTC",
        allow_in_call=True,
        allow_out_call=True,
        address="100 Macquarie St, Hobart TAS 7000",
    )
    db_session.add(tenant)
    db_session.flush()

    owner = User(
        tenant_id=tenant.id,
        login=f"owner_{subdomain}",
        password_hash="synthetic-not-a-credential",
        role="owner",
    )
    staff = User(
        tenant_id=tenant.id,
        login=f"staff_{subdomain}",
        password_hash="synthetic-not-a-credential",
        role="staff",
    )
    provider = Provider(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Provider {subdomain}",
        active=True,
    )
    service = Service(
        tenant_id=tenant.id,
        name="SYNTHETIC Remedial Massage",
        duration=60,
        price=120.0,
        active=True,
        allow_in_call=True,
        allow_out_call=False,
        buffer_before=0,
        buffer_after=0,
    )
    client = Client(
        tenant_id=tenant.id,
        name="SYNTHETIC Client Phase6",
        email=f"client_{subdomain}@example.invalid",
        phone="+61400000601",
        sms_consent=True,
        opted_out=False,
    )
    db_session.add_all([owner, staff, provider, service, client])
    db_session.flush()

    db_session.add(
        ServiceProvider(
            tenant_id=tenant.id,
            service_id=service.id,
            provider_id=provider.id,
        )
    )
    sms_account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="simulator",
        display_name=f"SYNTHETIC Line {subdomain}",
        sender_address="+61400999600",
        is_enabled=True,
    )
    db_session.add(sms_account)
    db_session.flush()

    conversation = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=sms_account.id,
        client_id=client.id,
        customer_address="+61400000601",
    )
    db_session.add(conversation)
    db_session.flush()

    now = datetime(2027, 1, 2, 10, 0, tzinfo=timezone.utc)
    booking = Booking(
        tenant_id=tenant.id,
        provider_id=provider.id,
        service_id=service.id,
        client_id=client.id,
        start_time=now,
        end_time=now + timedelta(minutes=60),
        status=BookingStatus.CONFIRMED,
        service_mode=ServiceMode.IN_CALL,
        version=1,
    )
    db_session.add(booking)
    db_session.commit()

    return {
        "tenant": tenant,
        "owner": owner,
        "staff": staff,
        "provider": provider,
        "service": service,
        "client": client,
        "sms_account": sms_account,
        "conversation": conversation,
        "booking": booking,
        "now": now,
    }


def test_alembic_x9b0c1d2e329_upgrade_and_downgrade(tmp_path: Path, monkeypatch):
    """Verify x9b0c1d2e329 upgrades cleanly from w8a9b0c1d228 and downgrades cleanly."""
    from app.core.config import settings
    from app.db.database import Base

    db_path = tmp_path / "alembic_phase6.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setattr(settings, "DATABASE_URL", db_url)
    eng = create_engine(db_url)
    Base.metadata.create_all(
        eng,
        tables=[
            t
            for t in Base.metadata.sorted_tables
            if t.name
            not in {"booking_lifecycle_corrections", "operator_scheduled_actions"}
        ],
    )
    cfg = AlembicConfig(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    alembic_command.stamp(cfg, "w8a9b0c1d228")
    alembic_command.upgrade(cfg, "x9b0c1d2e329")
    inspector = inspect(eng)
    tables = set(inspector.get_table_names())
    assert "booking_lifecycle_corrections" in tables
    assert "operator_scheduled_actions" in tables
    eng.dispose()

    alembic_command.downgrade(cfg, "w8a9b0c1d228")
    eng_after = create_engine(db_url)
    inspector_after = inspect(eng_after)
    tables_after = set(inspector_after.get_table_names())
    assert "booking_lifecycle_corrections" not in tables_after
    assert "operator_scheduled_actions" not in tables_after
    eng_after.dispose()


def test_effective_room_end_precedence_and_legacy_fallback(db_session):
    """R-07 / T-12..T-14 / T-56: actual_end_time -> actual_start_time -> room_details_sent_at."""
    env = _seed_phase6_env(db_session, subdomain="p6-room-end")
    booking: Booking = env["booking"]
    now: datetime = env["now"]

    sess = SmsArrivalSession(
        booking_id=booking.id,
        conversation_id=env["conversation"].id,
        token="tok-p6-room-end",
        status="room_sent",
        arrived_at=now,
        acknowledged_at=now + timedelta(minutes=2),
        room_details_sent_at=now + timedelta(minutes=5),
    )
    db_session.add(sess)
    db_session.commit()

    # Legacy fallback when actual_start_time and actual_end_time are None
    assert _effective_room_end(db_session, sess, booking) == normalize_to_utc(
        now + timedelta(minutes=65)
    )

    # actual_start_time takes precedence over room_details_sent_at
    booking.actual_start_time = now + timedelta(minutes=20)
    db_session.flush()
    assert _effective_room_end(db_session, sess, booking) == normalize_to_utc(
        now + timedelta(minutes=80)
    )
    in_room = find_in_room_arrival_session(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        now=now + timedelta(minutes=70),
    )
    assert in_room is not None
    assert in_room[1].id == booking.id

    # actual_end_time ends occupancy immediately
    booking.actual_end_time = now + timedelta(minutes=50)
    db_session.flush()
    assert _effective_room_end(db_session, sess, booking) == normalize_to_utc(
        now + timedelta(minutes=50)
    )
    assert (
        find_in_room_arrival_session(
            db_session,
            tenant_id=env["tenant"].id,
            provider_id=env["provider"].id,
            now=now + timedelta(minutes=55),
        )
        is None
    )


def test_lifecycle_correction_chronology_idempotency_and_timer_sync(db_session):
    """T-15, T-16: chronological validation, idempotency, active timer sync, zero auto-reopen."""
    env = _seed_phase6_env(db_session, subdomain="p6-corr")
    booking: Booking = env["booking"]
    now: datetime = env["now"]

    sess = SmsArrivalSession(
        booking_id=booking.id,
        conversation_id=env["conversation"].id,
        token="tok-p6-corr",
        status="arrived",
        arrived_at=now - timedelta(minutes=2),
        deferred_wait_msg_due_at=now + timedelta(seconds=30),
        deferred_ai_reply_due_at=now + timedelta(seconds=45),
        followup_alert_at=now + timedelta(minutes=2),
        followup_alert_active=True,
    )
    db_session.add(sess)
    db_session.commit()

    # 1. Record actual_arrival_time
    c1 = record_lifecycle_correction(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=booking.id,
        field_name="actual_arrival_time",
        corrected_value=now + timedelta(minutes=5),
        reason="Client checked in at reception",
        idempotency_key="corr-arr-1",
        actor_user_id=env["owner"].id,
        now=now + timedelta(minutes=6),
    )
    db_session.commit()
    db_session.refresh(booking)
    db_session.refresh(sess)
    assert booking.version == 2
    assert normalize_to_utc(sess.arrived_at) == normalize_to_utc(now + timedelta(minutes=5))

    # Idempotent replay returns same row without bumping version
    c1_dup = record_lifecycle_correction(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=booking.id,
        field_name="actual_arrival_time",
        corrected_value=now + timedelta(minutes=5),
        reason="Client checked in at reception",
        idempotency_key="corr-arr-1",
        actor_user_id=env["owner"].id,
        now=now + timedelta(minutes=7),
    )
    assert c1_dup.id == c1.id
    assert booking.version == 2

    # Reusing key for different field raises 409 conflict
    with pytest.raises(DisruptionConflictError):
        record_lifecycle_correction(
            db_session,
            tenant_id=env["tenant"].id,
            booking_id=booking.id,
            field_name="actual_start_time",
            corrected_value=now + timedelta(minutes=10),
            reason="Mismatch",
            idempotency_key="corr-arr-1",
            actor_user_id=env["owner"].id,
        )

    # 2. Chronological violation: actual_start_time < actual_arrival_time -> 422
    with pytest.raises(DisruptionValidationError):
        record_lifecycle_correction(
            db_session,
            tenant_id=env["tenant"].id,
            booking_id=booking.id,
            field_name="actual_start_time",
            corrected_value=now + timedelta(minutes=1),
            reason="Invalid start before arrival",
            idempotency_key="corr-start-invalid",
            actor_user_id=env["owner"].id,
        )

    # 3. Valid actual_start_time clears wait/AI/followup timers and sets voice guard + end alarm
    record_lifecycle_correction(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=booking.id,
        field_name="actual_start_time",
        corrected_value=now + timedelta(minutes=10),
        reason="Service started",
        idempotency_key="corr-start-1",
        actor_user_id=env["owner"].id,
        now=now + timedelta(minutes=11),
    )
    db_session.commit()
    db_session.refresh(sess)
    assert sess.deferred_wait_msg_due_at is None
    assert sess.deferred_ai_reply_due_at is None
    assert sess.followup_alert_at is None
    assert sess.followup_alert_active is False
    assert normalize_to_utc(sess.voice_guard_until) == normalize_to_utc(
        now + timedelta(minutes=70)
    )
    assert normalize_to_utc(sess.booking_end_alarm_at) == normalize_to_utc(
        now + timedelta(minutes=65)
    )

    # Outbox + BookingEvent emitted
    outbox = (
        db_session.query(OutboxEvent)
        .filter(
            OutboxEvent.tenant_id == env["tenant"].id,
            OutboxEvent.type == "booking.lifecycle_corrected",
        )
        .all()
    )
    assert len(outbox) == 2

    # 4. Terminal booking retrospective correction NEVER auto-reopens or re-arms closed session (T-15, T-16)
    booking.status = BookingStatus.COMPLETED
    sess.status = "closed"
    sess.closed_at = now + timedelta(minutes=75)
    sess.booking_end_alarm_at = None
    db_session.commit()

    record_lifecycle_correction(
        db_session,
        tenant_id=env["tenant"].id,
        booking_id=booking.id,
        field_name="actual_end_time",
        corrected_value=now + timedelta(minutes=68),
        reason="Retrospective end time fix",
        idempotency_key="corr-end-retro",
        actor_user_id=env["owner"].id,
        now=now + timedelta(minutes=120),
    )
    db_session.commit()
    db_session.refresh(booking)
    db_session.refresh(sess)
    assert booking.status == BookingStatus.COMPLETED
    assert sess.status == "closed"
    assert sess.booking_end_alarm_at is None


def test_arrival_service_suppresses_stale_alerts_when_started_or_ended(db_session):
    """T-44, T-45, R-07: arrival_service suppresses wait/followup/end-warning/repeat alerts."""
    env = _seed_phase6_env(db_session, subdomain="p6-arr-sup")
    booking: Booking = env["booking"]
    now: datetime = env["now"]

    booking.actual_start_time = now + timedelta(minutes=5)
    sess = SmsArrivalSession(
        booking_id=booking.id,
        conversation_id=env["conversation"].id,
        token="tok-p6-sup",
        status="arrived",
        arrived_at=now,
        deferred_wait_msg_due_at=now + timedelta(seconds=10),
        followup_alert_at=now + timedelta(seconds=10),
        booking_end_alarm_at=now + timedelta(seconds=10),
    )
    db_session.add(sess)
    db_session.commit()

    # Repeated arrival alerts must skip bookings with actual_start_time
    repeat_count = process_repeated_arrival_alerts(
        db_session,
        now=now + timedelta(minutes=5),
        tenant_id=env["tenant"].id,
    )
    assert repeat_count == 0

    # Now mark actual_end_time in the past and run lifecycle tick
    booking.actual_end_time = now + timedelta(minutes=15)
    db_session.commit()

    with patch("app.services.sms.arrival_service.arrival_event_broker.publish_tenant_event") as pub_mock:
        stats = asyncio.run(
            process_arrival_lifecycle_tick(
                db_session,
                now=now + timedelta(minutes=20),
                tenant_id=env["tenant"].id,
            )
        )
    db_session.refresh(sess)
    assert stats["busy_wait_sent"] == 0
    assert stats["followup_alerts"] == 0
    assert stats["end_warnings"] == 0
    assert sess.deferred_wait_msg_due_at is None
    assert sess.followup_alert_at is None
    assert sess.booking_end_alarm_at is None
    pub_mock.assert_not_called()


def test_scheduled_actions_lifecycle_preconditions_and_authority(db_session):
    """T-23: policy window, restricted preconditions, authority gate, skip on invalidated state."""
    env = _seed_phase6_env(db_session, subdomain="p6-sched")
    booking: Booking = env["booking"]
    now: datetime = env["now"]

    # Policy window bounds (default 30s .. 7d)
    with pytest.raises(DisruptionValidationError):
        create_scheduled_action(
            db_session,
            tenant_id=env["tenant"].id,
            action_type="remind_operator",
            due_at=now + timedelta(seconds=5),
            idempotency_key="sa-too-soon",
            booking_id=booking.id,
            created_by_user_id=env["owner"].id,
            actor_role="owner",
            now=now,
        )

    # Unknown precondition key rejected (extra="forbid")
    with pytest.raises(DisruptionValidationError):
        create_scheduled_action(
            db_session,
            tenant_id=env["tenant"].id,
            action_type="remind_operator",
            due_at=now + timedelta(minutes=5),
            idempotency_key="sa-bad-pre",
            booking_id=booking.id,
            preconditions={"arbitrary_script": "rm -rf /"},
            created_by_user_id=env["owner"].id,
            actor_role="owner",
            now=now,
        )

    # cancel_booking blocked without allow_no_show_auto_cancel or owner/admin/manager role
    with pytest.raises(DisruptionAuthorityError):
        create_scheduled_action(
            db_session,
            tenant_id=env["tenant"].id,
            action_type="cancel_booking",
            due_at=now + timedelta(minutes=10),
            idempotency_key="sa-cancel-denied",
            booking_id=booking.id,
            created_by_user_id=env["staff"].id,
            actor_role="staff",
            now=now,
        )

    # Create cancel_booking with owner authority & require_not_arrived precondition
    cancel_action = create_scheduled_action(
        db_session,
        tenant_id=env["tenant"].id,
        action_type="cancel_booking",
        due_at=now + timedelta(minutes=10),
        idempotency_key="sa-cancel-ok",
        booking_id=booking.id,
        preconditions={
            "require_not_arrived": True,
            "require_booking_version_match": True,
        },
        created_by_user_id=env["owner"].id,
        actor_role="owner",
        now=now,
    )
    # Create remind_operator and send_booking_message actions
    remind_action = create_scheduled_action(
        db_session,
        tenant_id=env["tenant"].id,
        action_type="remind_operator",
        due_at=now + timedelta(minutes=10),
        idempotency_key="sa-remind-1",
        booking_id=booking.id,
        payload={"message": "Check on client"},
        created_by_user_id=env["owner"].id,
        actor_role="owner",
        now=now,
    )
    sms_action = create_scheduled_action(
        db_session,
        tenant_id=env["tenant"].id,
        action_type="send_booking_message",
        due_at=now + timedelta(minutes=10),
        idempotency_key="sa-sms-1",
        booking_id=booking.id,
        payload={"body": "Checking in on your appointment."},
        created_by_user_id=env["owner"].id,
        actor_role="owner",
        now=now,
    )
    db_session.commit()

    # Client arrives before due_at -> cancel_action must transition to 'skipped'
    booking.actual_arrival_time = now + timedelta(minutes=6)
    db_session.commit()

    with patch(
        "app.services.booking.scheduled_action_service.arrival_event_broker.publish_tenant_event"
    ) as sse_mock:
        stats = process_due_scheduled_actions(
            db_session,
            now=now + timedelta(minutes=11),
            worker_id="test-worker-1",
            tenant_id=env["tenant"].id,
        )

    db_session.refresh(cancel_action)
    db_session.refresh(remind_action)
    db_session.refresh(sms_action)
    db_session.refresh(booking)

    assert stats["skipped"] == 1
    assert stats["executed"] == 2
    assert cancel_action.status == "skipped"
    assert cancel_action.skip_or_error_reason == "client_already_arrived"
    assert booking.status == BookingStatus.CONFIRMED
    assert remind_action.status == "executed"
    assert sms_action.status == "executed"
    sse_mock.assert_called_once()
    assert db_session.query(SmsMessage).filter(SmsMessage.tenant_id == env["tenant"].id).count() == 1
    assert db_session.query(SmsOutboundJob).count() == 1


def test_scheduled_action_stale_worker_fence(db_session):
    """T-37: stale worker whose lease_token was stolen is fenced before commit and SSE."""
    env = _seed_phase6_env(db_session, subdomain="p6-fence")
    booking: Booking = env["booking"]
    now: datetime = env["now"]

    action = create_scheduled_action(
        db_session,
        tenant_id=env["tenant"].id,
        action_type="remind_operator",
        due_at=now + timedelta(minutes=5),
        idempotency_key="sa-fence-1",
        booking_id=booking.id,
        payload={"message": "Should be fenced"},
        created_by_user_id=env["owner"].id,
        actor_role="owner",
        now=now,
    )
    db_session.commit()

    # Simulate another worker stealing the lease right before the stale worker's fence check
    orig_create_outbox = __import__(
        "app.services.booking.scheduled_action_service",
        fromlist=["create_outbox_event"],
    ).create_outbox_event

    def _steal_lease_side_effect(db, *args, **kwargs):
        orig_create_outbox(db, *args, **kwargs)
        # Simulate external worker overwriting lease_token in DB
        db.query(OperatorScheduledAction).filter(
            OperatorScheduledAction.id == action.id
        ).update({"lease_token": "stolen-by-worker-2"}, synchronize_session=False)

    with patch(
        "app.services.booking.scheduled_action_service.create_outbox_event",
        side_effect=_steal_lease_side_effect,
    ), patch(
        "app.services.booking.scheduled_action_service.arrival_event_broker.publish_tenant_event"
    ) as sse_mock:
        stats = process_due_scheduled_actions(
            db_session,
            now=now + timedelta(minutes=6),
            worker_id="stale-worker-1",
            tenant_id=env["tenant"].id,
        )

    db_session.refresh(action)
    assert stats["fenced"] == 1
    assert stats["executed"] == 0
    assert action.status == "processing"
    sse_mock.assert_not_called()
    # OutboxEvent from rolled-back attempt must not be persisted
    assert (
        db_session.query(OutboxEvent)
        .filter(
            OutboxEvent.tenant_id == env["tenant"].id,
            OutboxEvent.type == "operations.operator_reminder",
        )
        .count()
        == 0
    )


def test_phase6_rest_endpoints(client, db_session):
    """Verify Phase 6 REST endpoints: lifecycle-corrections & scheduled-actions CRUD."""
    env = _seed_phase6_env(db_session, subdomain="p6-api")
    headers = _auth_headers(env["tenant"], env["owner"])
    booking: Booking = env["booking"]
    now: datetime = env["now"]

    # 1. POST lifecycle-corrections -> 201
    resp = client.post(
        f"/api/admin/booking-operations/bookings/{booking.id}/lifecycle-corrections",
        headers=headers,
        json={
            "field_name": "actual_arrival_time",
            "corrected_value": (now + timedelta(minutes=3)).isoformat(),
            "reason": "Checked in via front desk",
            "idempotency_key": "api-corr-1",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["field_name"] == "actual_arrival_time"
    assert body["booking_id"] == booking.id

    # 2. POST scheduled-actions -> 201
    future_due = datetime.now(timezone.utc) + timedelta(minutes=15)
    sa_resp = client.post(
        "/api/admin/booking-operations/scheduled-actions",
        headers=headers,
        json={
            "action_type": "remind_operator",
            "due_at": future_due.isoformat(),
            "booking_id": booking.id,
            "payload": {"message": "Follow up"},
            "idempotency_key": "api-sa-1",
        },
    )
    assert sa_resp.status_code == 201, sa_resp.text
    sa_id = sa_resp.json()["id"]

    # 3. GET scheduled-actions -> 200
    list_resp = client.get(
        "/api/admin/booking-operations/scheduled-actions",
        headers=headers,
        params={"booking_id": booking.id},
    )
    assert list_resp.status_code == 200, list_resp.text
    assert list_resp.json()["total"] == 1

    # 4. DELETE scheduled-actions/{id} -> 200 cancelled
    del_resp = client.delete(
        f"/api/admin/booking-operations/scheduled-actions/{sa_id}",
        headers=headers,
    )
    assert del_resp.status_code == 200, del_resp.text
    assert del_resp.json()["status"] == "cancelled"

    # Re-deleting cancelled action -> 409 conflict
    del_again = client.delete(
        f"/api/admin/booking-operations/scheduled-actions/{sa_id}",
        headers=headers,
    )
    assert del_again.status_code == 409

    # Non-manager staff role -> 403
    staff_headers = _auth_headers(env["tenant"], env["staff"])
    forbidden = client.get(
        "/api/admin/booking-operations/scheduled-actions",
        headers=staff_headers,
    )
    assert forbidden.status_code == 403
