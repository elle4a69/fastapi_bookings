"""Pydantic schemas for Google Calendar OAuth 2-way sync endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import List, Optional

from pydantic import BaseModel, ConfigDict, Field


class GoogleCalendarConnectionMeta(BaseModel):
    """Non-secret metadata for a tenant's Google Calendar connection."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    provider_id: Optional[int] = None
    google_account_email: str
    calendar_id: str
    sync_enabled: bool
    last_synced_at: Optional[datetime] = None
    last_sync_error: Optional[str] = None


class GoogleCalendarStatusData(BaseModel):
    configured: bool
    connected: bool
    connection: Optional[GoogleCalendarConnectionMeta] = None
    busy_block_count: int = 0
    outbound_state: str = "paused"
    outbound_pending_count: int = 0
    outbound_error_count: int = 0
    outbound_oldest_pending_at: Optional[datetime] = None
    outbound_unresolved_count: int = 0


class GoogleCalendarStatusResponse(BaseModel):
    ok: bool = True
    data: GoogleCalendarStatusData


class GoogleCalendarConnectRequest(BaseModel):
    provider_id: Optional[int] = Field(
        default=None,
        description="Optional provider ID to scope the Google Calendar connection.",
    )


class GoogleCalendarConnectData(BaseModel):
    auth_url: str


class GoogleCalendarConnectResponse(BaseModel):
    ok: bool = True
    data: GoogleCalendarConnectData


class GoogleCalendarItem(BaseModel):
    id: str
    summary: str
    primary: bool = False
    access_role: Optional[str] = None


class GoogleCalendarListResponse(BaseModel):
    ok: bool = True
    data: List[GoogleCalendarItem]


class GoogleCalendarSettingsUpdate(BaseModel):
    calendar_id: Optional[str] = Field(default=None, min_length=1, max_length=255)
    sync_enabled: Optional[bool] = None
    provider_id: Optional[int] = None


class GoogleCalendarSettingsResponse(BaseModel):
    ok: bool = True
    data: GoogleCalendarConnectionMeta


class GoogleCalendarSyncNowData(BaseModel):
    pulled: int
    deleted: int
    full_resync: bool
    last_synced_at: Optional[datetime] = None
    skipped_locked: bool = False


class GoogleCalendarSyncNowResponse(BaseModel):
    ok: bool = True
    data: GoogleCalendarSyncNowData


class GoogleCalendarDisconnectData(BaseModel):
    disconnected: bool = True


class GoogleCalendarDisconnectResponse(BaseModel):
    ok: bool = True
    data: GoogleCalendarDisconnectData


class GoogleCalendarBusyBlockItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    connection_id: int
    provider_id: Optional[int] = None
    google_event_id: str
    summary: str
    start_time: datetime
    end_time: datetime
    is_all_day: bool


class GoogleCalendarBusyBlocksResponse(BaseModel):
    ok: bool = True
    data: List[GoogleCalendarBusyBlockItem]
