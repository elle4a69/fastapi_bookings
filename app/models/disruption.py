"""ORM models for Multi-Booking Disruption Engine & Versioned Operations Policy."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import relationship

from ..db.database import Base


class BookingOperationsPolicy(Base):
    """Versioned tenant-default or provider-override booking operations policy."""

    __tablename__ = "booking_operations_policies"
    __table_args__ = (
        Index(
            "uq_booking_ops_policy_tenant_default",
            "tenant_id",
            unique=True,
            sqlite_where=text("provider_id IS NULL"),
            postgresql_where=text("provider_id IS NULL"),
        ),
        Index(
            "uq_booking_ops_policy_tenant_provider",
            "tenant_id",
            "provider_id",
            unique=True,
            sqlite_where=text("provider_id IS NOT NULL"),
            postgresql_where=text("provider_id IS NOT NULL"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id = Column(
        Integer, ForeignKey("providers.id", ondelete="CASCADE"), nullable=True, index=True
    )
    policy_version = Column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    # Conservative stack defaults (all 21 policy knobs)
    autonomy_level = Column(
        String(32), nullable=False, default="observe", server_default=text("'observe'")
    )
    delay_intervention_threshold_minutes = Column(
        Integer, nullable=False, default=15, server_default=text("15")
    )
    delay_threshold_strict_gt = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    max_auto_pushback_minutes = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    max_affected_bookings = Column(
        Integer, nullable=False, default=3, server_default=text("3")
    )
    planning_horizon_scope = Column(
        String(32),
        nullable=False,
        default="local_day",
        server_default=text("'local_day'"),
    )
    require_explicit_client_consent = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    allow_no_show_auto_cancel = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    allow_shortened_service = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    allow_provider_reassignment = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    eta_cooldown_minutes = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    checkin_window_before_minutes = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    checkin_window_after_minutes = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    no_show_threshold_minutes = Column(
        Integer, nullable=False, default=25, server_default=text("25")
    )
    wait_initial_debounce_seconds = Column(
        Integer, nullable=False, default=60, server_default=text("60")
    )
    wait_followup_debounce_seconds = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    arrival_followup_minutes = Column(
        Integer, nullable=False, default=2, server_default=text("2")
    )
    service_end_warning_minutes = Column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    manual_takeover_minutes = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    scheduled_action_min_seconds = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    scheduled_action_max_days = Column(
        Integer, nullable=False, default=7, server_default=text("7")
    )

    updated_by_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )


class DisruptionCase(Base):
    """Active or historical multi-booking disruption case for a provider's local day."""

    __tablename__ = "disruption_cases"
    __table_args__ = (
        Index(
            "uq_disruption_cases_active_provider_day",
            "tenant_id",
            "provider_id",
            "target_local_date",
            unique=True,
            sqlite_where=text("state NOT IN ('resolved', 'closed')"),
            postgresql_where=text("state NOT IN ('resolved', 'closed')"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id = Column(
        Integer, ForeignKey("providers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    target_local_date = Column(Date, nullable=False, index=True)
    state = Column(
        String(32),
        nullable=False,
        default="open",
        server_default=text("'open'"),
        index=True,
    )
    trigger_source = Column(String(64), nullable=False)
    correlation_id = Column(String(128), nullable=True, index=True)
    policy_version = Column(
        Integer, nullable=False, default=1, server_default=text("1")
    )
    schedule_version_snapshot = Column(String(128), nullable=True)
    escalation_reason = Column(String(255), nullable=True)
    paused_at = Column(DateTime(timezone=True), nullable=True)
    paused_by_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    next_evaluation_at = Column(DateTime(timezone=True), nullable=True, index=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    participants = relationship(
        "DisruptionParticipant",
        back_populates="case",
        cascade="all, delete-orphan",
        order_by="DisruptionParticipant.id",
    )
    plans = relationship(
        "DisruptionPlan",
        back_populates="case",
        cascade="all, delete-orphan",
        order_by="DisruptionPlan.plan_version.desc()",
    )
    commitments = relationship(
        "ClientCommitment",
        back_populates="disruption_case",
        order_by="ClientCommitment.recorded_at.desc()",
    )


class DisruptionParticipant(Base):
    """Booking participating in a DisruptionCase with consent and snapshot state."""

    __tablename__ = "disruption_participants"
    __table_args__ = (
        UniqueConstraint(
            "case_id",
            "booking_id",
            name="uq_disruption_participants_case_booking",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(
        Integer,
        ForeignKey("disruption_cases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    booking_id = Column(
        Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    booking_version_snapshot = Column(Integer, nullable=False)
    role = Column(String(32), nullable=False)
    original_start_time = Column(DateTime(timezone=True), nullable=False)
    original_end_time = Column(DateTime(timezone=True), nullable=False)
    projected_start_time = Column(DateTime(timezone=True), nullable=False)
    projected_end_time = Column(DateTime(timezone=True), nullable=False)
    predicted_wait_minutes = Column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    proposed_start_time = Column(DateTime(timezone=True), nullable=True)
    proposed_end_time = Column(DateTime(timezone=True), nullable=True)
    consent_status = Column(
        String(32),
        nullable=False,
        default="not_requested",
        server_default=text("'not_requested'"),
    )
    consent_recorded_at = Column(DateTime(timezone=True), nullable=True)
    consent_evidence_ref = Column(String(255), nullable=True)

    case = relationship("DisruptionCase", back_populates="participants")


class DisruptionPlan(Base):
    """Versioned candidate or executed plan for a DisruptionCase."""

    __tablename__ = "disruption_plans"
    __table_args__ = (
        UniqueConstraint(
            "case_id",
            "plan_version",
            name="uq_disruption_plans_case_version",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(
        Integer,
        ForeignKey("disruption_cases.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    plan_version = Column(Integer, nullable=False)
    feasible = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    hard_constraint_violations_json = Column(JSON, nullable=False, default=list)
    score_tuple_json = Column(JSON, nullable=False, default=list)
    rationale = Column(Text, nullable=False, default="")
    steps_json = Column(JSON, nullable=False, default=list)
    status = Column(
        String(32),
        nullable=False,
        default="candidate",
        server_default=text("'candidate'"),
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    case = relationship("DisruptionCase", back_populates="plans")


class ClientCommitment(Base):
    """Durable ledger of client ETA requests, pushback offers, and responses."""

    __tablename__ = "client_commitments"
    __table_args__ = (
        Index(
            "ix_client_commitments_case_booking_status",
            "disruption_case_id",
            "booking_id",
            "status",
        ),
        Index(
            "ix_client_commitments_booking_type_recorded",
            "booking_id",
            "commitment_type",
            "recorded_at",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id = Column(
        Integer, ForeignKey("providers.id", ondelete="CASCADE"), nullable=False, index=True
    )
    client_id = Column(
        Integer, ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    booking_id = Column(
        Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    disruption_case_id = Column(
        Integer,
        ForeignKey("disruption_cases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    commitment_type = Column(String(32), nullable=False, index=True)
    proposed_value_json = Column(JSON, nullable=True)
    agreed_value_json = Column(JSON, nullable=True)
    status = Column(
        String(32),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
        index=True,
    )
    booking_version = Column(Integer, nullable=False)
    plan_version = Column(Integer, nullable=True)
    source_channel = Column(
        String(32),
        nullable=False,
        default="sms",
        server_default=text("'sms'"),
    )
    source_message_id = Column(
        Integer,
        ForeignKey("sms_messages.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    recorded_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )

    disruption_case = relationship("DisruptionCase", back_populates="commitments")


class BookingLifecycleCorrection(Base):
    """Durable audit log of operator/system corrections to booking lifecycle timestamps."""

    __tablename__ = "booking_lifecycle_corrections"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "idempotency_key",
            name="uq_lifecycle_correction_tenant_idempotency",
        ),
        Index(
            "ix_booking_lifecycle_corrections_booking_recorded",
            "booking_id",
            "recorded_at",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    booking_id = Column(
        Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    field_name = Column(String(32), nullable=False, index=True)
    previous_value = Column(DateTime(timezone=True), nullable=True)
    corrected_value = Column(DateTime(timezone=True), nullable=False)
    effective_at = Column(DateTime(timezone=True), nullable=False)
    recorded_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    actor_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    reason = Column(Text, nullable=False)
    idempotency_key = Column(String(128), nullable=False)


class OperatorScheduledAction(Base):
    """Durable scheduled action with lease-based worker claim and precondition checks."""

    __tablename__ = "operator_scheduled_actions"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "idempotency_key",
            name="uq_scheduled_action_tenant_idempotency",
        ),
        Index(
            "ix_operator_scheduled_actions_due_claim",
            "status",
            "due_at",
            "lease_expires_at",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider_id = Column(
        Integer, ForeignKey("providers.id", ondelete="SET NULL"), nullable=True, index=True
    )
    booking_id = Column(
        Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=True, index=True
    )
    disruption_case_id = Column(
        Integer,
        ForeignKey("disruption_cases.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    action_type = Column(String(32), nullable=False, index=True)
    due_at = Column(DateTime(timezone=True), nullable=False, index=True)
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    preconditions_json = Column(JSON, nullable=False, default=dict)
    payload_json = Column(JSON, nullable=False, default=dict)
    status = Column(
        String(32),
        nullable=False,
        default="pending",
        server_default=text("'pending'"),
        index=True,
    )
    expected_booking_version = Column(Integer, nullable=True)
    lease_owner = Column(String(128), nullable=True)
    lease_token = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    idempotency_key = Column(String(128), nullable=False)
    skip_or_error_reason = Column(Text, nullable=True)
    created_by_user_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        server_default=func.now(),
    )
    executed_at = Column(DateTime(timezone=True), nullable=True)
