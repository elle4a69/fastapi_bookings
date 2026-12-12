"""Privacy-minimised contracts for booking-linked arrival sessions."""

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, SecretStr


class ArrivalCheckInRequest(BaseModel):
    # Length validation happens inside the service so framework validation
    # errors cannot reflect the submitted bearer value back to the caller.
    token: SecretStr = Field(repr=False)


class ArrivalCheckInResponse(BaseModel):
    status: Literal["arrived", "already_arrived"]
    arrived_at: datetime


class ArrivalAcknowledgeResponse(BaseModel):
    status: Literal["acknowledged", "already_acknowledged"]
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
    state: Literal["invited", "arrived", "acknowledged", "expired"]
    arrived_at: Optional[datetime]
    acknowledged_at: Optional[datetime]
    created_at: datetime
    expires_at: datetime
    booking_time: datetime

    model_config = ConfigDict(from_attributes=True)


class ArrivalMessageItem(BaseModel):
    """Arrival v2 chat message item safe for customer and staff views."""

    id: int
    sender_type: Literal["customer", "staff", "concierge", "system"]
    body: str
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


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
    state: Literal["invited", "arrived", "acknowledged", "expired"]
    arrived_at: Optional[datetime] = None
    acknowledged_at: Optional[datetime] = None
    concierge_enabled: bool
    messages: list[ArrivalMessageItem] = Field(default_factory=list)


class PublicArrivalMessageCreate(BaseModel):
    body: str = Field(..., min_length=1, max_length=2000)


class PublicArrivalMessageResponse(BaseModel):
    customer_message: ArrivalMessageItem
    concierge_reply: Optional[ArrivalMessageItem] = None
    concierge_status: Literal["replied", "disabled", "acknowledged"]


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
    state: Literal["invited", "arrived", "acknowledged", "expired"]
    arrived_at: Optional[datetime]
    acknowledged_at: Optional[datetime]
    created_at: datetime
    expires_at: datetime
    booking_time: datetime
    concierge_enabled: bool
    last_customer_activity_at: Optional[datetime] = None
    service_name: Optional[str] = None
    provider_name: Optional[str] = None
    location_name: Optional[str] = None
    client_name: Optional[str] = None
    messages: list[ArrivalMessageItem] = Field(default_factory=list)


class AdminArrivalReplyRequest(BaseModel):
    body: str = Field(..., min_length=1, max_length=2000)


class AdminArrivalReplyResponse(BaseModel):
    message: ArrivalMessageItem
    concierge_enabled: bool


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
