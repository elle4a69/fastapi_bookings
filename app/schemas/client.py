"""Pydantic schemas for clients."""

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


class ClientBase(BaseModel):
    name: Optional[str] = Field(None, description="Client's full name")
    email: Optional[str] = Field(None, description="Client's email address")
    phone: Optional[str] = Field(None, description="Client's phone number")
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postcode: Optional[str] = None
    country: Optional[str] = None
    timezone: Optional[str] = None
    accepts_marketing: bool = False
    notes: Optional[str] = None
    active: bool = True
    management_approval_required: bool = False
    restriction_reason: Optional[str] = None
    restricted_by_id: Optional[int] = None
    restricted_at: Optional[datetime] = None
    restriction_cleared_by_id: Optional[int] = None
    restriction_cleared_at: Optional[datetime] = None


class ClientCreate(ClientBase):
    pass


class PublicClientRegister(BaseModel):
    name: Optional[str] = None
    email: str
    phone: Optional[str] = None
    password: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postcode: Optional[str] = None
    country: Optional[str] = None
    timezone: Optional[str] = None
    accepts_marketing: bool = False
    accept_terms: bool = False
    accept_privacy: bool = False


class PublicClientLogin(BaseModel):
    email: str
    password: Optional[str] = None


class PublicClientProfileUpdate(BaseModel):
    name: Optional[str] = None
    phone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postcode: Optional[str] = None
    country: Optional[str] = None
    timezone: Optional[str] = None
    accepts_marketing: Optional[bool] = None


class ClientUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postcode: Optional[str] = None
    country: Optional[str] = None
    timezone: Optional[str] = None
    accepts_marketing: Optional[bool] = None
    notes: Optional[str] = None
    active: Optional[bool] = None
    management_approval_required: Optional[bool] = None
    restriction_reason: Optional[str] = None
    restricted_by_id: Optional[int] = None
    restricted_at: Optional[datetime] = None
    restriction_cleared_by_id: Optional[int] = None
    restriction_cleared_at: Optional[datetime] = None


class ClientInDBBase(ClientBase):
    id: int
    created_at: datetime
    terms_accepted_at: Optional[datetime] = None
    privacy_accepted_at: Optional[datetime] = None
    model_config = ConfigDict(from_attributes=True)


class Client(ClientInDBBase):
    pass


class PublicSelfProfile(BaseModel):
    id: int
    tenant_id: int
    email: Optional[str] = None
    phone: Optional[str] = None
    address_line1: Optional[str] = None
    address_line2: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    postcode: Optional[str] = None
    country: Optional[str] = None
    timezone: Optional[str] = None
    accepts_marketing: bool = False
    model_config = ConfigDict(from_attributes=True)


class PublicSelfProfileResponse(BaseModel):
    ok: bool
    data: PublicSelfProfile


class ClientAuthResponse(BaseModel):
    ok: bool
    data: dict


class ClientListResponse(BaseModel):
    ok: bool
    data: list[Client]
    meta: dict


class ClientResponse(BaseModel):
    ok: bool
    data: Client


class ClientIdentifyInput(BaseModel):
    phone: Optional[str] = None
    email: Optional[str] = None


class ClientIdentifyData(BaseModel):
    id: int
    created: bool


class ClientIdentifyResponse(BaseModel):
    ok: bool
    data: ClientIdentifyData