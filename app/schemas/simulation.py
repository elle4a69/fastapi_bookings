"""Pydantic schemas for the Lifecycle Simulation Harness admin API."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class BehaviorWeightsSchema(BaseModel):
    """Weighted distribution across synthetic customer lifecycle behaviors."""

    on_time: int = Field(default=45, ge=0, le=1000)
    late: int = Field(default=20, ge=0, le=1000)
    very_late: int = Field(default=10, ge=0, le=1000)
    cancel: int = Field(default=10, ge=0, le=1000)
    reschedule: int = Field(default=10, ge=0, le=1000)
    inquiry_only: int = Field(default=5, ge=0, le=1000)


class BehaviorWeightsPatch(BaseModel):
    """Partial update payload for behavior weights."""

    on_time: Optional[int] = Field(default=None, ge=0, le=1000)
    late: Optional[int] = Field(default=None, ge=0, le=1000)
    very_late: Optional[int] = Field(default=None, ge=0, le=1000)
    cancel: Optional[int] = Field(default=None, ge=0, le=1000)
    reschedule: Optional[int] = Field(default=None, ge=0, le=1000)
    inquiry_only: Optional[int] = Field(default=None, ge=0, le=1000)


class SimulationSessionResponse(BaseModel):
    """Serialized state of a sandbox tenant's SimulationSession."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    status: str
    virtual_now: datetime
    speed_multiplier: float
    spawn_interval_sim_minutes: int
    max_concurrent_clients: int
    behavior_weights: BehaviorWeightsSchema
    next_spawn_at: Optional[datetime] = None
    last_tick_at: Optional[datetime] = None
    last_error: Optional[str] = None
    total_ticks: int = 0
    total_clients_spawned: int = 0
    total_bookings_created: int = 0
    total_arrivals_completed: int = 0
    total_errors: int = 0
    run_epoch: int = 1
    seed_value: Optional[int] = None
    replay_recorded_turns: bool = False
    auto_checkpoint_interval_sim_minutes: int = 30
    max_checkpoints: int = 20
    last_checkpoint_virtual_at: Optional[datetime] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class SimulationActorResponse(BaseModel):
    """Serialized synthetic customer actor."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    session_id: int
    persona_key: str
    display_name: str
    phone: str
    behavior_profile: str
    stage: str
    conversation_id: Optional[int] = None
    booking_id: Optional[int] = None
    arrival_session_id: Optional[int] = None
    next_action_at: Optional[datetime] = None
    turn_count: int = 0
    max_turns: int = 10
    last_processed_outbound_msg_id: Optional[int] = None
    metadata_json: Optional[Dict[str, Any]] = None
    created_at: Optional[datetime] = None
    updated_at: Optional[datetime] = None


class SimulationEventResponse(BaseModel):
    """Serialized simulation timeline or error event."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    session_id: int
    actor_id: Optional[int] = None
    virtual_at: datetime
    wall_at: datetime
    level: str
    category: str
    summary: str
    details_json: Optional[Dict[str, Any]] = None


class SimulationStateResponse(BaseModel):
    """Top-level response for GET/POST/PATCH simulation harness endpoints."""

    is_sandbox: bool
    tenant_timezone: Optional[str] = None
    session: Optional[SimulationSessionResponse] = None
    actors: List[SimulationActorResponse] = Field(default_factory=list)
    events: List[SimulationEventResponse] = Field(default_factory=list)


class SimulationStartRequest(BaseModel):
    """Optional configuration overrides when starting or resuming a simulation."""

    start_time: Optional[datetime] = None
    speed_multiplier: Optional[float] = Field(default=None, ge=1.0, le=240.0)
    spawn_interval_sim_minutes: Optional[int] = Field(default=None, ge=5, le=240)
    max_concurrent_clients: Optional[int] = Field(default=None, ge=1, le=25)
    behavior_weights: Optional[BehaviorWeightsPatch] = None


class SimulationStepRequest(BaseModel):
    """Deterministic virtual-clock step request."""

    minutes: int = Field(..., ge=1, le=240)


class SimulationConfigPatchRequest(BaseModel):
    """Live configuration update request (allowed while running or paused)."""

    speed_multiplier: Optional[float] = Field(default=None, ge=1.0, le=240.0)
    spawn_interval_sim_minutes: Optional[int] = Field(default=None, ge=5, le=240)
    max_concurrent_clients: Optional[int] = Field(default=None, ge=1, le=25)
    behavior_weights: Optional[BehaviorWeightsPatch] = None
    replay_recorded_turns: Optional[bool] = None
    auto_checkpoint_interval_sim_minutes: Optional[int] = Field(default=None, ge=0, le=240)
    max_checkpoints: Optional[int] = Field(default=None, ge=1, le=100)

    @field_validator("behavior_weights")
    @classmethod
    def _validate_non_empty_weights(
        cls, value: Optional[BehaviorWeightsPatch]
    ) -> Optional[BehaviorWeightsPatch]:
        return value


class SimulationResetRequest(BaseModel):
    """Request body for resetting a sandbox tenant to a clean day."""

    start_time: Optional[datetime] = None


class SimulationCheckpointResponse(BaseModel):
    """Serialized checkpoint metadata (snapshot_json is deliberately excluded)."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    session_id: int
    label: str
    kind: str
    virtual_now: datetime
    run_epoch: int
    actors_count: int = 0
    bookings_count: int = 0
    messages_count: int = 0
    errors_count: int = 0
    size_bytes: int = 0
    created_at: datetime


class SimulationCheckpointListResponse(BaseModel):
    """List wrapper for GET /api/admin/simulation/checkpoints."""

    checkpoints: List[SimulationCheckpointResponse] = Field(default_factory=list)


class SimulationCheckpointCreateRequest(BaseModel):
    """Request body for POST /api/admin/simulation/checkpoints."""

    label: Optional[str] = Field(default=None, max_length=160)


class SimulationRewindRequest(BaseModel):
    """Request body for POST /api/admin/simulation/checkpoints/{id}/rewind."""

    replay_recorded_turns: bool = False
