"""Google Calendar OAuth and outbound booking-mirror router for FastAPI Bookings.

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
from sqlalchemy import inspect, text
from sqlalchemy.orm import Session

from ..deps import get_current_admin, get_current_tenant, get_db
from ...core.config import settings
from ...models.google_calendar import (
    GoogleCalendarConnection,
)
from ...models.provider import Provider
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.google_calendar import (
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
    GoogleCalendarConfigError,
    GoogleCalendarStateError,
    GoogleCalendarSyncError,
    build_google_oauth_url,
    disconnect_google_calendar_connection,
    exchange_code_for_connection,
    is_google_calendar_configured,
    list_google_calendars,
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
    outbound_state = "paused"
    pending_count = error_count = unresolved_count = 0
    oldest_pending = None
    bind = db.get_bind()
    if bind.dialect.name != "postgresql":
        outbound_state = "unavailable"
    elif not inspect(bind).has_table("google_calendar_sync_queue"):
        outbound_state = "unavailable"
    else:
        if settings.GOOGLE_CALENDAR_OUTBOUND_DURABLE_ENABLED:
            healthy = db.execute(text("""SELECT coalesce((SELECT last_heartbeat_at > clock_timestamp()-interval '60 seconds'
                            FROM google_calendar_sync_maintenance WHERE name='worker_heartbeat'),false)""")).scalar_one()
            outbound_state = "enabled" if healthy else "unavailable"
        counts = db.execute(text("""SELECT count(*) FILTER (WHERE completed_generation < generation OR recheck_requested),
                                      count(*) FILTER (WHERE error_code IS NOT NULL),
                                      min(pending_since) FILTER (WHERE completed_generation < generation OR recheck_requested)
                               FROM google_calendar_sync_queue WHERE tenant_id=:tenant_id"""),
                            {"tenant_id": tenant.id}).one()
        pending_count, error_count, oldest_pending = counts
        unresolved_count = db.execute(text("""SELECT count(*) FROM google_calendar_sync_tombstones t
                  LEFT JOIN google_calendar_connections c ON c.id=t.connection_id AND c.tenant_id=t.tenant_id
                  WHERE t.tenant_id=:tenant_id AND c.id IS NULL"""), {"tenant_id": tenant.id}).scalar_one()
    if conn is None:
        return GoogleCalendarStatusResponse(
            ok=True,
            data=GoogleCalendarStatusData(
                configured=configured,
                connected=False,
                connection=None,
                busy_block_count=0,
                outbound_state=outbound_state,
                outbound_pending_count=pending_count,
                outbound_error_count=error_count,
                outbound_oldest_pending_at=oldest_pending,
                outbound_unresolved_count=unresolved_count,
            ),
        )

    return GoogleCalendarStatusResponse(
        ok=True,
        data=GoogleCalendarStatusData(
            configured=configured,
            connected=True,
            connection=GoogleCalendarConnectionMeta.model_validate(conn),
            busy_block_count=0,
            outbound_state=outbound_state,
            outbound_pending_count=pending_count,
            outbound_error_count=error_count,
            outbound_oldest_pending_at=oldest_pending,
            outbound_unresolved_count=unresolved_count,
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
            # Retain historically imported rows; they never constrain availability.
            conn.sync_token = None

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
    """Retired inbound action: never contacts Google or changes app availability."""
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Google Calendar availability import is no longer supported.",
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
    """Legacy overlay contract: Google never contributes app busy times."""
    return GoogleCalendarBusyBlocksResponse(ok=True, data=[])
