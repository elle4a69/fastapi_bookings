"""Authenticated, tenant-scoped Web Push (VAPID) subscription router."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Header, HTTPException, status
from sqlalchemy.orm import Session

from ..deps import get_current_admin, get_current_tenant, get_db
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.web_push import (
    VapidPublicKeyResponse,
    WebPushSubscribeRequest,
    WebPushSubscribeResponse,
    WebPushTestResponse,
    WebPushUnsubscribeRequest,
    WebPushUnsubscribeResponse,
)
from ...services.push.web_push_service import (
    WebPushUnavailableError,
    get_vapid_public_key,
    revoke_subscription,
    send_user_test_push,
    upsert_subscription,
)

router = APIRouter(tags=["web-push"])


@router.get(
    "/vapid-public-key",
    response_model=VapidPublicKeyResponse,
    status_code=status.HTTP_200_OK,
)
async def fetch_vapid_public_key(
    _tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
) -> VapidPublicKeyResponse:
    """Return the configured VAPID public key, or fail closed with 503."""

    try:
        public_key = get_vapid_public_key()
    except WebPushUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
    return VapidPublicKeyResponse(public_key=public_key)


@router.post(
    "/subscribe",
    response_model=WebPushSubscribeResponse,
    status_code=status.HTTP_201_CREATED,
)
async def subscribe_web_push(
    payload: WebPushSubscribeRequest,
    user_agent: str | None = Header(default=None, alias="User-Agent"),
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> WebPushSubscribeResponse:
    """Persist or reactivate an authenticated browser Web Push subscription."""

    try:
        sub = upsert_subscription(
            db,
            tenant_id=tenant.id,
            user_id=admin.id,
            endpoint=payload.endpoint,
            p256dh=payload.keys.p256dh,
            auth=payload.keys.auth,
            user_agent=payload.user_agent or user_agent,
        )
    except WebPushUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    db.commit()
    db.refresh(sub)
    return WebPushSubscribeResponse.model_validate(sub)


@router.delete(
    "/subscribe",
    response_model=WebPushUnsubscribeResponse,
    status_code=status.HTTP_200_OK,
)
async def unsubscribe_web_push(
    payload: WebPushUnsubscribeRequest,
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> WebPushUnsubscribeResponse:
    """Revoke a Web Push subscription owned by the authenticated staff user."""

    try:
        revoked = revoke_subscription(
            db,
            tenant_id=tenant.id,
            user_id=admin.id,
            endpoint=payload.endpoint,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    db.commit()
    return WebPushUnsubscribeResponse(revoked=revoked)


@router.post(
    "/test",
    response_model=WebPushTestResponse,
    status_code=status.HTTP_200_OK,
)
async def send_test_push(
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> WebPushTestResponse:
    """Send a PII-free structural test notification to the current user."""

    try:
        result = await send_user_test_push(
            db,
            tenant_id=tenant.id,
            user_id=admin.id,
        )
    except WebPushUnavailableError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
    except LookupError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from None

    db.commit()
    return WebPushTestResponse(
        attempted=result.attempted,
        sent=result.sent,
        deactivated=result.deactivated,
        failed=result.failed,
    )
