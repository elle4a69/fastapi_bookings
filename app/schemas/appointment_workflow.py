"""Pydantic schemas for Native Autonomous Appointment Monitoring & Late-Client Workflows."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator


class AppointmentWorkflowEventResponse(BaseModel):
    id: int
    case_id: int
    tenant_id: int
    event_type: str
    actor_type: str
    actor_user_id: Optional[int] = None
    idempotency_key: str
    meta: Optional[Dict[str, Any]] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AppointmentWorkflowCaseListItem(BaseModel):
    id: int
    tenant_id: int
    booking_id: int
    provider_id: int
    client_id: int
    conversation_id: Optional[int] = None
    state: str
    automation_paused: bool
    check_in_prompt_sent_at: Optional[datetime] = None
    late_nudge_count: int
    last_nudge_at: Optional[datetime] = None
    reported_eta_minutes: Optional[int] = None
    reported_eta_at: Optional[datetime] = None
    expected_arrival_at: Optional[datetime] = None
    escalated_at: Optional[datetime] = None
    escalation_reason: Optional[str] = None
    resolved_at: Optional[datetime] = None
    resolution_reason: Optional[str] = None
    next_check_at: Optional[datetime] = None
    monitored_start_time: Optional[datetime] = None
    proposed_start_time: Optional[datetime] = None
    proposed_end_time: Optional[datetime] = None
    offered_slots_json: Optional[List[Dict[str, Any]]] = None
    requires_user_attention: bool = False
    user_alert_acked_at: Optional[datetime] = None
    lease_until: Optional[datetime] = None
    context_json: Optional[Dict[str, Any]] = None
    created_at: datetime
    updated_at: datetime

    # Enriched operational display fields
    booking_start_time: Optional[datetime] = None
    booking_end_time: Optional[datetime] = None
    booking_status: Optional[str] = None
    service_name: Optional[str] = None
    provider_name: Optional[str] = None
    client_name: Optional[str] = None
    arrived_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class AppointmentWorkflowCaseDetailResponse(AppointmentWorkflowCaseListItem):
    events: List[AppointmentWorkflowEventResponse] = Field(default_factory=list)


class AppointmentWorkflowRunCheckResponse(BaseModel):
    checked_bookings: int
    cases_created: int
    check_ins_sent: int
    late_nudges_sent: int
    escalated: int
    auto_resolved: int


class AppointmentWorkflowEtaRequest(BaseModel):
    eta_minutes: int = Field(..., ge=1, le=240, description="Reported client ETA in minutes from now")


class AppointmentWorkflowNudgeRequest(BaseModel):
    message: Optional[str] = Field(
        None,
        max_length=500,
        description="Optional custom operational check-in SMS body (defaults to standard check-in template)",
    )


class AppointmentWorkflowRescheduleRequest(BaseModel):
    new_start: datetime
    new_end: datetime
    notify_client: bool = False

    @model_validator(mode="after")
    def validate_window(self) -> "AppointmentWorkflowRescheduleRequest":
        if self.new_end <= self.new_start:
            raise ValueError("new_end must be strictly after new_start")
        return self


class AppointmentWorkflowResolveRequest(BaseModel):
    resolution_reason: str = Field(..., min_length=1, max_length=64)
    mark_no_show: bool = False


class AppointmentWorkflowPauseRequest(BaseModel):
    paused: bool


class AppointmentAssistantMessageResponse(BaseModel):
    id: int
    tenant_id: int
    provider_id: Optional[int] = None
    case_id: Optional[int] = None
    booking_id: Optional[int] = None
    sender: str
    text: str
    metadata_json: Optional[Dict[str, Any]] = None
    requires_alert: bool = False
    alert_acked_at: Optional[datetime] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class AppointmentAssistantThreadResponse(BaseModel):
    messages: List[AppointmentAssistantMessageResponse] = Field(default_factory=list)
    unacked_alert_count: int = 0


class AppointmentAssistantMessageRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=2000)
    case_id: Optional[int] = None


class AppointmentAssistantMessageReplyResponse(BaseModel):
    user_message: AppointmentAssistantMessageResponse
    assistant_message: Optional[AppointmentAssistantMessageResponse] = None
    ai_enabled: bool = True


class AppointmentWorkflowAlertAckRequest(BaseModel):
    case_id: Optional[int] = None
    message_ids: Optional[List[int]] = None


class AppointmentWorkflowAlertAckResponse(BaseModel):
    acked_messages: int
    acked_cases: int
    acknowledged_at: datetime


class AppointmentWorkflowCaseActionRequest(BaseModel):
    slot_index: Optional[int] = Field(None, ge=0, le=10)
    new_start: Optional[datetime] = None
    new_end: Optional[datetime] = None
