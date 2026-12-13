"""Native Autonomous Appointment Monitoring & Late-Client Workflow models."""

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    text as sa_text,
)
from sqlalchemy.orm import relationship

from ..db.database import Base


class AppointmentWorkflowCase(Base):
    """Per-booking operational monitoring case for check-in, ETA, late nudges, and escalation."""

    __tablename__ = "appointment_workflow_cases"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "booking_id",
            name="uq_appointment_workflow_cases_tenant_booking",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    booking_id = Column(
        Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id = Column(
        Integer, ForeignKey("providers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    client_id = Column(
        Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    conversation_id = Column(
        Integer,
        ForeignKey("sms_conversations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    state = Column(
        String(32),
        nullable=False,
        default="monitoring",
        server_default=sa_text("'monitoring'"),
        index=True,
    )
    automation_paused = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa_text("false"),
    )
    check_in_prompt_sent_at = Column(DateTime(timezone=True), nullable=True)
    late_nudge_count = Column(
        Integer,
        nullable=False,
        default=0,
        server_default=sa_text("0"),
    )
    last_nudge_at = Column(DateTime(timezone=True), nullable=True)
    reported_eta_minutes = Column(Integer, nullable=True)
    reported_eta_at = Column(DateTime(timezone=True), nullable=True)
    expected_arrival_at = Column(DateTime(timezone=True), nullable=True)
    escalated_at = Column(DateTime(timezone=True), nullable=True)
    escalation_reason = Column(String(64), nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    resolution_reason = Column(String(64), nullable=True)
    next_check_at = Column(DateTime(timezone=True), nullable=True, index=True)
    monitored_start_time = Column(DateTime(timezone=True), nullable=True)
    proposed_start_time = Column(DateTime(timezone=True), nullable=True)
    proposed_end_time = Column(DateTime(timezone=True), nullable=True)
    offered_slots_json = Column(JSON, nullable=True)
    requires_user_attention = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa_text("false"),
        index=True,
    )
    user_alert_acked_at = Column(DateTime(timezone=True), nullable=True)
    lease_until = Column(DateTime(timezone=True), nullable=True, index=True)
    context_json = Column(JSON, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    # Relationships
    tenant = relationship("Tenant")
    booking = relationship("Booking")
    provider = relationship("Provider")
    client = relationship("Client")
    conversation = relationship("SmsConversation")
    events = relationship(
        "AppointmentWorkflowEvent",
        back_populates="workflow_case",
        cascade="all, delete-orphan",
        order_by="AppointmentWorkflowEvent.id.asc()",
    )

    def __repr__(self) -> str:
        return (
            f"<AppointmentWorkflowCase id={self.id} tenant_id={self.tenant_id} "
            f"booking_id={self.booking_id} state={self.state}>"
        )


class AppointmentWorkflowEvent(Base):
    """Idempotent, strictly PII-free audit event for an appointment workflow case."""

    __tablename__ = "appointment_workflow_events"
    __table_args__ = (
        UniqueConstraint(
            "case_id",
            "idempotency_key",
            name="uq_appointment_workflow_events_case_idempotency",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(
        Integer,
        ForeignKey("appointment_workflow_cases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    event_type = Column(String(64), nullable=False, index=True)
    actor_type = Column(String(32), nullable=False)
    actor_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    idempotency_key = Column(String(128), nullable=False)
    meta = Column(JSON, nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    workflow_case = relationship("AppointmentWorkflowCase", back_populates="events")

    def __repr__(self) -> str:
        return (
            f"<AppointmentWorkflowEvent id={self.id} case_id={self.case_id} "
            f"event_type={self.event_type}>"
        )


class AppointmentAssistantMessage(Base):
    """Persistent, phone-redacted operator chat & alert thread for the Late-Client Appointment Assistant."""

    __tablename__ = "appointment_assistant_messages"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id = Column(
        Integer, ForeignKey("providers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    case_id = Column(
        Integer,
        ForeignKey("appointment_workflow_cases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    booking_id = Column(
        Integer, ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True, index=True
    )
    sender = Column(String(32), nullable=False)  # "assistant" | "user" | "system"
    text = Column(Text, nullable=False)
    metadata_json = Column(JSON, nullable=True)
    requires_alert = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa_text("false"),
        index=True,
    )
    alert_acked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
        index=True,
    )

    tenant = relationship("Tenant")
    provider = relationship("Provider")
    workflow_case = relationship("AppointmentWorkflowCase")
    booking = relationship("Booking")

    def __repr__(self) -> str:
        return (
            f"<AppointmentAssistantMessage id={self.id} tenant_id={self.tenant_id} "
            f"case_id={self.case_id} sender={self.sender}>"
        )
