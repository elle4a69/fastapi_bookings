"""Pydantic contracts for authenticated Web Push (VAPID) subscriptions."""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class VapidPublicKeyResponse(BaseModel):
    public_key: str


class WebPushSubscriptionKeys(BaseModel):
    p256dh: str = Field(..., min_length=1, max_length=255)
    auth: str = Field(..., min_length=1, max_length=255)


class WebPushSubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=8, max_length=2048)
    keys: WebPushSubscriptionKeys
    user_agent: Optional[str] = Field(default=None, max_length=255)


class WebPushSubscribeResponse(BaseModel):
    id: int
    is_active: bool
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class WebPushUnsubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=8, max_length=2048)


class WebPushUnsubscribeResponse(BaseModel):
    revoked: bool


class WebPushTestResponse(BaseModel):
    attempted: int
    sent: int
    deactivated: int
    failed: int
