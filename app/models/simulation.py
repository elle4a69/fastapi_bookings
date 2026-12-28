"""ORM models for the Lifecycle Simulation Harness."""

from datetime import datetime, timezone

import sqlalchemy as sa
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
)
from sqlalchemy.orm import relationship

from ..db.database import Base


DEFAULT_BEHAVIOR_WEIGHTS: dict[str, int] = {
    "early": 15,
    "on_time": 35,
    "late": 15,
    "very_late": 10,
    "cancel": 10,
    "reschedule": 10,
    "inquiry_only": 5,
}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SimulationSession(Base):
    """Per-sandbox-tenant virtual clock, runner configuration, and atomic tick lease."""

    __tablename__ = "simulation_sessions"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )
    status = Column(
        String(20),
        nullable=False,
        default="stopped",
        server_default="stopped",
        index=True,
    )
    virtual_now = Column(DateTime(timezone=True), nullable=False)
    speed_multiplier = Column(Float, nullable=False, default=15.0, server_default="15.0")
    spawn_interval_sim_minutes = Column(Integer, nullable=False, default=45, server_default="45")
    max_concurrent_clients = Column(Integer, nullable=False, default=8, server_default="8")
    behavior_weights_json = Column(
        JSON,
        nullable=False,
        default=lambda: dict(DEFAULT_BEHAVIOR_WEIGHTS),
    )
    next_spawn_at = Column(DateTime(timezone=True), nullable=True)
    last_tick_at = Column(DateTime(timezone=True), nullable=True)
    tick_locked_until = Column(DateTime(timezone=True), nullable=True)
    tick_lease_token = Column(String(64), nullable=True)
    last_error = Column(Text, nullable=True)

    total_ticks = Column(Integer, nullable=False, default=0, server_default="0")
    total_clients_spawned = Column(Integer, nullable=False, default=0, server_default="0")
    total_bookings_created = Column(Integer, nullable=False, default=0, server_default="0")
    total_arrivals_completed = Column(Integer, nullable=False, default=0, server_default="0")
    total_errors = Column(Integer, nullable=False, default=0, server_default="0")

    # Phase 2 continuity columns (checkpoint/replay epoch & deterministic seed)
    run_epoch = Column(Integer, nullable=False, default=1, server_default="1")
    seed_value = Column(Integer, nullable=True)
    replay_recorded_turns = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    replay_script_json = Column(JSON, nullable=True)
    auto_checkpoint_interval_sim_minutes = Column(
        Integer,
        nullable=False,
        default=30,
        server_default="30",
    )
    max_checkpoints = Column(
        Integer,
        nullable=False,
        default=20,
        server_default="20",
    )
    last_checkpoint_virtual_at = Column(DateTime(timezone=True), nullable=True)

    # Phase 3 autonomous closed-loop repair controls & watcher heartbeat
    autonomous_closed_loop = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.false(),
    )
    closed_loop_max_minutes = Column(
        Integer,
        nullable=False,
        default=60,
        server_default="60",
    )
    closed_loop_max_cycles = Column(
        Integer,
        nullable=False,
        default=5,
        server_default="5",
    )
    closed_loop_started_at = Column(DateTime(timezone=True), nullable=True)
    closed_loop_cycles_used = Column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
    )
    closed_loop_stop_reason = Column(String(120), nullable=True)
    last_watcher_heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    simulate_provider_actions = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.true(),
    )

    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    tenant = relationship("Tenant", backref="simulation_session")
    actors = relationship(
        "SimulationActor",
        back_populates="session",
        cascade="all, delete-orphan",
    )
    events = relationship(
        "SimulationEvent",
        back_populates="session",
        cascade="all, delete-orphan",
    )
    checkpoints = relationship(
        "SimulationCheckpoint",
        back_populates="session",
        cascade="all, delete-orphan",
    )
    repair_incidents = relationship(
        "SimulationRepairIncident",
        back_populates="session",
        cascade="all, delete-orphan",
    )

    def __repr__(self) -> str:
        return (
            f"<SimulationSession id={self.id} tenant_id={self.tenant_id} "
            f"status={self.status} virtual_now={self.virtual_now}>"
        )


class SimulationActor(Base):
    """Synthetic customer driving a live end-to-end SMS/booking/arrival lifecycle."""

    __tablename__ = "simulation_actors"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    session_id = Column(
        Integer,
        ForeignKey("simulation_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    persona_key = Column(String(64), nullable=False)
    display_name = Column(String(120), nullable=False)
    phone = Column(String(32), nullable=False, index=True)
    behavior_profile = Column(String(32), nullable=False)
    stage = Column(
        String(32),
        nullable=False,
        default="inquiring",
        server_default="inquiring",
        index=True,
    )
    conversation_id = Column(
        Integer,
        ForeignKey("sms_conversations.id", ondelete="SET NULL"),
        nullable=True,
    )
    booking_id = Column(
        Integer,
        ForeignKey("bookings.id", ondelete="SET NULL"),
        nullable=True,
    )
    arrival_session_id = Column(
        Integer,
        ForeignKey("sms_arrival_sessions.id", ondelete="SET NULL"),
        nullable=True,
    )
    next_action_at = Column(DateTime(timezone=True), nullable=True, index=True)
    turn_count = Column(Integer, nullable=False, default=0, server_default="0")
    max_turns = Column(Integer, nullable=False, default=10, server_default="10")
    last_processed_outbound_msg_id = Column(Integer, nullable=True)
    metadata_json = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    session = relationship("SimulationSession", back_populates="actors")

    def __repr__(self) -> str:
        return (
            f"<SimulationActor id={self.id} tenant_id={self.tenant_id} "
            f"persona={self.persona_key} stage={self.stage}>"
        )


class SimulationEvent(Base):
    """Structured audit/telemetry event emitted during sandbox simulation ticks."""

    __tablename__ = "simulation_events"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    session_id = Column(
        Integer,
        ForeignKey("simulation_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    actor_id = Column(
        Integer,
        ForeignKey("simulation_actors.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    virtual_at = Column(DateTime(timezone=True), nullable=False, index=True)
    wall_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    level = Column(
        String(16),
        nullable=False,
        default="info",
        server_default="info",
        index=True,
    )
    category = Column(String(32), nullable=False, index=True)
    summary = Column(String(500), nullable=False)
    details_json = Column(JSON, nullable=True)

    session = relationship("SimulationSession", back_populates="events")

    def __repr__(self) -> str:
        return (
            f"<SimulationEvent id={self.id} tenant_id={self.tenant_id} "
            f"level={self.level} category={self.category}>"
        )


class SimulationCheckpoint(Base):
    """Point-in-time compressed snapshot of a sandbox tenant's mutable lifecycle state."""

    __tablename__ = "simulation_checkpoints"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    session_id = Column(
        Integer,
        ForeignKey("simulation_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    label = Column(String(160), nullable=False)
    kind = Column(
        String(24),
        nullable=False,
        default="manual",
        server_default="manual",
        index=True,
    )
    virtual_now = Column(DateTime(timezone=True), nullable=False, index=True)
    run_epoch = Column(Integer, nullable=False, default=1, server_default="1")
    actors_count = Column(Integer, nullable=False, default=0, server_default="0")
    bookings_count = Column(Integer, nullable=False, default=0, server_default="0")
    messages_count = Column(Integer, nullable=False, default=0, server_default="0")
    errors_count = Column(Integer, nullable=False, default=0, server_default="0")
    snapshot_json = Column(Text, nullable=False)
    size_bytes = Column(Integer, nullable=False, default=0, server_default="0")
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)

    session = relationship("SimulationSession", back_populates="checkpoints")

    def __repr__(self) -> str:
        return (
            f"<SimulationCheckpoint id={self.id} tenant_id={self.tenant_id} "
            f"kind={self.kind} virtual_now={self.virtual_now}>"
        )


class SimulationRepairIncident(Base):
    """Persistent audit & state-machine record for autonomous closed-loop repairs.

    Preserved across both ``rewind_to_checkpoint()`` and ``reset_sandbox_tenant()``
    so the Autonomous Fix Log remains durable across rewinds and epochs.
    """

    __tablename__ = "simulation_repair_incidents"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    session_id = Column(
        Integer,
        ForeignKey("simulation_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    checkpoint_id = Column(
        Integer,
        ForeignKey("simulation_checkpoints.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    trigger_event_id = Column(
        Integer,
        ForeignKey("simulation_events.id", ondelete="SET NULL"),
        nullable=True,
    )
    error_fingerprint = Column(String(64), nullable=False, index=True)
    stage = Column(String(64), nullable=False)
    error_type = Column(String(120), nullable=False)
    error_summary = Column(String(500), nullable=False)
    error_details_json = Column(JSON, nullable=True)
    cycle_number = Column(Integer, nullable=False, default=1, server_default="1")
    status = Column(
        String(24),
        nullable=False,
        default="pending",
        server_default="pending",
        index=True,
    )
    watcher_id = Column(String(64), nullable=True)
    claim_token = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    root_cause_summary = Column(Text, nullable=True)
    fix_summary = Column(Text, nullable=True)
    commit_hash = Column(String(64), nullable=True)
    changed_files_json = Column(JSON, nullable=True)
    test_summary = Column(Text, nullable=True)
    test_verdict = Column(String(32), nullable=True)
    audit_verdict = Column(String(32), nullable=True)
    verification_status = Column(String(32), nullable=True)
    failure_reason = Column(Text, nullable=True)
    detected_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False, index=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False)

    session = relationship("SimulationSession", back_populates="repair_incidents")

    def __repr__(self) -> str:
        return (
            f"<SimulationRepairIncident id={self.id} tenant_id={self.tenant_id} "
            f"stage={self.stage} status={self.status}>"
        )
