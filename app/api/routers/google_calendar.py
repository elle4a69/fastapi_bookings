"""Google Calendar OAuth 2-way sync router for FastAPI Bookings.

Exposes tenant-scoped admin integration endpoints under
``/api/admin/integrations/google-calendar/*`` and the signed-state OAuth2
callback endpoint at ``/api/integrations/google-calendar/callback``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from ..deps import get_current_admin, get_current_tenant, get_db
from ...models.google_calendar import (
    GoogleCalendarBusyBlock,
    GoogleCalendarConnection,
)
from ...models.provider import Provider
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.google_calendar import (
    GoogleCalendarBusyBlockItem,
    GoogleCalendarBusyBlocksResponse,
    GoogleCalendarConnectData,
    GoogleCalendarConnectRequest,
    GoogleCalendarConnectResponse,
    GoogleCalendarConnectionMeta,
    GoogleCalendarDisconnectData,
    GoogleCalendarDisconnectResponse,
    GoogleCalendarItem,
    GoogleCalendarListResponse,
    GoogleCalendarSettingsResponse,
    GoogleCalendarSettingsUpdate,
    GoogleCalendarStatusData,
    GoogleCalendarStatusResponse,
    GoogleCalendarSyncNowData,
    GoogleCalendarSyncNowResponse,
)
from ...services.calendar.google_calendar_service import (
    GCAL_BUSY_SUMMARY,
    GoogleCalendarConfigError,
    GoogleCalendarStateError,
    GoogleCalendarSyncError,
    build_google_oauth_url,
    disconnect_google_calendar_connection,
    exchange_code_for_connection,
    is_google_calendar_configured,
    list_google_calendars,
    pull_google_calendar_busy_blocks,
    resolve_redirect_uri,
    validate_return_origin,
    verify_oauth_state,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["google-calendar-integration"])


def _get_tenant_connection(
    db: Session,
    tenant_id: int,
    provider_id: Optional[int] = None,
) -> Optional[GoogleCalendarConnection]:
    query = db.query(GoogleCalendarConnection).filter(
        GoogleCalendarConnection.tenant_id == tenant_id
    )
    if provider_id is not None:
        return query.filter(GoogleCalendarConnection.provider_id == provider_id).first()
    # Prefer tenant-wide connection (provider_id IS NULL), else first tenant connection
    tenant_wide = query.filter(GoogleCalendarConnection.provider_id.is_(None)).first()
    if tenant_wide is not None:
        return tenant_wide
    return query.order_by(GoogleCalendarConnection.id.asc()).first()


def _extract_candidate_origin(request: Request) -> Optional[str]:
    origin_hdr = (request.headers.get("origin") or "").strip()
    if origin_hdr:
        return origin_hdr
    fwd_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    if fwd_host:
        fwd_proto = (
            (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
            or request.url.scheme
            or "https"
        )
        return f"{fwd_proto}://{fwd_host}"
    return None


def _build_callback_redirect_url(
    return_origin: Optional[str],
    *,
    status_param: str,
    reason: Optional[str] = None,
) -> str:
    base_path = f"/admin/settings/business?gcal={status_param}"
    if reason:
        base_path = f"{base_path}&reason={reason}"
    if return_origin:
        return f"{return_origin.rstrip('/')}{base_path}"
    return base_path


@router.get(
    "/api/admin/integrations/google-calendar/status",
    response_model=GoogleCalendarStatusResponse,
)
def get_google_calendar_status(
    provider_id: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_admin),
) -> GoogleCalendarStatusResponse:
    """Return Google Calendar OAuth configuration and connection status for the active tenant."""
    configured = is_google_calendar_configured()
    conn = _get_tenant_connection(db, tenant.id, provider_id=provider_id)
    if conn is None:
        return GoogleCalendarStatusResponse(
            ok=True,
            data=GoogleCalendarStatusData(
                configured=configured,
                connected=False,
                connection=None,
                busy_block_count=0,
            ),
        )

    busy_count = (
        db.query(GoogleCalendarBusyBlock)
        .filter(
            GoogleCalendarBusyBlock.tenant_id == tenant.id,
            GoogleCalendarBusyBlock.connection_id == conn.id,
        )
        .count()
    )
    return GoogleCalendarStatusResponse(
        ok=True,
        data=GoogleCalendarStatusData(
            configured=configured,
            connected=True,
            connection=GoogleCalendarConnectionMeta.model_validate(conn),
            busy_block_count=busy_count,
        ),
    )


@router.post(
    "/api/admin/integrations/google-calendar/connect",
    response_model=GoogleCalendarConnectResponse,
)
def connect_google_calendar(
    request: Request,
    payload: Optional[GoogleCalendarConnectRequest] = None,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_admin),
) -> GoogleCalendarConnectResponse:
    """Generate a signed Google OAuth2 consent URL for the active tenant."""
    if not is_google_calendar_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google Calendar OAuth is not configured on this server.",
        )

    provider_id = payload.provider_id if payload is not None else None
    if provider_id is not None:
        prov = (
            db.query(Provider)
            .filter(Provider.id == provider_id, Provider.tenant_id == tenant.id)
            .first()
        )
        if prov is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Provider not found for this tenant.",
            )

    candidate_origin = _extract_candidate_origin(request)
    validated_origin: Optional[str] = None
    if candidate_origin:
        validated_origin = validate_return_origin(
            candidate_origin,
            tenant_subdomain=getattr(tenant, "subdomain", None),
        )
        if validated_origin is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Untrusted return origin for Google Calendar OAuth.",
            )

    try:
        redirect_uri = resolve_redirect_uri(str(request.base_url))
        auth_url = build_google_oauth_url(
            tenant_id=tenant.id,
            user_id=current_user.id,
            provider_id=provider_id,
            return_origin=validated_origin,
            redirect_uri=redirect_uri,
        )
    except GoogleCalendarConfigError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
    except GoogleCalendarStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=str(exc),
        ) from None

    return GoogleCalendarConnectResponse(
        ok=True,
        data=GoogleCalendarConnectData(auth_url=auth_url),
    )


@router.get("/api/integrations/google-calendar/callback")
def google_calendar_oauth_callback(
    request: Request,
    code: Optional[str] = Query(default=None),
    state: Optional[str] = Query(default=None),
    error: Optional[str] = Query(default=None),
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Handle Google OAuth2 callback, verify signed HMAC state, persist connection, and redirect."""
    verified_return_origin: Optional[str] = None

    if state:
        try:
            state_payload = verify_oauth_state(state)
            tenant_id = int(state_payload["tenant_id"])
            tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
            raw_origin = state_payload.get("return_origin")
            if raw_origin:
                verified_return_origin = validate_return_origin(
                    raw_origin,
                    tenant_subdomain=getattr(tenant, "subdomain", None) if tenant else None,
                )
        except GoogleCalendarStateError:
            return RedirectResponse(
                url=_build_callback_redirect_url(
                    None, status_param="error", reason="invalid_state"
                ),
                status_code=status.HTTP_302_FOUND,
            )
    else:
        return RedirectResponse(
            url=_build_callback_redirect_url(
                None, status_param="error", reason="missing_state"
            ),
            status_code=status.HTTP_302_FOUND,
        )

    if error:
        return RedirectResponse(
            url=_build_callback_redirect_url(
                verified_return_origin, status_param="error", reason="oauth_denied"
            ),
            status_code=status.HTTP_302_FOUND,
        )

    if not code:
        return RedirectResponse(
            url=_build_callback_redirect_url(
                verified_return_origin, status_param="error", reason="missing_code"
            ),
            status_code=status.HTTP_302_FOUND,
        )

    if not is_google_calendar_configured():
        return RedirectResponse(
            url=_build_callback_redirect_url(
                verified_return_origin, status_param="error", reason="not_configured"
            ),
            status_code=status.HTTP_302_FOUND,
        )

    try:
        redirect_uri = resolve_redirect_uri(str(request.base_url))
        exchange_code_for_connection(
            db,
            code=code,
            state=state,
            redirect_uri=redirect_uri,
        )
    except GoogleCalendarStateError:
        return RedirectResponse(
            url=_build_callback_redirect_url(
                None, status_param="error", reason="invalid_state"
            ),
            status_code=status.HTTP_302_FOUND,
        )
    except GoogleCalendarConfigError:
        return RedirectResponse(
            url=_build_callback_redirect_url(
                verified_return_origin, status_param="error", reason="not_configured"
            ),
            status_code=status.HTTP_302_FOUND,
        )
    except GoogleCalendarSyncError as exc:
        logger.warning("Google Calendar OAuth callback exchange failed: %s", exc)
        return RedirectResponse(
            url=_build_callback_redirect_url(
                verified_return_origin, status_param="error", reason="exchange_failed"
            ),
            status_code=status.HTTP_302_FOUND,
        )
    except Exception as exc:
        logger.warning("Unexpected Google Calendar OAuth callback failure: %s", exc)
        return RedirectResponse(
            url=_build_callback_redirect_url(
                verified_return_origin, status_param="error", reason="unexpected_error"
            ),
            status_code=status.HTTP_302_FOUND,
        )

    return RedirectResponse(
        url=_build_callback_redirect_url(
            verified_return_origin, status_param="connected"
        ),
        status_code=status.HTTP_302_FOUND,
    )


@router.get(
    "/api/admin/integrations/google-calendar/calendars",
    response_model=GoogleCalendarListResponse,
)
def get_google_calendars(
    provider_id: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_admin),
) -> GoogleCalendarListResponse:
    """List Google Calendars accessible by the tenant's connected Google account."""
    if not is_google_calendar_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google Calendar OAuth is not configured on this server.",
        )

    conn = _get_tenant_connection(db, tenant.id, provider_id=provider_id)
    if conn is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Google Calendar is not connected for this tenant.",
        )

    try:
        items = list_google_calendars(db, conn)
    except GoogleCalendarSyncError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from None

    return GoogleCalendarListResponse(
        ok=True,
        data=[GoogleCalendarItem(**item) for item in items],
    )


@router.put(
    "/api/admin/integrations/google-calendar/settings",
    response_model=GoogleCalendarSettingsResponse,
)
def update_google_calendar_settings(
    payload: GoogleCalendarSettingsUpdate,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_admin),
) -> GoogleCalendarSettingsResponse:
    """Update selected calendar_id or sync_enabled for the tenant's Google Calendar connection."""
    conn = _get_tenant_connection(db, tenant.id, provider_id=payload.provider_id)
    if conn is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Google Calendar is not connected for this tenant.",
        )

    if payload.calendar_id is not None and payload.calendar_id.strip():
        new_cal_id = payload.calendar_id.strip()
        if new_cal_id != conn.calendar_id:
            conn.calendar_id = new_cal_id
            conn.sync_token = None
            db.query(GoogleCalendarBusyBlock).filter(
                GoogleCalendarBusyBlock.connection_id == conn.id
            ).delete(synchronize_session=False)

    if payload.sync_enabled is not None:
        conn.sync_enabled = payload.sync_enabled

    conn.updated_at = datetime.now(timezone.utc)
    db.commit()
    db.refresh(conn)

    return GoogleCalendarSettingsResponse(
        ok=True,
        data=GoogleCalendarConnectionMeta.model_validate(conn),
    )


@router.post(
    "/api/admin/integrations/google-calendar/sync-now",
    response_model=GoogleCalendarSyncNowResponse,
)
def trigger_google_calendar_sync_now(
    provider_id: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_admin),
) -> GoogleCalendarSyncNowResponse:
    """Trigger an immediate inbound pull of Google Calendar busy blocks."""
    if not is_google_calendar_configured():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Google Calendar OAuth is not configured on this server.",
        )

    conn = _get_tenant_connection(db, tenant.id, provider_id=provider_id)
    if conn is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Google Calendar is not connected for this tenant.",
        )

    try:
        result = pull_google_calendar_busy_blocks(db, conn)
    except GoogleCalendarSyncError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from None

    db.refresh(conn)
    return GoogleCalendarSyncNowResponse(
        ok=True,
        data=GoogleCalendarSyncNowData(
            pulled=result["pulled"],
            deleted=result["deleted"],
            full_resync=result["full_resync"],
            last_synced_at=conn.last_synced_at,
            skipped_locked=result.get("skipped_locked", False),
        ),
    )


@router.delete(
    "/api/admin/integrations/google-calendar/disconnect",
    response_model=GoogleCalendarDisconnectResponse,
)
def disconnect_google_calendar(
    provider_id: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_admin),
) -> GoogleCalendarDisconnectResponse:
    """Revoke Google OAuth token (best-effort) and cascade-delete connection, links, and busy blocks."""
    conn = _get_tenant_connection(db, tenant.id, provider_id=provider_id)
    if conn is None:
        return GoogleCalendarDisconnectResponse(
            ok=True,
            data=GoogleCalendarDisconnectData(disconnected=True),
        )

    disconnect_google_calendar_connection(db, conn)
    return GoogleCalendarDisconnectResponse(
        ok=True,
        data=GoogleCalendarDisconnectData(disconnected=True),
    )


@router.get(
    "/api/admin/integrations/google-calendar/busy-blocks",
    response_model=GoogleCalendarBusyBlocksResponse,
)
def get_google_calendar_busy_blocks(
    start: Optional[datetime] = Query(default=None),
    end: Optional[datetime] = Query(default=None),
    provider_id: Optional[int] = Query(default=None),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_admin),
) -> GoogleCalendarBusyBlocksResponse:
    """Return active inbound Google Calendar busy blocks for the tenant's admin calendar."""
    query = (
        db.query(GoogleCalendarBusyBlock)
        .join(
            GoogleCalendarConnection,
            GoogleCalendarBusyBlock.connection_id == GoogleCalendarConnection.id,
        )
        .filter(
            GoogleCalendarBusyBlock.tenant_id == tenant.id,
            GoogleCalendarConnection.tenant_id == tenant.id,
            GoogleCalendarConnection.sync_enabled.is_(True),
        )
    )

    if provider_id is not None:
        query = query.filter(
            (GoogleCalendarBusyBlock.provider_id == provider_id)
            | (GoogleCalendarBusyBlock.provider_id.is_(None))
        )

    if start is not None:
        start_utc = (
            start.replace(tzinfo=timezone.utc)
            if start.tzinfo is None
            else start.astimezone(timezone.utc)
        )
        query = query.filter(GoogleCalendarBusyBlock.end_time > start_utc)

    if end is not None:
        end_utc = (
            end.replace(tzinfo=timezone.utc)
            if end.tzinfo is None
            else end.astimezone(timezone.utc)
        )
        query = query.filter(GoogleCalendarBusyBlock.start_time < end_utc)

    rows = query.order_by(GoogleCalendarBusyBlock.start_time.asc()).all()
    items = [
        GoogleCalendarBusyBlockItem(
            id=row.id,
            connection_id=row.connection_id,
            provider_id=row.provider_id,
            google_event_id=row.google_event_id,
            summary=row.summary or GCAL_BUSY_SUMMARY,
            start_time=row.start_time,
            end_time=row.end_time,
            is_all_day=bool(row.is_all_day),
        )
        for row in rows
    ]
    return GoogleCalendarBusyBlocksResponse(ok=True, data=items)
