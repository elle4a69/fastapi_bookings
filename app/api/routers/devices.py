"""Authenticated, tenant-bound registration of push devices."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..deps import get_current_staff, get_current_tenant, get_current_user, get_db, get_verified_client
from ...core.security import decode_access_token
from ...models.client import Client
from ...models.notification import DeviceToken as DeviceTokenModel
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.notification import DeviceTokenCreate, DeviceTokenResponse

router = APIRouter(prefix="/api/v1/devices", tags=["devices"])


async def _device_principal(request: Request, tenant: Tenant = Depends(get_current_tenant),
                            db: Session = Depends(get_db)):
    """Resolve a single staff or client principal using existing auth contracts."""
    public_client_token = request.headers.get("X-Client-Token")
    x_token = request.headers.get("X-Token")
    authorization = request.headers.get("Authorization")
    if public_client_token:
        if x_token or authorization:
            raise HTTPException(status_code=400, detail="Use a single device identity")
        return await get_verified_client(request=request, tenant=tenant, db=db)
    bearer = None
    if authorization:
        parts = authorization.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise HTTPException(status_code=401, detail="Invalid access token")
        bearer = parts[1]
    if x_token and bearer and x_token != bearer:
        raise HTTPException(status_code=400, detail="Use a single device identity")
    token = bearer or x_token
    payload = decode_access_token(token) if token else None
    if payload and str(payload.get("role", "")).lower() == "client":
        return await get_verified_client(request=request, tenant=tenant, db=db)
    user = await get_current_user(request=request, x_token=x_token, authorization=authorization,
                                  tenant=tenant, db=db)
    user = await get_current_staff(current_user=user)
    if user.tenant_id != tenant.id:
        raise HTTPException(status_code=403, detail="Staff member does not belong to this tenant")
    return user


@router.post("/register", response_model=DeviceTokenResponse)
def register_device(device_in: DeviceTokenCreate,
                    tenant: Tenant = Depends(get_current_tenant),
                    principal = Depends(_device_principal),
                    db: Session = Depends(get_db)) -> dict:
    """Register a device only for its authenticated owner and tenant."""
    if not device_in.token.strip():
        raise HTTPException(status_code=422, detail="Device token is required")
    if isinstance(principal, User):
        if device_in.client_id is not None or device_in.user_id not in (None, principal.id):
            raise HTTPException(status_code=403, detail="Device identity does not match the authenticated user")
        user_id, client_id = principal.id, None
    elif isinstance(principal, Client):
        if device_in.user_id is not None or device_in.client_id not in (None, principal.id):
            raise HTTPException(status_code=403, detail="Device identity does not match the authenticated client")
        user_id, client_id = None, principal.id
    else:
        raise HTTPException(status_code=401, detail="Authentication required")
    token_record = db.query(DeviceTokenModel).filter(DeviceTokenModel.token == device_in.token).first()
    if token_record and (token_record.tenant_id != tenant.id or token_record.user_id != user_id
                         or token_record.client_id != client_id):
        raise HTTPException(status_code=403, detail="Device is registered to another identity")
    now = datetime.now(timezone.utc)
    if token_record is None:
        token_record = DeviceTokenModel(tenant_id=tenant.id, client_id=client_id, user_id=user_id,
                                        token=device_in.token, created_at=now)
        db.add(token_record)
    token_record.platform = device_in.platform
    token_record.device_id = device_in.device_id
    token_record.enabled = device_in.enabled
    token_record.last_seen_at = now
    token_record.updated_at = now
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Device registration changed; retry") from exc
    db.refresh(token_record)
    return {"ok": True, "data": token_record}
