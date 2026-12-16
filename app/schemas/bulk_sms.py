"""Pydantic schemas for Native Bulk SMS Campaigns and Per-Account SMS Opt-Outs."""

from __future__ import annotations

from datetime import datetime
import re
from typing import List, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def validate_iana_timezone(value: str) -> str:
    """Strictly validate an IANA timezone name using ZoneInfo (fail-closed)."""
    tz_name = (value or "").strip()
    if not tz_name:
        raise ValueError("Timezone must be a valid non-empty IANA timezone name.")
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        raise ValueError(f"Invalid IANA timezone: '{tz_name}'.") from exc
    return tz_name


def validate_hhmm(value: str) -> str:
    """Strictly validate an HH:MM 24-hour clock string."""
    cleaned = (value or "").strip()
    if not _HHMM_RE.match(cleaned):
        raise ValueError(f"Time '{cleaned}' must be in 24-hour HH:MM format (00:00-23:59).")
    return cleaned


def parse_hhmm_minutes(value: str) -> int:
    match = _HHMM_RE.match(value)
    if not match:
        raise ValueError(f"Time '{value}' must be in 24-hour HH:MM format.")
    return int(match.group(1)) * 60 + int(match.group(2))


class ManualRecipientInput(BaseModel):
    phone: str = Field(..., min_length=6, max_length=32)
    name: Optional[str] = Field(default=None, max_length=160)


class BulkSmsCampaignCreate(BaseModel):
    sms_account_id: int = Field(..., gt=0)
    name: str = Field(..., min_length=1, max_length=160)
    body_template: str = Field(..., min_length=1, max_length=1600)
    include_opt_out_footer: bool = Field(default=True)
    hide_from_thread: bool = Field(default=True)
    timezone: str = Field(default="Australia/Sydney", max_length=64)
    send_window_start: str = Field(default="09:00", max_length=5)
    send_window_end: str = Field(default="19:00", max_length=5)
    rate_per_minute: int = Field(default=6, ge=1, le=30)
    scheduled_at: Optional[datetime] = None
    client_ids: List[int] = Field(default_factory=list)
    manual_recipients: List[ManualRecipientInput] = Field(default_factory=list)

    @field_validator("name", "body_template")
    @classmethod
    def _strip_non_empty(cls, v: str) -> str:
        cleaned = (v or "").strip()
        if not cleaned:
            raise ValueError("Field must not be blank.")
        return cleaned

    @field_validator("timezone")
    @classmethod
    def _validate_tz(cls, v: str) -> str:
        return validate_iana_timezone(v)

    @field_validator("send_window_start", "send_window_end")
    @classmethod
    def _validate_window_time(cls, v: str) -> str:
        return validate_hhmm(v)

    @model_validator(mode="after")
    def _validate_window_and_recipients(self) -> "BulkSmsCampaignCreate":
        if parse_hhmm_minutes(self.send_window_start) >= parse_hhmm_minutes(
            self.send_window_end
        ):
            raise ValueError(
                "send_window_start must be strictly earlier than send_window_end."
            )
        if not self.client_ids and not self.manual_recipients:
            raise ValueError(
                "At least one recipient (client_ids or manual_recipients) is required."
            )
        return self


class BulkSmsRecipientResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    campaign_id: int
    client_id: Optional[int] = None
    phone_e164: str
    recipient_name: Optional[str] = None
    rendered_body: str
    position: int
    status: str
    attempt_count: int
    provider_message_id: Optional[str] = None
    error_code: Optional[str] = None
    sent_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class BulkSmsCampaignResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    sms_account_id: int
    created_by_id: Optional[int] = None
    name: str
    body_template: str
    include_opt_out_footer: bool
    hide_from_thread: bool
    status: str
    timezone: str
    send_window_start: str
    send_window_end: str
    rate_per_minute: int
    scheduled_at: Optional[datetime] = None
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    paused_at: Optional[datetime] = None
    cancelled_at: Optional[datetime] = None
    last_dispatched_at: Optional[datetime] = None
    next_send_at: Optional[datetime] = None
    pause_reason: Optional[str] = None
    total_recipients: int
    sent_count: int
    failed_count: int
    skipped_opt_out_count: int
    created_at: datetime
    updated_at: datetime


class BulkSmsCampaignDetailResponse(BulkSmsCampaignResponse):
    recipients: List[BulkSmsRecipientResponse] = Field(default_factory=list)


class SmsOptOutCreate(BaseModel):
    sms_account_id: int = Field(..., gt=0)
    phone: str = Field(..., min_length=6, max_length=32)


class SmsOptOutResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tenant_id: int
    sms_account_id: int
    phone_e164: str
    opted_out: bool
    source: str
    last_keyword: Optional[str] = None
    opted_out_at: Optional[datetime] = None
    opted_in_at: Optional[datetime] = None
    created_at: datetime
    updated_at: datetime


class BulkAudiencePreviewItem(BaseModel):
    phone_e164: str
    client_id: Optional[int] = None
    name: Optional[str] = None
    last_message_at: Optional[datetime] = None
    sample_snippet: Optional[str] = None
    sms_account_id: Optional[int] = None
