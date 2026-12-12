"""Mobile / Android User App endpoints (/api/mobile/* + zero-APK-rebuild aliases)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..deps import DatabaseId, get_current_tenant, get_db
from ...core.config import settings
from ...core.security import create_access_token, decode_access_token, verify_password
from ...models.sms_account import SmsAccount
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.sms_arrival import ArrivalAcknowledgeResponse
from ...services.sms.arrival_event_broker import (
    arrival_event_broker,
    format_sse_event,
    format_sse_keepalive,
)
from ...services.sms.arrival_service import (
    ArrivalNotFoundError,
    ArrivalStateError,
    acknowledge_arrival as acknowledge_arrival_service,
)

router = APIRouter(tags=["mobile-app"])

SESSION_COOKIE_NAME = "assistant_ui_admin_session"
_SSE_KEEPALIVE_SECONDS = 15.0
_DEFAULT_ARRIVAL_SMS_KEYWORDS = ["arrived", "here", "outside", "lobby"]


class MobileLoginRequest(BaseModel):
    username: Optional[str] = None
    login: Optional[str] = None
    password: str


class MobileLoginResponse(BaseModel):
    authenticated: bool
    access_token: str
    token_type: str = "bearer"


class MobileLogoutResponse(BaseModel):
    ok: bool = True


class MobileAppConfigResponse(BaseModel):
    frontendBuildId: str
    arrivalTriggerSmsNumbers: list[str]
    arrivalTriggerSmsKeywords: list[str]
    newBookingChimeCount: int
    voiceCallEnabled: bool
    androidLatestVersionCode: int
    androidLatestVersionName: str
    androidApkUrl: str
    androidApkSha256: str


def _extract_raw_token(
    request: Request,
    x_token: Optional[str],
    authorization: Optional[str],
) -> Optional[str]:
    if isinstance(authorization, str) and authorization.strip():
        parts = authorization.strip().split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return authorization.strip()
    if isinstance(x_token, str) and x_token.strip():
        return x_token.strip()
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if isinstance(cookie_token, str) and cookie_token.strip():
        return cookie_token.strip()
    return None


async def get_current_mobile_user(
    request: Request,
    x_token: Optional[str] = Header(None, alias="X-Token"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> User:
    """Authenticate a mobile/Android user strictly within the resolved tenant.

    Accepts Authorization Bearer, X-Token, or HttpOnly cookie ``assistant_ui_admin_session``.
    Fails closed (401/403) on missing, invalid, expired, inactive, or cross-tenant tokens.
    """
    raw_token = _extract_raw_token(request, x_token, authorization)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    payload = decode_access_token(raw_token)
    if not payload or "sub" not in payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session token.",
        )

    try:
        user_id = int(payload["sub"])
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid session token subject.",
        ) from None

    token_tenant_id = payload.get("tenant_id")
    if token_tenant_id is None or int(token_tenant_id) != tenant.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Session token is not valid for the active tenant.",
        )

    user = (
        db.query(User)
        .filter(User.id == user_id, User.tenant_id == tenant.id)
        .first()
    )
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User not found in active tenant.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated.",
        )

    return user


def _is_https_request(request: Request) -> bool:
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    if forwarded_proto == "https":
        return True
    return request.url.scheme == "https"


def build_declarative_alert_envelope(
    event_type: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    """Convert an arrival broker event into a DeclarativeAlertEnvelope-compatible payload."""
    arrival_id = data.get("arrival_session_id") or data.get("arrival_id")
    booking_id = data.get("booking_id")

    titles = {
        "arrival_checked_in": "Customer Arrived",
        "arrival_acknowledged": "Arrival Acknowledged",
        "arrival_message": "Arrival Chat Message",
        "call_signal": "Arrival Call Signal",
    }
    bodies = {
        "arrival_checked_in": "A customer has checked in for their appointment.",
        "arrival_acknowledged": "An arrival alert has been acknowledged.",
        "arrival_message": "New message on an active arrival session.",
        "call_signal": "Incoming call signal on an active arrival session.",
    }

    ack_endpoint = (
        f"/api/mobile/arrivals/{arrival_id}/acknowledge"
        if arrival_id is not None
        else None
    )
    alert_id = (
        f"{event_type}:{arrival_id}"
        if arrival_id is not None
        else f"{event_type}:{int(datetime.now(timezone.utc).timestamp())}"
    )

    return {
        "alertId": alert_id,
        "eventType": event_type,
        "arrivalId": arrival_id,
        "bookingId": booking_id,
        "title": titles.get(event_type, "Operational Alert"),
        "body": bodies.get(event_type, "Operational event received."),
        "requiresAck": event_type == "arrival_checked_in",
        "ackEndpoint": ack_endpoint,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "payload": dict(data),
    }


@router.post("/api/mobile/auth/login", response_model=MobileLoginResponse)
@router.post("/api/auth/login", response_model=MobileLoginResponse)
async def mobile_login(
    body: MobileLoginRequest,
    request: Request,
    response: Response,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> MobileLoginResponse:
    """Authenticate an active user in the resolved tenant and issue HttpOnly cookie + JWT."""
    identifier = (body.username or body.login or "").strip()
    if not identifier or not body.password:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
        )

    user = (
        db.query(User)
        .filter(
            User.tenant_id == tenant.id,
            or_(User.login == identifier, User.email == identifier),
        )
        .first()
    )
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect credentials.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated.",
        )

    token = create_access_token(
        {
            "sub": str(user.id),
            "role": user.role,
            "provider_id": user.provider_id,
            "tenant_id": user.tenant_id,
        }
    )

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )

    return MobileLoginResponse(
        authenticated=True,
        access_token=token,
        token_type="bearer",
    )


@router.post("/api/mobile/auth/logout", response_model=MobileLogoutResponse)
@router.post("/api/auth/logout", response_model=MobileLogoutResponse)
async def mobile_logout(response: Response) -> MobileLogoutResponse:
    """Clear the mobile session cookie."""
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        samesite="lax",
    )
    return MobileLogoutResponse(ok=True)


@router.get("/api/mobile/app-config", response_model=MobileAppConfigResponse)
@router.get("/api/user/app-config", response_model=MobileAppConfigResponse)
async def get_mobile_app_config(
    tenant: Tenant = Depends(get_current_tenant),
    _user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> MobileAppConfigResponse:
    """Return tenant-scoped runtime configuration for the Android user app."""
    rows = (
        db.query(SmsAccount.sender_address)
        .filter(
            SmsAccount.tenant_id == tenant.id,
            SmsAccount.is_enabled.is_(True),
        )
        .order_by(SmsAccount.id.asc())
        .all()
    )
    sender_numbers = sorted(
        {
            addr.strip()
            for (addr,) in rows
            if isinstance(addr, str) and addr.strip()
        }
    )
    frontend_build_id = (
        os.getenv("FRONTEND_BUILD_ID", "").strip()
        or getattr(settings, "APP_ENV", "production")
    )

    return MobileAppConfigResponse(
        frontendBuildId=frontend_build_id,
        arrivalTriggerSmsNumbers=sender_numbers,
        arrivalTriggerSmsKeywords=list(_DEFAULT_ARRIVAL_SMS_KEYWORDS),
        newBookingChimeCount=2,
        voiceCallEnabled=True,
        androidLatestVersionCode=1,
        androidLatestVersionName="1.0.0",
        androidApkUrl="",
        androidApkSha256="",
    )


@router.get("/api/mobile/events")
@router.get("/api/user/events")
async def stream_mobile_events(
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    _user: User = Depends(get_current_mobile_user),
) -> StreamingResponse:
    """Tenant-scoped W3C SSE stream emitting DeclarativeAlertEnvelope frames."""
    tenant_id = tenant.id

    async def event_generator():
        async with arrival_event_broker.subscribe_tenant(tenant_id) as queue:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event_type, data = await asyncio.wait_for(
                        queue.get(), timeout=_SSE_KEEPALIVE_SECONDS
                    )
                except asyncio.TimeoutError:
                    yield format_sse_keepalive()
                    continue

                envelope = build_declarative_alert_envelope(event_type, data)
                yield format_sse_event(
                    event_type,
                    envelope,
                    event_id=envelope["alertId"],
                )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/api/mobile/arrivals/{arrival_id}/acknowledge",
    response_model=ArrivalAcknowledgeResponse,
    status_code=status.HTTP_200_OK,
)
async def mobile_acknowledge_arrival(
    arrival_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> ArrivalAcknowledgeResponse:
    """Acknowledge an arrived session for the active tenant from the mobile app."""
    try:
        mutation = acknowledge_arrival_service(
            db,
            tenant_id=tenant.id,
            arrival_id=arrival_id,
            actor_user_id=user.id,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival must be recorded before acknowledgement.",
        ) from None
    db.commit()
    return ArrivalAcknowledgeResponse(
        status="acknowledged" if mutation.changed else "already_acknowledged",
        acknowledged_at=mutation.scoped.session.acknowledged_at,
    )
