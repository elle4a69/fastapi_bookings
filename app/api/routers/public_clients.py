"""Public client portal endpoints.

Register, login, and profile lookup/update endpoints. Password reset delivery
and tenant legal terms fail closed with HTTP 501 until implemented.
"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Header, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from ..deps import get_db, get_current_staff, get_current_tenant, get_current_client
from ...models.tenant import Tenant
from ...core.security import create_access_token, decode_access_token, get_password_hash, verify_password
from ...models.client import Client as ClientModel
from ...services.sms.transports.base import normalize_sms_destination
from ...schemas.client import (
    ClientAuthResponse,
    ClientCreate,
    ClientResponse,
    PublicSelfProfileResponse,
    ClientIdentifyResponse,
    ClientIdentifyData,
    ClientIdentifyInput,
    PublicClientLogin,
    PublicClientProfileUpdate,
    PublicClientRegister,
)


router = APIRouter(prefix="/api/public/clients", tags=["public-clients"])


async def get_public_client_from_token(
    x_client_token: str | None = Header(default=None, alias="X-Client-Token"),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> ClientModel:
    """Use the same phone-bound portal session for public profile access."""
    return await get_current_client(x_token=x_client_token, db=db, tenant=tenant)


@router.post("", response_model=ClientResponse)
def create_public_client_contact(
    client_in: ClientCreate,
    tenant: Tenant = Depends(get_current_tenant),
    staff = Depends(get_current_staff),
    db: Session = Depends(get_db),
) -> dict:
    """Create a contact only for authenticated staff of this tenant."""
    if staff.tenant_id != tenant.id:
        raise HTTPException(status_code=403, detail="Staff member does not belong to this tenant")
    client = ClientModel(
        tenant_id=tenant.id,
        **client_in.model_dump(exclude={"name"})
    )
    db.add(client)
    db.commit()
    db.refresh(client)
    return {"ok": True, "data": client}


@router.post("/identify", response_model=ClientIdentifyResponse)
def identify_or_create_client(
    payload: ClientIdentifyInput,
    tenant: Tenant = Depends(get_current_tenant),
    staff = Depends(get_current_staff),
    db: Session = Depends(get_db),
) -> dict:
    """Resolve a tenant client for authenticated staff without exposing contact details."""
    if staff.tenant_id != tenant.id:
        raise HTTPException(status_code=403, detail="Staff member does not belong to this tenant")
    phone = (payload.phone or "").strip()
    email = (payload.email or "").strip().lower()
    if not phone and not email:
        raise HTTPException(status_code=400, detail="Supply phone or email")
    matched = {}
    if phone:
        phone = normalize_sms_destination(phone)
        if not phone:
            raise HTTPException(status_code=400, detail="Invalid phone number")
        for row in db.query(ClientModel).filter(
            ClientModel.tenant_id == tenant.id, ClientModel.phone.is_not(None),
            ClientModel.deleted_at.is_(None),
        ).yield_per(500):
            if normalize_sms_destination(row.phone) == phone:
                matched[row.id] = row
                if len(matched) > 1:
                    break
    if email:
        for row in db.query(ClientModel).filter(
            func.lower(ClientModel.email) == email, ClientModel.tenant_id == tenant.id,
            ClientModel.deleted_at.is_(None),
        ).limit(2).all():
            matched[row.id] = row
    if len(matched) > 1:
        raise HTTPException(status_code=409, detail="Client identity is ambiguous; staff review is required")
    client = next(iter(matched.values()), None)
    created = client is None
    if created:
        client = ClientModel(tenant_id=tenant.id, phone=phone or None, email=email or None, active=True)
        db.add(client)
        db.commit()
        db.refresh(client)
    return {"ok": True, "data": ClientIdentifyData(id=client.id, created=created)}


@router.post("/register", response_model=ClientAuthResponse)
def register_client(
    client_in: PublicClientRegister,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> dict:
    """Retired because a password did not prove ownership of a phone."""
    raise HTTPException(status_code=410, detail="Use verified mobile sign-in")

@router.post("/login", response_model=ClientAuthResponse)
def login_client(
    login: PublicClientLogin,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> dict:
    """Retired because legacy passwords may have been set without phone proof."""
    raise HTTPException(status_code=410, detail="Use verified mobile sign-in")

@router.get("/me", response_model=PublicSelfProfileResponse)
def get_my_profile(client: ClientModel = Depends(get_public_client_from_token)) -> dict:
    """Return the current public client profile."""
    return {"ok": True, "data": client}


@router.put("/me", response_model=PublicSelfProfileResponse)
def update_my_profile(
    profile_in: PublicClientProfileUpdate,
    db: Session = Depends(get_db),
    client: ClientModel = Depends(get_public_client_from_token),
) -> dict:
    """Update non-identity details; phone changes require a future verified flow."""
    if "phone" in profile_in.model_fields_set:
        raise HTTPException(status_code=403, detail="Phone changes require verification")
    for field, value in profile_in.model_dump(exclude_unset=True, exclude={"name", "phone"}).items():
        setattr(client, field, value)
    db.commit()
    db.refresh(client)
    return {"ok": True, "data": client}


@router.post("/password-reset/request")
def request_password_reset(
    login: PublicClientLogin,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db)
) -> dict:
    """Password reset delivery is not implemented; fail closed with HTTP 501."""
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="Password reset delivery is not implemented.",
    )


@router.get("/terms")
def get_client_terms() -> dict:
    """Tenant legal terms and policies are not implemented; fail closed with HTTP 501."""
    raise HTTPException(
        status_code=status.HTTP_501_NOT_IMPLEMENTED,
        detail="Tenant legal terms and policies are not implemented.",
    )
