"""Tests for BookingCommandService, PD-01/PD-03 lifecycle policies, and flush-only guarantees."""

from datetime import datetime, timedelta, timezone
import json
import pytest
from sqlalchemy.orm import Session

from app.core.state_machine import BookingStatus
from app.models import (
    Booking,
    BookingResourceAllocation,
    BookingSlotAllocation,
    Client,
    Provider,
    Resource,
    Service,
    ServiceResourceRequirement,
    Tenant,
)
from app.models.appointment_workflow import AppointmentWorkflowCase
from app.models.outbox import BookingEvent, BookingEventType, OutboxEvent
from app.models.short_link import ShortLink
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.services.booking import (
    BookingCommandService,
    BookingPermissionError,
    BookingStateTransitionError,
    BookingVersionConflictError,
    audit_and_repair_slot_allocations,
)


@pytest.fixture
def command_setup(db_session: Session):
    """Set up isolated tenant, client, provider, service, and resource for BookingCommandService tests."""
    tenant = Tenant(name="Command Test Tenant", subdomain="cmd-test-tenant")
    db_session.add(tenant)
    db_session.flush()

    client_obj = Client(
        name="Command Client",
        email="cmd-client@example.com",
        phone="+15550001111",
        tenant_id=tenant.id,
    )
    provider = Provider(
        name="Command Provider",
        tenant_id=tenant.id,
        active=True,
        ignore_company_hours=True,
    )
    other_provider = Provider(
        name="Other Provider",
        tenant_id=tenant.id,
        active=True,
        ignore_company_hours=True,
    )
    service = Service(
        name="Command Service",
        duration=30,
        price=100.0,
        tenant_id=tenant.id,
        active=True,
        buffer_before=0,
        buffer_after=0,
    )
    resource = Resource(
        tenant_id=tenant.id,
        name="Treatment Room 1",
        type="room",
        capacity=1,
        active=True,
    )
    db_session.add_all([client_obj, provider, other_provider, service, resource])
    db_session.flush()

    req = ServiceResourceRequirement(
        service_id=service.id,
        resource_type="room",
        quantity=1,
    )
    db_session.add(req)
    db_session.commit()

    return {
        "tenant": tenant,
        "client": client_obj,
        "provider": provider,
        "other_provider": other_provider,
        "service": service,
        "resource": resource,
    }


def _slot_base(days_ahead: int = 10, hour: int = 10) -> datetime:
    return (datetime.now(timezone.utc) + timedelta(days=days_ahead)).replace(
        hour=hour, minute=0, second=0, microsecond=0
    )


def test_create_booking_is_flush_only_and_allocates(command_setup, db_session: Session):
    """create_booking allocates slots/resources, emits events, and stays flush-only."""
    t = command_setup["tenant"]
    c = command_setup["client"]
    p = command_setup["provider"]
    s = command_setup["service"]

    start_dt = _slot_base(10, 10)
    end_dt = start_dt + timedelta(minutes=30)

    booking = BookingCommandService.create_booking(
        db_session,
        tenant_id=t.id,
        client_id=c.id,
        provider_id=p.id,
        service_id=s.id,
        start_time=start_dt,
        end_time=end_dt,
        status=BookingStatus.CONFIRMED,
    )
    assert booking.id is not None
    assert booking.version == 1

    slots = db_session.query(BookingSlotAllocation).filter(BookingSlotAllocation.booking_id == booking.id).all()
    assert len(slots) == 2

    res_allocs = db_session.query(BookingResourceAllocation).filter(BookingResourceAllocation.booking_id == booking.id).all()
    assert len(res_allocs) == 1

    b_events = db_session.query(BookingEvent).filter(BookingEvent.booking_id == booking.id).all()
    assert len(b_events) == 1
    assert b_events[0].type == BookingEventType.CREATED

    outbox = db_session.query(OutboxEvent).filter(OutboxEvent.tenant_id == t.id, OutboxEvent.type == "booking.created").all()
    assert len(outbox) == 1

    # Verify flush-only: rolling back removes the uncommitted booking
    booking_id = booking.id
    db_session.rollback()
    assert db_session.query(Booking).filter(Booking.id == booking_id).first() is None


def test_pd03_no_show_releases_slots_and_completed_retains_slots(command_setup, db_session: Session):
    """PD-03: NO_SHOW releases slots & resources; COMPLETED retains slots & releases resources."""
    t = command_setup["tenant"]
    c = command_setup["client"]
    p = command_setup["provider"]
    s = command_setup["service"]

    start_1 = _slot_base(11, 10)
    b1 = BookingCommandService.create_booking(
        db_session,
        tenant_id=t.id,
        client_id=c.id,
        provider_id=p.id,
        service_id=s.id,
        start_time=start_1,
        end_time=start_1 + timedelta(minutes=30),
        status=BookingStatus.CONFIRMED,
    )
    start_2 = _slot_base(12, 12)
    b2 = BookingCommandService.create_booking(
        db_session,
        tenant_id=t.id,
        client_id=c.id,
        provider_id=p.id,
        service_id=s.id,
        start_time=start_2,
        end_time=start_2 + timedelta(minutes=30),
        status=BookingStatus.CONFIRMED,
    )
    db_session.commit()

    # Transition b1 -> NO_SHOW
    b1 = BookingCommandService.transition_status(
        db_session,
        tenant_id=t.id,
        booking_id=b1.id,
        target_status=BookingStatus.NO_SHOW,
        expected_version=1,
    )
    db_session.commit()

    assert b1.no_show_at is not None
    assert b1.version == 2
    assert db_session.query(BookingSlotAllocation).filter(BookingSlotAllocation.booking_id == b1.id).count() == 0
    assert db_session.query(BookingResourceAllocation).filter(BookingResourceAllocation.booking_id == b1.id).count() == 0

    # Transition b2 -> IN_PROGRESS -> COMPLETED
    b2 = BookingCommandService.transition_status(
        db_session,
        tenant_id=t.id,
        booking_id=b2.id,
        target_status=BookingStatus.IN_PROGRESS,
        expected_version=1,
    )
    assert b2.actual_start_time is not None
    assert b2.version == 2

    b2 = BookingCommandService.transition_status(
        db_session,
        tenant_id=t.id,
        booking_id=b2.id,
        target_status=BookingStatus.COMPLETED,
        expected_version=2,
    )
    db_session.commit()

    assert b2.completed_at is not None
    assert b2.actual_end_time is not None
    assert b2.version == 3
    # PD-03: COMPLETED retains BookingSlotAllocation, releases BookingResourceAllocation
    assert db_session.query(BookingSlotAllocation).filter(BookingSlotAllocation.booking_id == b2.id).count() == 2
    assert db_session.query(BookingResourceAllocation).filter(BookingResourceAllocation.booking_id == b2.id).count() == 0

    # Audit & repair should exclude NO_SHOW (b1) and keep b1 at 0 allocations
    audit = audit_and_repair_slot_allocations(db_session, dry_run=False)
    assert audit.is_valid is True
    assert db_session.query(BookingSlotAllocation).filter(BookingSlotAllocation.booking_id == b1.id).count() == 0


def test_pd01_admin_reopen_and_state_machine_enforcement(command_setup, db_session: Session):
    """PD-01: Enforce is_valid_transition by default; allow audited allow_admin_reopen from CANCELLED/NO_SHOW."""
    t = command_setup["tenant"]
    c = command_setup["client"]
    p = command_setup["provider"]
    s = command_setup["service"]

    start_dt = _slot_base(12, 14)
    booking = BookingCommandService.create_booking(
        db_session,
        tenant_id=t.id,
        client_id=c.id,
        provider_id=p.id,
        service_id=s.id,
        start_time=start_dt,
        end_time=start_dt + timedelta(minutes=30),
        status=BookingStatus.CONFIRMED,
    )
    db_session.commit()

    booking = BookingCommandService.transition_status(
        db_session,
        tenant_id=t.id,
        booking_id=booking.id,
        target_status=BookingStatus.CANCELLED,
    )
    db_session.commit()
    assert booking.cancelled_at is not None
    assert db_session.query(BookingSlotAllocation).filter(BookingSlotAllocation.booking_id == booking.id).count() == 0

    # Default transition from CANCELLED -> CONFIRMED must fail
    with pytest.raises(BookingStateTransitionError):
        BookingCommandService.transition_status(
            db_session,
            tenant_id=t.id,
            booking_id=booking.id,
            target_status=BookingStatus.CONFIRMED,
        )

    # Audited admin reopen succeeds and re-allocates slots & resources
    reopened = BookingCommandService.transition_status(
        db_session,
        tenant_id=t.id,
        booking_id=booking.id,
        target_status=BookingStatus.CONFIRMED,
        allow_admin_reopen=True,
        reason="Client called to reinstate",
        actor_user_id=99,
    )
    db_session.commit()

    assert reopened.status == BookingStatus.CONFIRMED
    assert db_session.query(BookingSlotAllocation).filter(BookingSlotAllocation.booking_id == reopened.id).count() == 2
    assert db_session.query(BookingResourceAllocation).filter(BookingResourceAllocation.booking_id == reopened.id).count() == 1

    last_event = (
        db_session.query(BookingEvent)
        .filter(BookingEvent.booking_id == reopened.id)
        .order_by(BookingEvent.id.desc())
        .first()
    )
    assert last_event is not None
    data = json.loads(last_event.data)
    assert data["admin_reopen"] is True
    assert data["reason"] == "Client called to reinstate"


def test_version_conflict_and_provider_scope_isolation(command_setup, db_session: Session):
    """expected_version mismatch raises 409 BookingVersionConflictError; wrong scoped_provider_id raises 403."""
    t = command_setup["tenant"]
    c = command_setup["client"]
    p = command_setup["provider"]
    other_p = command_setup["other_provider"]
    s = command_setup["service"]

    start_dt = _slot_base(13, 9)
    booking = BookingCommandService.create_booking(
        db_session,
        tenant_id=t.id,
        client_id=c.id,
        provider_id=p.id,
        service_id=s.id,
        start_time=start_dt,
        end_time=start_dt + timedelta(minutes=30),
        status=BookingStatus.CONFIRMED,
    )
    db_session.commit()

    with pytest.raises(BookingVersionConflictError):
        BookingCommandService.update_booking_details(
            db_session,
            tenant_id=t.id,
            booking_id=booking.id,
            updates={"notes": "stale write"},
            expected_version=99,
        )

    with pytest.raises(BookingPermissionError):
        BookingCommandService.transition_status(
            db_session,
            tenant_id=t.id,
            booking_id=booking.id,
            target_status=BookingStatus.CANCELLED,
            scoped_provider_id=other_p.id,
        )


def test_reschedule_and_terminal_reconcile_workflow_and_arrival_session(command_setup, db_session: Session):
    """Reschedule resets arrival/workflow timers; terminal transition closes arrival session & revokes ShortLink."""
    t = command_setup["tenant"]
    c = command_setup["client"]
    p = command_setup["provider"]
    s = command_setup["service"]

    start_dt = _slot_base(14, 11)
    end_dt = start_dt + timedelta(minutes=30)
    booking = BookingCommandService.create_booking(
        db_session,
        tenant_id=t.id,
        client_id=c.id,
        provider_id=p.id,
        service_id=s.id,
        start_time=start_dt,
        end_time=end_dt,
        status=BookingStatus.CONFIRMED,
    )
    db_session.flush()

    sms_acct = SmsAccount(
        tenant_id=t.id,
        provider_id=p.id,
        transport_type="simulator",
        display_name="Test SMS",
        sender_address="+15550009999",
        is_enabled=True,
    )
    db_session.add(sms_acct)
    db_session.flush()

    conv = SmsConversation(
        tenant_id=t.id,
        client_id=c.id,
        provider_id=p.id,
        sms_account_id=sms_acct.id,
        customer_address=c.phone,
    )
    db_session.add(conv)
    db_session.flush()

    arrival = SmsArrivalSession(
        booking_id=booking.id,
        conversation_id=conv.id,
        status="invited",
        expires_at=end_dt + timedelta(hours=1),
        followup_alert_active=True,
    )
    db_session.add(arrival)
    db_session.flush()

    link = ShortLink(
        tenant_id=t.id,
        code="abc123xy",
        kind="arrival",
        arrival_session_id=arrival.id,
    )
    case = AppointmentWorkflowCase(
        tenant_id=t.id,
        booking_id=booking.id,
        provider_id=p.id,
        client_id=c.id,
        conversation_id=conv.id,
        state="awaiting_client_reply",
        requires_user_attention=True,
        reported_eta_minutes=10,
    )
    db_session.add_all([link, case])
    db_session.commit()

    # Reschedule forward by 2 hours
    new_start = start_dt + timedelta(hours=2)
    new_end = end_dt + timedelta(hours=2)
    BookingCommandService.reschedule_booking(
        db_session,
        tenant_id=t.id,
        booking_id=booking.id,
        new_start=new_start,
        new_end=new_end,
        expected_version=1,
    )
    db_session.commit()

    db_session.refresh(arrival)
    db_session.refresh(case)
    assert arrival.followup_alert_active is False
    assert case.state == "monitoring"
    assert case.requires_user_attention is False
    assert case.reported_eta_minutes is None

    # Cancel booking -> closes arrival session, revokes ShortLink, resolves workflow case
    BookingCommandService.transition_status(
        db_session,
        tenant_id=t.id,
        booking_id=booking.id,
        target_status=BookingStatus.CANCELLED,
        expected_version=2,
    )
    db_session.commit()

    db_session.refresh(arrival)
    db_session.refresh(link)
    db_session.refresh(case)
    assert arrival.status == "closed"
    assert arrival.closed_at is not None
    assert link.revoked_at is not None
    assert case.state == "resolved"
    assert case.resolved_at is not None
