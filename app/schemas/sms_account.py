from datetime import datetime
import re
from typing import Optional, Dict, Any
from pydantic import ConfigDict, BaseModel, Field, field_validator, model_validator

SUPPORTED_SMS_TRANSPORTS = frozenset({"simulator", "mobilemessage", "android_gateway"})
_HHMM_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def _validate_hhmm(value: Any) -> Optional[str]:
    if value is None:
        return None
    cleaned = str(value).strip()
    if not cleaned:
        return None
    if not _HHMM_RE.match(cleaned):
        raise ValueError("Quiet hours must be in 24-hour HH:MM format (e.g. 21:00 or 08:30).")
    return cleaned


class SmsAccountBase(BaseModel):
    display_name: str
    transport_type: str = Field(description="Supported values: 'simulator', 'mobilemessage', 'android_gateway'")
    sender_address: str = Field(description="E.164 phone number")
    autoresponder_enabled: bool = False
    autoresponder_text: Optional[str] = None
    autoresponder_cooldown_days: int = Field(default=30, ge=0, le=365)
    autoresponder_delay_seconds: int = Field(default=0, ge=0, le=3600)
    ai_enabled: bool = False
    ai_mode: str = "off"
    line_prompt: Optional[str] = None
    ai_debounce_min_seconds: int = Field(default=30, ge=0, le=3600)
    ai_debounce_max_seconds: int = Field(default=120, ge=0, le=3600)
    restrict_au_mobile_only: bool = True
    catchup_cutoff_days: int = Field(default=30, ge=1, le=365)
    throughput_limit: int = Field(default=60, ge=1, le=1000)
    quiet_hours_start: Optional[str] = None
    quiet_hours_end: Optional[str] = None
    is_enabled: bool = True

    @field_validator("quiet_hours_start", "quiet_hours_end", mode="before")
    @classmethod
    def validate_quiet_hours(cls, value: Any) -> Optional[str]:
        return _validate_hhmm(value)

    @model_validator(mode="after")
    def validate_debounce_bounds(self) -> "SmsAccountBase":
        if self.ai_debounce_min_seconds > self.ai_debounce_max_seconds:
            raise ValueError("ai_debounce_min_seconds must be less than or equal to ai_debounce_max_seconds.")
        return self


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
    autoresponder_cooldown_days: Optional[int] = Field(default=None, ge=0, le=365)
    autoresponder_delay_seconds: Optional[int] = Field(default=None, ge=0, le=3600)
    ai_enabled: Optional[bool] = None
    ai_mode: Optional[str] = None
    line_prompt: Optional[str] = None
    ai_debounce_min_seconds: Optional[int] = Field(default=None, ge=0, le=3600)
    ai_debounce_max_seconds: Optional[int] = Field(default=None, ge=0, le=3600)
    restrict_au_mobile_only: Optional[bool] = None
    catchup_cutoff_days: Optional[int] = Field(default=None, ge=1, le=365)
    throughput_limit: Optional[int] = Field(default=None, ge=1, le=1000)
    quiet_hours_start: Optional[str] = None
    quiet_hours_end: Optional[str] = None
    is_enabled: Optional[bool] = None
    credentials: Optional[Dict[str, Any]] = None

    @field_validator("quiet_hours_start", "quiet_hours_end", mode="before")
    @classmethod
    def validate_quiet_hours(cls, value: Any) -> Optional[str]:
        return _validate_hhmm(value)

    @model_validator(mode="after")
    def validate_debounce_bounds(self) -> "SmsAccountUpdate":
        if (
            self.ai_debounce_min_seconds is not None
            and self.ai_debounce_max_seconds is not None
            and self.ai_debounce_min_seconds > self.ai_debounce_max_seconds
        ):
            raise ValueError("ai_debounce_min_seconds must be less than or equal to ai_debounce_max_seconds.")
        return self


class SmsAccountResponse(SmsAccountBase):
    id: int
    public_id: str
    tenant_id: int
    provider_id: int
    has_credentials: bool = False
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
