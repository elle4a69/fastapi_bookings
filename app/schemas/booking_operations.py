"""Pydantic schemas for Booking Operations Policy & Multi-Booking Disruption Engine."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator

from ..core.state_machine import BookingStatus


AutonomyLevel = Literal[
    "observe",
    "propose",
    "auto_notify",
    "auto_reschedule_with_consent",
]
PlanningHorizonScope = Literal["local_day"]
DisruptionActionType = Literal[
    "approve",
    "reject",
    "replan",
    "pause",
    "resume",
    "escalate",
    "close",
]
ConsentStatusType = Literal[
    "not_requested",
    "pending",
    "granted",
    "declined",
    "not_required",
]
NegotiationType = Literal["eta_request", "pushback_offer"]
NegotiationResponseOutcome = Literal["accept", "decline", "eta_report"]


class OperationsPolicyResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    tenant_id: int
    provider_id: Optional[int] = None
    policy_version: int
    source: str
    autonomy_level: AutonomyLevel
    delay_intervention_threshold_minutes: int
    delay_threshold_strict_gt: bool
    max_auto_pushback_minutes: int
    max_affected_bookings: int
    planning_horizon_scope: PlanningHorizonScope
    require_explicit_client_consent: bool
    allow_no_show_auto_cancel: bool
    allow_shortened_service: bool
    allow_provider_reassignment: bool
    eta_cooldown_minutes: int
    checkin_window_before_minutes: int
    checkin_window_after_minutes: int
    no_show_threshold_minutes: int
    wait_initial_debounce_seconds: int
    wait_followup_debounce_seconds: int
    arrival_followup_minutes: int
    service_end_warning_minutes: int
    manual_takeover_minutes: int
    scheduled_action_min_seconds: int
    scheduled_action_max_days: int


class OperationsPolicyUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_id: Optional[int] = Field(None, ge=1)
    autonomy_level: Optional[AutonomyLevel] = None
    delay_intervention_threshold_minutes: Optional[int] = Field(None, ge=1, le=180)
    delay_threshold_strict_gt: Optional[bool] = None
    max_auto_pushback_minutes: Optional[int] = Field(None, ge=0, le=240)
    max_affected_bookings: Optional[int] = Field(None, ge=1, le=20)
    planning_horizon_scope: Optional[PlanningHorizonScope] = None
    require_explicit_client_consent: Optional[bool] = None
    allow_no_show_auto_cancel: Optional[bool] = None
    allow_shortened_service: Optional[bool] = None
    allow_provider_reassignment: Optional[bool] = None
    eta_cooldown_minutes: Optional[int] = Field(None, ge=1, le=240)
    checkin_window_before_minutes: Optional[int] = Field(None, ge=0, le=240)
    checkin_window_after_minutes: Optional[int] = Field(None, ge=0, le=240)
    no_show_threshold_minutes: Optional[int] = Field(None, ge=5, le=240)
    wait_initial_debounce_seconds: Optional[int] = Field(None, ge=0, le=600)
    wait_followup_debounce_seconds: Optional[int] = Field(None, ge=0, le=600)
    arrival_followup_minutes: Optional[int] = Field(None, ge=0, le=60)
    service_end_warning_minutes: Optional[int] = Field(None, ge=0, le=60)
    manual_takeover_minutes: Optional[int] = Field(None, ge=1, le=480)
    scheduled_action_min_seconds: Optional[int] = Field(None, ge=5, le=3600)
    scheduled_action_max_days: Optional[int] = Field(None, ge=1, le=30)


class DisruptionParticipantResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    case_id: int
    booking_id: int
    booking_version_snapshot: int
    role: str
    original_start_time: datetime
    original_end_time: datetime
    projected_start_time: datetime
    projected_end_time: datetime
    predicted_wait_minutes: int
    proposed_start_time: Optional[datetime] = None
    proposed_end_time: Optional[datetime] = None
    consent_status: str
    consent_recorded_at: Optional[datetime] = None
    consent_evidence_ref: Optional[str] = None


class DisruptionPlanResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    case_id: int
    plan_version: int
    feasible: bool
    hard_constraint_violations_json: List[str] = Field(default_factory=list)
    score_tuple_json: List[int] = Field(default_factory=list)
    rationale: str = ""
    steps_json: List[Dict[str, Any]] = Field(default_factory=list)
    status: str
    created_at: datetime


class DisruptionCaseSummaryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    provider_id: int
    target_local_date: date
    state: str
    trigger_source: str
    correlation_id: Optional[str] = None
    policy_version: int
    schedule_version_snapshot: Optional[str] = None
    escalation_reason: Optional[str] = None
    paused_at: Optional[datetime] = None
    paused_by_user_id: Optional[int] = None
    next_evaluation_at: Optional[datetime] = None
    resolved_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class DisruptionCaseListResponse(BaseModel):
    items: List[DisruptionCaseSummaryResponse] = Field(default_factory=list)
    total: int = 0


class DisruptionCaseDetailResponse(DisruptionCaseSummaryResponse):
    participants: List[DisruptionParticipantResponse] = Field(default_factory=list)
    plans: List[DisruptionPlanResponse] = Field(default_factory=list)


class DisruptionPreviewRequest(BaseModel):
    provider_id: int = Field(..., ge=1)
    target_local_date: date
    trigger_booking_id: Optional[int] = Field(None, ge=1)
    simulated_delay_minutes: Optional[int] = Field(None, ge=0, le=240)


class CandidatePlanStepResponse(BaseModel):
    booking_id: int
    action: str
    original_start: str
    original_end: str
    proposed_start: str
    proposed_end: str
    pushback_minutes: int
    ignore_buffers: bool = False


class CandidatePlanPreviewResponse(BaseModel):
    plan_key: str
    feasible: bool
    hard_constraint_violations: List[str] = Field(default_factory=list)
    score_tuple: List[int] = Field(default_factory=list)
    rationale: str = ""
    steps: List[Dict[str, Any]] = Field(default_factory=list)


class ProjectedAppointmentPreviewResponse(BaseModel):
    booking_id: Optional[int] = None
    client_start: datetime
    client_end: datetime
    service_mode: str
    ignore_buffers: bool
    pre_buffer_minutes: int
    post_buffer_minutes: int
    inbound_travel_minutes: float
    onward_travel_minutes: float
    forecast_arrival: datetime
    forecast_start: datetime
    forecast_end: datetime
    predicted_wait_minutes: int
    overlaps_previous: bool
    overlaps_shift: bool


class DisruptionPreviewResponse(BaseModel):
    provider_id: int
    target_local_date: date
    policy_version: int
    autonomy_level: str
    is_working_day: bool
    shift_start: Optional[datetime] = None
    shift_end: Optional[datetime] = None
    total_predicted_wait_minutes: int
    disrupted_booking_ids: List[int] = Field(default_factory=list)
    appointments: List[ProjectedAppointmentPreviewResponse] = Field(default_factory=list)
    candidate_plans: List[CandidatePlanPreviewResponse] = Field(default_factory=list)


class ConsentUpdateItem(BaseModel):
    booking_id: int = Field(..., ge=1)
    consent_status: ConsentStatusType
    consent_evidence_ref: Optional[str] = Field(None, max_length=255)


class DisruptionCaseActionRequest(BaseModel):
    action: DisruptionActionType
    expected_plan_version: Optional[int] = Field(None, ge=1)
    plan_id: Optional[int] = Field(None, ge=1)
    reason: Optional[str] = Field(None, max_length=255)
    consent_updates: Optional[List[ConsentUpdateItem]] = None


class ClientCommitmentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    provider_id: int
    client_id: int
    booking_id: int
    disruption_case_id: Optional[int] = None
    commitment_type: str
    proposed_value_json: Optional[Dict[str, Any]] = None
    agreed_value_json: Optional[Dict[str, Any]] = None
    status: str
    booking_version: int
    plan_version: Optional[int] = None
    source_channel: str
    source_message_id: Optional[int] = None
    expires_at: Optional[datetime] = None
    recorded_at: datetime
    updated_at: datetime


class ClientCommitmentListResponse(BaseModel):
    items: List[ClientCommitmentResponse] = Field(default_factory=list)
    total: int = 0


class DisruptionNegotiateRequest(BaseModel):
    booking_id: int = Field(..., ge=1)
    negotiation_type: NegotiationType
    proposed_start: Optional[datetime] = None
    proposed_end: Optional[datetime] = None
    plan_version: Optional[int] = Field(None, ge=1)
    expires_at: Optional[datetime] = None


class CommitmentRespondRequest(BaseModel):
    outcome: NegotiationResponseOutcome
    eta_minutes: Optional[int] = Field(None, ge=0, le=240)
    reported_eta_at: Optional[datetime] = None
    source_channel: Literal["sms", "admin", "arrival_web", "system"] = "admin"
    source_message_id: Optional[int] = Field(None, ge=1)
    evidence_ref: Optional[str] = Field(None, max_length=255)


LifecycleCorrectionField = Literal[
    "actual_arrival_time",
    "actual_start_time",
    "actual_end_time",
]
ScheduledActionType = Literal[
    "send_eta_request",
    "send_booking_message",
    "reevaluate_disruption",
    "remind_operator",
    "cancel_booking",
    "reschedule_booking",
]
ScheduledActionStatus = Literal[
    "pending",
    "processing",
    "executed",
    "skipped",
    "cancelled",
    "failed",
]

_VALID_BOOKING_STATUS_VALUES = frozenset(s.value for s in BookingStatus)


class LifecycleCorrectionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_name: LifecycleCorrectionField
    corrected_value: datetime
    effective_at: Optional[datetime] = None
    reason: str = Field(..., min_length=1, max_length=1000)
    idempotency_key: str = Field(..., min_length=1, max_length=128)
    expected_version: Optional[int] = Field(None, ge=1)


class LifecycleCorrectionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    booking_id: int
    field_name: str
    previous_value: Optional[datetime] = None
    corrected_value: datetime
    effective_at: datetime
    recorded_at: datetime
    actor_user_id: Optional[int] = None
    reason: str
    idempotency_key: str


class ScheduledActionPreconditions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    require_not_arrived: bool = False
    require_no_fresh_eta: bool = False
    require_no_active_negotiation: bool = False
    require_booking_status_in: Optional[List[str]] = None
    require_booking_version_match: bool = False

    @field_validator("require_booking_status_in")
    @classmethod
    def _validate_booking_statuses(
        cls, value: Optional[List[str]]
    ) -> Optional[List[str]]:
        if value is None:
            return None
        for status_val in value:
            if status_val not in _VALID_BOOKING_STATUS_VALUES:
                raise ValueError(f"Unsupported booking status '{status_val}'.")
        return value


class ScheduledActionCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action_type: ScheduledActionType
    due_at: datetime
    expires_at: Optional[datetime] = None
    provider_id: Optional[int] = Field(None, ge=1)
    booking_id: Optional[int] = Field(None, ge=1)
    disruption_case_id: Optional[int] = Field(None, ge=1)
    preconditions: ScheduledActionPreconditions = Field(
        default_factory=ScheduledActionPreconditions
    )
    payload: Dict[str, Any] = Field(default_factory=dict)
    expected_booking_version: Optional[int] = Field(None, ge=1)
    idempotency_key: str = Field(..., min_length=1, max_length=128)


class ScheduledActionResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    provider_id: Optional[int] = None
    booking_id: Optional[int] = None
    disruption_case_id: Optional[int] = None
    action_type: str
    due_at: datetime
    expires_at: Optional[datetime] = None
    preconditions_json: Dict[str, Any] = Field(default_factory=dict)
    payload_json: Dict[str, Any] = Field(default_factory=dict)
    status: str
    expected_booking_version: Optional[int] = None
    idempotency_key: str
    skip_or_error_reason: Optional[str] = None
    created_by_user_id: Optional[int] = None
    created_at: datetime
    executed_at: Optional[datetime] = None


class ScheduledActionListResponse(BaseModel):
    items: List[ScheduledActionResponse] = Field(default_factory=list)
    total: int = 0
