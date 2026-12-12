from datetime import datetime
from typing import Optional, Dict, Any
from pydantic import ConfigDict, BaseModel, Field, field_validator

SUPPORTED_SMS_TRANSPORTS = frozenset({"simulator", "mobilemessage", "android_gateway"})


class SmsAccountBase(BaseModel):
    display_name: str
    transport_type: str = Field(description="Supported values: 'simulator', 'mobilemessage', 'android_gateway'")
    sender_address: str = Field(description="E.164 phone number")
    autoresponder_enabled: bool = False
    autoresponder_text: Optional[str] = None
    ai_enabled: bool = False
    ai_mode: str = "off"
    line_prompt: Optional[str] = None
    catchup_cutoff_days: int = 30
    is_enabled: bool = True


class SmsAccountCreate(SmsAccountBase):
    provider_id: int
    credentials: Optional[Dict[str, Any]] = None

    @field_validator("transport_type", mode="before")
    @classmethod
    def validate_transport_type(cls, value: Any) -> str:
        normalized = str(value or "").strip().lower()
        if normalized not in SUPPORTED_SMS_TRANSPORTS:
            allowed = ", ".join(sorted(SUPPORTED_SMS_TRANSPORTS))
            raise ValueError(f"Unsupported transport_type '{value}'. Allowed values: {allowed}.")
        return normalized

class SmsAccountUpdate(BaseModel):
    display_name: Optional[str] = None
    sender_address: Optional[str] = None
    autoresponder_enabled: Optional[bool] = None
    autoresponder_text: Optional[str] = None
    ai_enabled: Optional[bool] = None
    ai_mode: Optional[str] = None
    line_prompt: Optional[str] = None
    catchup_cutoff_days: Optional[int] = None
    is_enabled: Optional[bool] = None
    credentials: Optional[Dict[str, Any]] = None

class SmsAccountResponse(SmsAccountBase):
    id: int
    public_id: str
    tenant_id: int
    provider_id: int
    has_credentials: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
