"""FK-Safe Sandbox Tenant Reset for the Lifecycle Simulation Harness.

Deletes ALL 43 mutable lifecycle tables for an ``is_sandbox=True`` tenant in
strict foreign-key dependency order (safe under PostgreSQL and SQLite with
``PRAGMA foreign_keys=ON``), while preserving ``simulation_checkpoints``,
admin ``DeviceToken`` rows (``client_id IS NULL``), and all cloned static
configuration (providers, workdays, services, add-ons, operational settings,
prompt profiles, curated memories, style examples, reminder rules, notification
templates, simulator SMS accounts, and entitlement grants).
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import List, Optional

from sqlalchemy.orm import Session

from ...core.clock import set_cached_sandbox_clock
from ...models import (
    AdditionalFieldResponse,
    AppointmentAssistantMessage,
    AppointmentWorkflowCase,
    AppointmentWorkflowEvent,
    Booking,
    BookingEvent,
    BookingResourceAllocation,
    BookingSeries,
    BookingSlotAllocation,
    BulkSmsRecipient,
    Client,
    ClientDispute,
    DeviceToken,
    GdprConsent,
    GoogleCalendarEventLink,
    Invoice,
    InvoiceLine,
    ManagementReviewRequest,
    Notification,
    NotificationLog,
    NotificationPreference,
    OutboxEvent,
    Payment,
    ReservedTime,
    ShortLink,
    SimulationActor,
    SimulationEvent,
    SimulationSession,
    SmsAccount,
    SmsAiJob,
    SmsArrivalCallSession,
    SmsArrivalCallSignal,
    SmsArrivalMessage,
    SmsArrivalSession,
    SmsBookingProposal,
    SmsConversation,
    SmsConversationEvent,
    SmsDeliveryReceipt,
    SmsInboundReceipt,
    SmsMessage,
    SmsNote,
    SmsOutboundJob,
    Tenant,
    Tip,
    WaitlistEntry,
    WebhookDelivery,
)
from ...models.simulation import DEFAULT_BEHAVIOR_WEIGHTS, SimulationRepairIncident
from ..sms.transports.fake import FakeTransportAdapter
from .sandbox_cloner import compute_next_business_day_0900_utc

logger = logging.getLogger(__name__)


class SandboxResetConflictError(RuntimeError):
    """Raised when a reset is requested while an active simulation tick lease is held."""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _ids(rows) -> List[int]:
    return [row[0] for row in rows if row and row[0] is not None]


def clear_mutable_sandbox_tables(db: Session, tenant_id: int) -> None:
    """Delete all 43 mutable lifecycle tables for ``tenant_id`` in strict FK order.

    Shared by both ``reset_sandbox_tenant()`` and ``rewind_to_checkpoint()``.
    Preserves ``simulation_checkpoints``, admin ``DeviceToken`` rows
    (``client_id IS NULL``), and all static cloned fixtures.
    """
    # Collect parent IDs for tables that do not carry a tenant_id column
    booking_ids = _ids(db.query(Booking.id).filter(Booking.tenant_id == tenant_id).all())
    client_ids = _ids(db.query(Client.id).filter(Client.tenant_id == tenant_id).all())
    sms_account_ids = _ids(
        db.query(SmsAccount.id).filter(SmsAccount.tenant_id == tenant_id).all()
    )
    conversation_ids = _ids(
        db.query(SmsConversation.id).filter(SmsConversation.tenant_id == tenant_id).all()
    )
    message_ids = _ids(
        db.query(SmsMessage.id).filter(SmsMessage.tenant_id == tenant_id).all()
    )
    arrival_ids: List[int] = []
    if booking_ids:
        arrival_ids.extend(
            _ids(
                db.query(SmsArrivalSession.id)
                .filter(SmsArrivalSession.booking_id.in_(booking_ids))
                .all()
            )
        )
    if conversation_ids:
        arrival_ids.extend(
            _ids(
                db.query(SmsArrivalSession.id)
                .filter(SmsArrivalSession.conversation_id.in_(conversation_ids))
                .all()
            )
        )
    arrival_ids = sorted(set(arrival_ids))

    # 1. Simulation telemetry & actors (child -> parent; preserves simulation_checkpoints
    # and simulation_repair_incidents by nulling trigger_event_id before deleting events)
    db.query(SimulationRepairIncident).filter(
        SimulationRepairIncident.tenant_id == tenant_id,
        SimulationRepairIncident.trigger_event_id.isnot(None),
    ).update(
        {SimulationRepairIncident.trigger_event_id: None},
        synchronize_session=False,
    )
    db.query(SimulationEvent).filter(SimulationEvent.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(SimulationActor).filter(SimulationActor.tenant_id == tenant_id).delete(
        synchronize_session=False
    )

    # 2. Appointment workflow tables
    db.query(AppointmentAssistantMessage).filter(
        AppointmentAssistantMessage.tenant_id == tenant_id
    ).delete(synchronize_session=False)
    db.query(AppointmentWorkflowEvent).filter(
        AppointmentWorkflowEvent.tenant_id == tenant_id
    ).delete(synchronize_session=False)
    db.query(AppointmentWorkflowCase).filter(
        AppointmentWorkflowCase.tenant_id == tenant_id
    ).delete(synchronize_session=False)

    # 3. Arrival & short-link tables
    db.query(ShortLink).filter(ShortLink.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsArrivalMessage).filter(SmsArrivalMessage.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsArrivalCallSignal).filter(SmsArrivalCallSignal.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsArrivalCallSession).filter(SmsArrivalCallSession.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    if arrival_ids:
        db.query(SmsArrivalSession).filter(SmsArrivalSession.id.in_(arrival_ids)).delete(
            synchronize_session=False
        )

    # 4. SMS proposals, jobs, receipts, notes, events, messages, conversations
    db.query(SmsBookingProposal).filter(SmsBookingProposal.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsAiJob).filter(SmsAiJob.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsOutboundJob).filter(SmsOutboundJob.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsConversationEvent).filter(SmsConversationEvent.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsNote).filter(SmsNote.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    if sms_account_ids:
        db.query(SmsInboundReceipt).filter(
            SmsInboundReceipt.sms_account_id.in_(sms_account_ids)
        ).delete(synchronize_session=False)
    if message_ids:
        db.query(SmsDeliveryReceipt).filter(
            SmsDeliveryReceipt.message_id.in_(message_ids)
        ).delete(synchronize_session=False)
    # Break self-referential parent_message_id FK before deleting sms_messages
    db.query(SmsMessage).filter(SmsMessage.tenant_id == tenant_id).update(
        {SmsMessage.parent_message_id: None}, synchronize_session=False
    )
    db.query(SmsMessage).filter(SmsMessage.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsConversation).filter(SmsConversation.tenant_id == tenant_id).delete(
        synchronize_session=False
    )

    # 5. Notification logs, notifications, webhook deliveries, outbox events
    if booking_ids:
        db.query(NotificationLog).filter(NotificationLog.booking_id.in_(booking_ids)).delete(
            synchronize_session=False
        )
    if client_ids:
        db.query(NotificationLog).filter(NotificationLog.client_id.in_(client_ids)).delete(
            synchronize_session=False
        )
    outbox_ids = _ids(
        db.query(OutboxEvent.id).filter(OutboxEvent.tenant_id == tenant_id).all()
    )
    if outbox_ids:
        db.query(NotificationLog).filter(
            NotificationLog.outbox_event_id.in_(outbox_ids)
        ).delete(synchronize_session=False)
    notif_ids = _ids(
        db.query(Notification.id).filter(Notification.tenant_id == tenant_id).all()
    )
    if notif_ids:
        db.query(NotificationLog).filter(
            NotificationLog.notification_id.in_(notif_ids)
        ).delete(synchronize_session=False)
    db.query(Notification).filter(Notification.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    # Delete WebhookDelivery BEFORE OutboxEvent (FK: webhook_deliveries.outbox_event_id -> outbox_events.id)
    db.query(WebhookDelivery).filter(WebhookDelivery.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(OutboxEvent).filter(OutboxEvent.tenant_id == tenant_id).delete(
        synchronize_session=False
    )

    # 6. Booking child tables & Bookings
    if booking_ids:
        db.query(AdditionalFieldResponse).filter(
            AdditionalFieldResponse.booking_id.in_(booking_ids)
        ).delete(synchronize_session=False)
        db.query(BookingEvent).filter(BookingEvent.booking_id.in_(booking_ids)).delete(
            synchronize_session=False
        )
        db.query(BookingResourceAllocation).filter(
            BookingResourceAllocation.booking_id.in_(booking_ids)
        ).delete(synchronize_session=False)
    db.query(BookingSlotAllocation).filter(
        BookingSlotAllocation.tenant_id == tenant_id
    ).delete(synchronize_session=False)
    db.query(GoogleCalendarEventLink).filter(
        GoogleCalendarEventLink.tenant_id == tenant_id
    ).delete(synchronize_session=False)
    db.query(ClientDispute).filter(ClientDispute.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(Payment).filter(Payment.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    # Delete InvoiceLine and Tip BEFORE Invoice (FK: invoice_lines.invoice_id, tips.invoice_id -> invoices.id)
    db.query(InvoiceLine).filter(InvoiceLine.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(Tip).filter(Tip.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(Invoice).filter(Invoice.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(Booking).filter(Booking.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(BookingSeries).filter(BookingSeries.tenant_id == tenant_id).delete(
        synchronize_session=False
    )

    # 7. Client child tables & Clients
    if client_ids:
        db.query(AdditionalFieldResponse).filter(
            AdditionalFieldResponse.client_id.in_(client_ids)
        ).delete(synchronize_session=False)
        db.query(NotificationPreference).filter(
            NotificationPreference.client_id.in_(client_ids)
        ).delete(synchronize_session=False)
    db.query(BulkSmsRecipient).filter(BulkSmsRecipient.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(DeviceToken).filter(
        DeviceToken.tenant_id == tenant_id, DeviceToken.client_id.isnot(None)
    ).delete(synchronize_session=False)
    db.query(GdprConsent).filter(GdprConsent.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(ManagementReviewRequest).filter(
        ManagementReviewRequest.tenant_id == tenant_id
    ).delete(synchronize_session=False)
    db.query(ReservedTime).filter(ReservedTime.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(WaitlistEntry).filter(WaitlistEntry.tenant_id == tenant_id).delete(
        synchronize_session=False
    )
    db.query(Client).filter(Client.tenant_id == tenant_id).delete(
        synchronize_session=False
    )


def reset_sandbox_tenant(
    db: Session,
    tenant_id: int,
    *,
    start_time: Optional[datetime] = None,
    commit: bool = True,
) -> SimulationSession:
    """Reset all 43 mutable lifecycle tables on a sandbox tenant in strict FK order.

    Preserves ``simulation_checkpoints`` across epochs while resetting replay
    state and ``last_checkpoint_virtual_at`` on ``SimulationSession``.

    Raises:
        ValueError: If the tenant does not exist.
        PermissionError: If ``tenant.is_sandbox`` is False.
        SandboxResetConflictError: If an unexpired tick lease is currently held.
    """
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        raise ValueError(f"Tenant {tenant_id} not found.")
    if not tenant.is_sandbox:
        raise PermissionError(
            f"Refusing to reset non-sandbox tenant '{tenant.subdomain}' (id={tenant.id})."
        )

    session = (
        db.query(SimulationSession).filter(SimulationSession.tenant_id == tenant_id).first()
    )
    now_wall = datetime.now(timezone.utc)
    if (
        session is not None
        and session.tick_locked_until is not None
        and _as_utc(session.tick_locked_until) > now_wall
    ):
        raise SandboxResetConflictError(
            "Cannot reset sandbox while a simulation tick is actively running."
        )

    clear_mutable_sandbox_tables(db, tenant_id)

    # Clear in-memory simulator sent_messages ring buffer
    FakeTransportAdapter.sent_messages.clear()

    # Reset SimulationSession clock, counters & Phase 2 replay/checkpoint pointers
    reset_vnow = (
        _as_utc(start_time)
        if start_time is not None
        else compute_next_business_day_0900_utc(tenant.timezone, db=db, tenant_id=tenant_id)
    )
    if session is None:
        session = SimulationSession(
            tenant_id=tenant_id,
            status="stopped",
            virtual_now=reset_vnow,
            speed_multiplier=15.0,
            spawn_interval_sim_minutes=45,
            max_concurrent_clients=8,
            behavior_weights_json=dict(DEFAULT_BEHAVIOR_WEIGHTS),
            next_spawn_at=reset_vnow,
            last_tick_at=None,
            tick_locked_until=None,
            tick_lease_token=None,
            last_error=None,
            total_ticks=0,
            total_clients_spawned=0,
            total_bookings_created=0,
            total_arrivals_completed=0,
            total_errors=0,
            run_epoch=1,
            replay_recorded_turns=False,
            replay_script_json=None,
            last_checkpoint_virtual_at=None,
            simulate_provider_actions=True,
        )
        db.add(session)
    else:
        session.status = "stopped"
        session.virtual_now = reset_vnow
        session.next_spawn_at = reset_vnow
        session.last_tick_at = None
        session.tick_locked_until = None
        session.tick_lease_token = None
        session.last_error = None
        session.total_ticks = 0
        session.total_clients_spawned = 0
        session.total_bookings_created = 0
        session.total_arrivals_completed = 0
        session.total_errors = 0
        session.run_epoch = int(session.run_epoch or 1) + 1
        session.replay_recorded_turns = False
        session.replay_script_json = None
        session.last_checkpoint_virtual_at = None
        # Reset closed-loop run state while preserving last_watcher_heartbeat_at & incidents
        session.autonomous_closed_loop = False
        session.closed_loop_started_at = None
        session.closed_loop_cycles_used = 0
        session.closed_loop_stop_reason = None

    if commit:
        db.commit()
        db.refresh(session)
    else:
        db.flush()

    set_cached_sandbox_clock(tenant_id, reset_vnow)
    logger.info(
        "Reset sandbox tenant_id=%s to virtual_now=%s (run_epoch=%s)",
        tenant_id,
        reset_vnow.isoformat(),
        session.run_epoch,
    )
    return session
