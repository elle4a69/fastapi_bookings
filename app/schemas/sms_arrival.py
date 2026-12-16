"""Privacy-minimised contracts for booking-linked arrival sessions (Arrivals v2)."""

from datetime import datetime
from typing import Any, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, SecretStr


ArrivalLifecycleState = Literal["invited", "arrived", "acknowledged", "expired", "closed"]


class ArrivalCheckInRequest(BaseModel):
    # Length validation happens inside the service so framework validation
    # errors cannot reflect the submitted bearer value back to the caller.
    token: SecretStr = Field(repr=False)


class ArrivalCheckInResponse(BaseModel):
    status: Literal["arrived", "already_arrived"]
    arrived_at: datetime
    deferred: bool = False


class ArrivalAcknowledgeResponse(BaseModel):
    status: Literal["acknowledged", "already_acknowledged"]
    acknowledged_at: datetime


class ArrivalCloseResponse(BaseModel):
    status: Literal["closed", "already_closed"]
    closed_at: datetime


class ArrivalEndWarningAckResponse(BaseModel):
    status: Literal["acknowledged", "already_acknowledged"]
    arrival_id: int
    acknowledged_at: datetime


class ArrivalListItem(BaseModel):
    """Staff-safe structural view; deliberately excludes token and customer PII."""

    id: int
    booking_id: int
    conversation_id: int
    provider_id: int
    sms_account_id: int
    service_id: int
    location_id: Optional[int]
    state: ArrivalLifecycleState
    confirmed_arrived: bool = False
    arrived_at: Optional[datetime]
    acknowledged_at: Optional[datetime]
    created_at: datetime
    expires_at: datetime
    booking_time: datetime
    room_details_sent_at: Optional[datetime] = None
    booking_end_alarm_at: Optional[datetime] = None
    booking_end_alarm_active: bool = False
    booking_end_alarm_acked_at: Optional[datetime] = None
    followup_alert_active: bool = False
    followup_reason: Optional[str] = None
    voice_guard_until: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    deferred_loud_alert_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)


class ArrivalMessageItem(BaseModel):
    """Arrival v2 chat message item safe for customer and staff views."""

    id: int
    sender_type: Literal["customer", "staff", "concierge", "system"]
    body: str
    media_rel_path: Optional[str] = None
    media_url: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ArrivalCallSessionResponse(BaseModel):
    """Stateful WebRTC call session payload for staff and guest arrival views."""

    id: int
    arrival_session_id: int
    caller: Literal["staff", "customer"]
    status: Literal["ringing", "connected", "ended", "declined", "missed"]
    offer_sdp: Optional[str] = None
    answer_sdp: Optional[str] = None
    client_candidates: list[Any] = Field(default_factory=list)
    provider_candidates: list[Any] = Field(default_factory=list)
    sms_wake_sent: bool = False
    ice_servers: list[dict[str, Any]] = Field(default_factory=list)
    force_relay: bool = False
    created_at: datetime
    answered_at: Optional[datetime] = None
    ended_at: Optional[datetime] = None
    updated_at: datetime


class ArrivalCallOfferRequest(BaseModel):
    offer_sdp: str = Field(..., min_length=1, max_length=100_000)


class ArrivalCallAnswerRequest(BaseModel):
    answer_sdp: str = Field(..., min_length=1, max_length=100_000)


class ArrivalCallCandidateRequest(BaseModel):
    candidate: Any


class PublicArrivalSessionResponse(BaseModel):
    """PII-minimized customer arrival session view.

    Deliberately excludes raw bearer tokens, customer phone/email,
    tenant_id, booking_id, and conversation_id.
    """

    business_name: str
    service_name: str
    provider_name: str
    location_name: Optional[str] = None
    booking_start_time: datetime
    booking_end_time: Optional[datetime] = None
    state: ArrivalLifecycleState
    arrived_at: Optional[datetime] = None
    acknowledged_at: Optional[datetime] = None
    concierge_enabled: bool
    arrival_address: str = ""
    arrival_parking_instructions: str = ""
    arrival_google_maps_url: str = ""
    arrival_welcome_message: str = ""
    parking_image_url: Optional[str] = None
    window_open: bool = True
    window_opens_at: Optional[datetime] = None
    window_closes_at: Optional[datetime] = None
    window_reason: Optional[str] = None
    can_check_in: bool = False
    can_chat: bool = False
    can_call: bool = False
    can_reschedule: bool = False
    can_cancel: bool = False
    already_rescheduled: bool = False
    voice_call_enabled: bool = True
    arrival_chat_enabled: bool = True
    require_checkin_for_chat_and_call: bool = True
    webrtc_ice_servers: list[dict[str, Any]] = Field(default_factory=list)
    webrtc_force_relay: bool = False
    active_call: Optional[ArrivalCallSessionResponse] = None
    messages: list[ArrivalMessageItem] = Field(default_factory=list)


class PublicArrivalMessageCreate(BaseModel):
    body: str = Field(..., min_length=1, max_length=2000)


class PublicArrivalMessageResponse(BaseModel):
    customer_message: ArrivalMessageItem
    concierge_reply: Optional[ArrivalMessageItem] = None
    concierge_status: Literal["replied", "disabled", "acknowledged", "scheduled"]


class PublicArrivalSlotItem(BaseModel):
    start: datetime
    end: datetime


class PublicArrivalSlotsResponse(BaseModel):
    date: str
    service_duration_minutes: int
    slots: list[PublicArrivalSlotItem] = Field(default_factory=list)


class PublicArrivalRescheduleRequest(BaseModel):
    new_start: datetime


class PublicArrivalRescheduleResponse(BaseModel):
    status: Literal["rescheduled"] = "rescheduled"
    booking_start_time: datetime
    booking_end_time: datetime
    reschedule_count: int


class PublicArrivalCancelResponse(BaseModel):
    status: Literal["cancelled"] = "cancelled"
    cancelled_at: datetime


class AdminArrivalCreateRequest(BaseModel):
    booking_id: int = Field(..., gt=0)
    conversation_id: Optional[int] = Field(default=None, gt=0)


class AdminArrivalCreateResponse(BaseModel):
    arrival_id: int
    booking_id: int
    conversation_id: int
    invitation_path: str
    expires_at: datetime


class AdminArrivalDetailResponse(BaseModel):
    """Authenticated tenant-scoped staff arrival detail with live chat thread."""

    id: int
    booking_id: int
    conversation_id: int
    provider_id: int
    sms_account_id: int
    service_id: int
    location_id: Optional[int]
    state: ArrivalLifecycleState
    confirmed_arrived: bool = False
    arrived_at: Optional[datetime]
    acknowledged_at: Optional[datetime]
    created_at: datetime
    expires_at: datetime
    booking_time: datetime
    concierge_enabled: bool
    last_customer_activity_at: Optional[datetime] = None
    room_details_sent_at: Optional[datetime] = None
    booking_end_alarm_at: Optional[datetime] = None
    booking_end_alarm_active: bool = False
    booking_end_alarm_acked_at: Optional[datetime] = None
    followup_alert_active: bool = False
    followup_reason: Optional[str] = None
    voice_guard_until: Optional[datetime] = None
    closed_at: Optional[datetime] = None
    deferred_loud_alert_at: Optional[datetime] = None
    service_name: Optional[str] = None
    provider_name: Optional[str] = None
    location_name: Optional[str] = None
    client_name: Optional[str] = None
    quick_replies: list[dict[str, Any]] = Field(default_factory=list)
    webrtc_ice_servers: list[dict[str, Any]] = Field(default_factory=list)
    webrtc_force_relay: bool = False
    active_call: Optional[ArrivalCallSessionResponse] = None
    messages: list[ArrivalMessageItem] = Field(default_factory=list)


class AdminArrivalReplyRequest(BaseModel):
    body: Optional[str] = Field(default=None, max_length=2000)
    quick_reply_slot: Optional[int] = Field(default=None, ge=0, le=5)
    is_room_details: bool = False


class AdminArrivalReplyResponse(BaseModel):
    message: ArrivalMessageItem
    concierge_enabled: bool
    sms_dispatched: bool = True
    room_details_triggered: bool = False
    voice_guard_until: Optional[datetime] = None
    booking_end_alarm_at: Optional[datetime] = None


class ArrivalCallSignalRequest(BaseModel):
    """Anonymized WebRTC audio signaling payload (100 KB UTF-8 cap enforced by service)."""

    call_id: str = Field(..., min_length=1, max_length=64)
    signal_type: Literal["offer", "answer", "ice_candidate", "hangup", "reject"]
    payload: str = Field(..., min_length=1)


class ArrivalCallSignalResponse(BaseModel):
    id: int
    arrival_session_id: int
    call_id: str
    sender_role: Literal["staff", "customer"]
    signal_type: Literal["offer", "answer", "ice_candidate", "hangup", "reject"]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)
