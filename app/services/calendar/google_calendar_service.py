"""Per-tenant Google Calendar OAuth 2-way sync service.

Provides:
- Signed HMAC-SHA256 OAuth state tokens with allowlisted multi-tenant return_origin
- OAuth2 authorization URL generation, code exchange, and refresh-token rotation
- Outbound booking push (create / update / reschedule / cancel / no_show) with
  FastAPI BackgroundTasks helper and fail-safe booking-commit isolation
- Inbound incremental syncToken pull with 410 Gone full-resync recovery,
  echo-loop suppression (fb_booking_id), transparent/cancelled filtering,
  zero-PII fixed summary ("Google Calendar Busy"), UTC storage, and atomic
  per-connection multi-worker sync leases
- Periodic 5-minute background worker loop for active connections
"""

from __future__ import annotations

import asyncio
import base64
from datetime import date, datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx
import sqlalchemy as sa
from sqlalchemy.orm import Session

from ...core.config import settings
from ...db.database import SessionLocal
from ...models.booking import Booking
from ...models.google_calendar import (
    GoogleCalendarBusyBlock,
    GoogleCalendarConnection,
    GoogleCalendarEventLink,
)
from ...models.tenant import Tenant

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GOOGLE_CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"

GOOGLE_CALENDAR_SCOPES = (
    "https://www.googleapis.com/auth/calendar.events "
    "https://www.googleapis.com/auth/calendar.readonly "
    "openid email"
)

GCAL_BUSY_SUMMARY = "Google Calendar Busy"
GCAL_HTTP_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=3.0)
GCAL_SYNC_LEASE_SECONDS = 120

_DNS_HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


class GoogleCalendarConfigError(RuntimeError):
    """Raised when Google Calendar OAuth server credentials are not configured."""


class GoogleCalendarStateError(ValueError):
    """Raised when an OAuth CSRF state token is missing, malformed, tampered, or expired."""


class GoogleCalendarSyncError(RuntimeError):
    """Raised when a Google Calendar OAuth or Calendar API operation fails."""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_google_calendar_configured() -> bool:
    """Return True iff both GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET are non-blank."""
    return bool(
        (settings.GOOGLE_CLIENT_ID or "").strip()
        and (settings.GOOGLE_CLIENT_SECRET or "").strip()
    )


def _require_configured() -> tuple[str, str]:
    client_id = (settings.GOOGLE_CLIENT_ID or "").strip()
    client_secret = (settings.GOOGLE_CLIENT_SECRET or "").strip()
    if not client_id or not client_secret:
        raise GoogleCalendarConfigError(
            "Google Calendar OAuth is not configured on this server."
        )
    return client_id, client_secret


def resolve_redirect_uri(request_base_url: Optional[str] = None) -> str:
    """Resolve the OAuth2 callback redirect URI, failing closed if none can be derived."""
    explicit = (settings.GOOGLE_CALENDAR_REDIRECT_URI or "").strip()
    if explicit:
        return explicit
    public_base = (settings.PUBLIC_BASE_URL or "").strip()
    if public_base:
        return f"{public_base.rstrip('/')}/api/integrations/google-calendar/callback"
    if request_base_url and request_base_url.strip():
        return f"{request_base_url.strip().rstrip('/')}/api/integrations/google-calendar/callback"
    raise GoogleCalendarConfigError(
        "Google Calendar redirect URI could not be resolved."
    )


def _normalize_origin(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().rstrip("/")
    if not cleaned:
        return None
    try:
        parsed = urlparse(cleaned)
    except Exception:
        return None
    if parsed.scheme not in ("http", "https"):
        return None
    if not parsed.hostname or parsed.username or parsed.password:
        return None
    if parsed.path not in ("", "/") or parsed.params or parsed.query or parsed.fragment:
        return None
    host = parsed.hostname.lower()
    if not _DNS_HOST_RE.match(host):
        return None
    port_suffix = f":{parsed.port}" if parsed.port is not None else ""
    return f"{parsed.scheme}://{host}{port_suffix}"


def validate_return_origin(
    candidate: Optional[str],
    *,
    tenant_subdomain: Optional[str] = None,
) -> Optional[str]:
    """Validate and canonicalize a post-OAuth return origin against strict allowlists.

    Allowlists:
    1. Configured FRONTEND_ORIGINS (and PUBLIC_BASE_URL origin if set)
    2. Localhost development hosts (localhost, 127.0.0.1, *.localhost)
    3. Tenant subdomain hosts ({tenant_subdomain}.*)

    Returns canonical ``scheme://host[:port]`` if allowlisted, else ``None``.
    """
    normalized = _normalize_origin(candidate)
    if not normalized:
        return None

    parsed = urlparse(normalized)
    host = (parsed.hostname or "").lower()

    allowed_origins: set[str] = set()
    for entry in (settings.FRONTEND_ORIGINS or "").split(","):
        norm_entry = _normalize_origin(entry)
        if norm_entry:
            allowed_origins.add(norm_entry)
    public_base = (settings.PUBLIC_BASE_URL or "").strip()
    if public_base:
        p = urlparse(public_base)
        if p.scheme in ("http", "https") and p.hostname:
            port_suffix = f":{p.port}" if p.port is not None else ""
            norm_pub = _normalize_origin(f"{p.scheme}://{p.hostname}{port_suffix}")
            if norm_pub:
                allowed_origins.add(norm_pub)

    if normalized in allowed_origins:
        return normalized

    if host in ("localhost", "127.0.0.1") or host.endswith(".localhost"):
        return normalized

    clean_sub = (tenant_subdomain or "").strip().lower()
    if clean_sub and _DNS_HOST_RE.match(clean_sub):
        if host.startswith(f"{clean_sub}.") and len(host) > len(clean_sub) + 1:
            return normalized

    return None


def _state_hmac_key() -> bytes:
    secret = (settings.SECRET_KEY or "").strip()
    if not secret:
        raise GoogleCalendarStateError(
            "SECRET_KEY must be configured to sign Google Calendar OAuth state."
        )
    return f"gcal-oauth-state-v1:{secret}".encode("utf-8")


def build_oauth_state(
    tenant_id: int,
    user_id: int,
    provider_id: Optional[int] = None,
    return_origin: Optional[str] = None,
    ttl_seconds: int = 600,
) -> str:
    """Create a signed HMAC-SHA256 OAuth CSRF state token."""
    payload = {
        "tenant_id": int(tenant_id),
        "user_id": int(user_id),
        "provider_id": int(provider_id) if provider_id is not None else None,
        "return_origin": return_origin,
        "exp": int(time.time()) + int(ttl_seconds),
        "nonce": secrets.token_urlsafe(16),
    }
    raw_json = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    encoded = base64.urlsafe_b64encode(raw_json).decode("ascii")
    sig = hmac.new(_state_hmac_key(), encoded.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{encoded}.{sig}"


def verify_oauth_state(state: str) -> Dict[str, Any]:
    """Verify HMAC signature and expiry of an OAuth state token. Fails closed."""
    if not state or not isinstance(state, str) or "." not in state:
        raise GoogleCalendarStateError("Missing or malformed OAuth state token.")
    parts = state.split(".", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise GoogleCalendarStateError("Malformed OAuth state token.")
    encoded, provided_sig = parts
    expected_sig = hmac.new(
        _state_hmac_key(), encoded.encode("ascii"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(provided_sig, expected_sig):
        raise GoogleCalendarStateError("Invalid OAuth state signature.")
    try:
        decoded = json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")).decode("utf-8"))
    except Exception as exc:
        raise GoogleCalendarStateError("Corrupted OAuth state payload.") from exc
    if not isinstance(decoded, dict):
        raise GoogleCalendarStateError("Invalid OAuth state payload.")
    exp = decoded.get("exp")
    if not isinstance(exp, int) or exp <= int(time.time()):
        raise GoogleCalendarStateError("OAuth state token has expired.")
    if not isinstance(decoded.get("tenant_id"), int) or not isinstance(decoded.get("user_id"), int):
        raise GoogleCalendarStateError("OAuth state token missing tenant or user scope.")
    return decoded


def build_google_oauth_url(
    *,
    tenant_id: int,
    user_id: int,
    provider_id: Optional[int] = None,
    return_origin: Optional[str] = None,
    redirect_uri: str,
) -> str:
    """Build the Google OAuth2 authorization consent URL with signed state."""
    client_id, _ = _require_configured()
    state = build_oauth_state(
        tenant_id=tenant_id,
        user_id=user_id,
        provider_id=provider_id,
        return_origin=return_origin,
    )
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "true",
        "scope": GOOGLE_CALENDAR_SCOPES,
        "state": state,
    }
    return f"{GOOGLE_AUTH_URL}?{urlencode(params)}"


def _get_client(http_client: Optional[httpx.Client]) -> tuple[httpx.Client, bool]:
    if http_client is not None:
        return http_client, False
    return httpx.Client(timeout=GCAL_HTTP_TIMEOUT), True


def _fetch_google_account_email(
    client: httpx.Client, access_token: str
) -> str:
    headers = {"Authorization": f"Bearer {access_token}"}
    try:
        resp = client.get(GOOGLE_USERINFO_URL, headers=headers)
        if resp.status_code == 200:
            data = resp.json()
            email = (data.get("email") or "").strip()
            if email:
                return email
    except Exception:
        pass

    # Secondary check: primary calendar metadata
    resp2 = client.get(
        f"{GOOGLE_CALENDAR_API_BASE}/users/me/calendarList/primary",
        headers=headers,
    )
    if resp2.status_code == 200:
        data2 = resp2.json()
        cal_email = (data2.get("id") or "").strip()
        if cal_email:
            return cal_email

    raise GoogleCalendarSyncError(
        "Unable to determine Google account email during OAuth connection."
    )


def exchange_code_for_connection(
    db: Session,
    *,
    code: str,
    state: str,
    redirect_uri: str,
    http_client: Optional[httpx.Client] = None,
) -> GoogleCalendarConnection:
    """Exchange OAuth authorization code, persist encrypted connection, and run initial pull."""
    client_id, client_secret = _require_configured()
    state_payload = verify_oauth_state(state)
    tenant_id = int(state_payload["tenant_id"])
    provider_id = state_payload.get("provider_id")

    client, should_close = _get_client(http_client)
    try:
        try:
            token_resp = client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "code": code,
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "redirect_uri": redirect_uri,
                    "grant_type": "authorization_code",
                },
            )
        except httpx.HTTPError as exc:
            raise GoogleCalendarSyncError(
                "Network error communicating with Google OAuth token endpoint."
            ) from exc

        if token_resp.status_code != 200:
            raise GoogleCalendarSyncError(
                f"Google OAuth token exchange failed (HTTP {token_resp.status_code})."
            )

        token_data = token_resp.json()
        access_token = (token_data.get("access_token") or "").strip()
        refresh_token = (token_data.get("refresh_token") or "").strip()
        expires_in = int(token_data.get("expires_in") or 3600)
        if not access_token:
            raise GoogleCalendarSyncError(
                "Google OAuth token exchange did not return an access token."
            )

        account_email = _fetch_google_account_email(client, access_token)
    finally:
        if should_close:
            client.close()

    now_utc = datetime.now(timezone.utc)
    expires_at = now_utc + timedelta(seconds=max(expires_in, 60))

    query = db.query(GoogleCalendarConnection).filter(
        GoogleCalendarConnection.tenant_id == tenant_id
    )
    if provider_id is None:
        query = query.filter(GoogleCalendarConnection.provider_id.is_(None))
    else:
        query = query.filter(GoogleCalendarConnection.provider_id == provider_id)
    conn = query.first()

    if conn is None:
        if not refresh_token:
            raise GoogleCalendarSyncError(
                "Google OAuth did not return a refresh token; re-consent is required."
            )
        conn = GoogleCalendarConnection(
            tenant_id=tenant_id,
            provider_id=provider_id,
            google_account_email=account_email,
            calendar_id="primary",
            token_expires_at=expires_at,
            sync_enabled=True,
            last_sync_error=None,
        )
        conn.access_token = access_token
        conn.refresh_token = refresh_token
        db.add(conn)
    else:
        conn.google_account_email = account_email
        conn.access_token = access_token
        if refresh_token:
            conn.refresh_token = refresh_token
        elif not conn.encrypted_refresh_token:
            raise GoogleCalendarSyncError(
                "Google OAuth did not return a refresh token and none is stored."
            )
        conn.token_expires_at = expires_at
        conn.sync_enabled = True
        conn.last_sync_error = None
        conn.updated_at = now_utc

    db.commit()
    db.refresh(conn)

    # Run initial pull; capture sync errors on conn without discarding the saved connection
    try:
        pull_google_calendar_busy_blocks(db, conn, http_client=http_client)
    except GoogleCalendarSyncError as exc:
        logger.warning(
            "Initial Google Calendar pull failed for tenant_id=%s connection_id=%s: %s",
            conn.tenant_id,
            conn.id,
            exc,
        )

    db.refresh(conn)
    return conn


def ensure_valid_access_token(
    db: Session,
    connection: GoogleCalendarConnection,
    http_client: Optional[httpx.Client] = None,
) -> str:
    """Return a valid access token, refreshing and rotating via Google OAuth if near expiry.

    Fails closed on revoked/invalid tokens after persisting sanitized last_sync_error.
    """
    now_utc = datetime.now(timezone.utc)
    expires_at = _as_utc(connection.token_expires_at)
    if expires_at > now_utc + timedelta(seconds=60):
        return connection.access_token

    client_id, client_secret = _require_configured()
    try:
        current_refresh = connection.refresh_token
    except ValueError as exc:
        connection.last_sync_error = "Stored Google OAuth credentials could not be decrypted; reconnect required."
        db.commit()
        raise GoogleCalendarSyncError(connection.last_sync_error) from exc

    client, should_close = _get_client(http_client)
    try:
        try:
            resp = client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": current_refresh,
                    "grant_type": "refresh_token",
                },
            )
        except httpx.HTTPError as exc:
            connection.last_sync_error = "Network error refreshing Google OAuth token."
            db.commit()
            raise GoogleCalendarSyncError(connection.last_sync_error) from exc
    finally:
        if should_close:
            client.close()

    if resp.status_code != 200:
        err_code = ""
        try:
            err_code = str(resp.json().get("error") or "")
        except Exception:
            err_code = ""
        if err_code == "invalid_grant" or resp.status_code in (400, 401):
            msg = "Google OAuth token expired or revoked; reconnect required."
        else:
            msg = f"Google OAuth token refresh failed (HTTP {resp.status_code})."
        connection.last_sync_error = msg
        db.commit()
        raise GoogleCalendarSyncError(msg)

    data = resp.json()
    new_access = (data.get("access_token") or "").strip()
    new_refresh = (data.get("refresh_token") or "").strip()
    expires_in = int(data.get("expires_in") or 3600)
    if not new_access:
        msg = "Google OAuth token refresh returned an empty access token."
        connection.last_sync_error = msg
        db.commit()
        raise GoogleCalendarSyncError(msg)

    connection.access_token = new_access
    if new_refresh:
        connection.refresh_token = new_refresh
    connection.token_expires_at = now_utc + timedelta(seconds=max(expires_in, 60))
    connection.last_sync_error = None
    connection.updated_at = now_utc
    db.commit()
    return new_access


def list_google_calendars(
    db: Session,
    connection: GoogleCalendarConnection,
    http_client: Optional[httpx.Client] = None,
) -> List[Dict[str, Any]]:
    """List calendars available to the connected Google account."""
    access_token = ensure_valid_access_token(db, connection, http_client=http_client)
    client, should_close = _get_client(http_client)
    try:
        try:
            resp = client.get(
                f"{GOOGLE_CALENDAR_API_BASE}/users/me/calendarList",
                headers={"Authorization": f"Bearer {access_token}"},
            )
        except httpx.HTTPError as exc:
            raise GoogleCalendarSyncError(
                "Network error fetching Google Calendar list."
            ) from exc
    finally:
        if should_close:
            client.close()

    if resp.status_code != 200:
        raise GoogleCalendarSyncError(
            f"Google Calendar list request failed (HTTP {resp.status_code})."
        )

    items = resp.json().get("items") or []
    result: List[Dict[str, Any]] = []
    for item in items:
        cal_id = (item.get("id") or "").strip()
        if not cal_id:
            continue
        result.append(
            {
                "id": cal_id,
                "summary": (item.get("summary") or cal_id)[:255],
                "primary": bool(item.get("primary", False)),
                "access_role": item.get("accessRole"),
            }
        )
    return result


def sync_booking_to_google_calendar(
    db: Session,
    booking: Booking,
    *,
    action: str = "upsert",
    http_client: Optional[httpx.Client] = None,
) -> None:
    """Push a booking create/update/reschedule/cancel/no_show to matching Google Calendars."""
    if not is_google_calendar_configured():
        return

    connections = (
        db.query(GoogleCalendarConnection)
        .filter(
            GoogleCalendarConnection.tenant_id == booking.tenant_id,
            GoogleCalendarConnection.sync_enabled.is_(True),
            sa.or_(
                GoogleCalendarConnection.provider_id == booking.provider_id,
                GoogleCalendarConnection.provider_id.is_(None),
            ),
        )
        .all()
    )
    if not connections:
        return

    client, should_close = _get_client(http_client)
    try:
        for conn in connections:
            try:
                _sync_booking_for_connection(
                    db=db,
                    conn=conn,
                    booking=booking,
                    action=action,
                    client=client,
                )
            except GoogleCalendarSyncError:
                raise
            except httpx.HTTPError as exc:
                conn.last_sync_error = "Network error pushing booking to Google Calendar."
                db.commit()
                raise GoogleCalendarSyncError(conn.last_sync_error) from exc
    finally:
        if should_close:
            client.close()


def _sync_booking_for_connection(
    *,
    db: Session,
    conn: GoogleCalendarConnection,
    booking: Booking,
    action: str,
    client: httpx.Client,
) -> None:
    access_token = ensure_valid_access_token(db, conn, http_client=client)
    headers = {"Authorization": f"Bearer {access_token}"}

    link = (
        db.query(GoogleCalendarEventLink)
        .filter(
            GoogleCalendarEventLink.connection_id == conn.id,
            GoogleCalendarEventLink.booking_id == booking.id,
        )
        .first()
    )

    if action == "delete":
        if link is None:
            return
        cal_seg = quote(link.google_calendar_id, safe="")
        evt_seg = quote(link.google_event_id, safe="")
        resp = client.delete(
            f"{GOOGLE_CALENDAR_API_BASE}/calendars/{cal_seg}/events/{evt_seg}",
            headers=headers,
        )
        if resp.status_code not in (200, 204, 404, 410):
            conn.last_sync_error = (
                f"Google Calendar event delete failed (HTTP {resp.status_code})."
            )
            db.commit()
            raise GoogleCalendarSyncError(conn.last_sync_error)
        db.delete(link)
        conn.last_sync_error = None
        db.commit()
        return

    # Upsert (create or patch)
    if not booking.start_time or not booking.end_time:
        return

    service_obj = getattr(booking, "service", None)
    service_name = (
        getattr(service_obj, "name", None) if service_obj is not None else None
    ) or "Appointment"
    summary = f"{service_name} — Booking #{booking.id}"
    start_utc = _as_utc(booking.start_time)
    end_utc = _as_utc(booking.end_time)

    body = {
        "summary": summary,
        "start": {"dateTime": start_utc.isoformat()},
        "end": {"dateTime": end_utc.isoformat()},
        "extendedProperties": {
            "private": {
                "fb_booking_id": str(booking.id),
                "fb_tenant_id": str(booking.tenant_id),
            }
        },
    }

    cal_seg = quote(conn.calendar_id, safe="")
    now_utc = datetime.now(timezone.utc)

    if link is not None and link.google_calendar_id == conn.calendar_id:
        evt_seg = quote(link.google_event_id, safe="")
        patch_resp = client.patch(
            f"{GOOGLE_CALENDAR_API_BASE}/calendars/{cal_seg}/events/{evt_seg}",
            headers=headers,
            json=body,
        )
        if patch_resp.status_code in (200, 201):
            payload = patch_resp.json()
            link.etag = payload.get("etag")
            link.last_pushed_at = now_utc
            conn.last_sync_error = None
            db.commit()
            return
        if patch_resp.status_code not in (404, 410):
            conn.last_sync_error = (
                f"Google Calendar event update failed (HTTP {patch_resp.status_code})."
            )
            db.commit()
            raise GoogleCalendarSyncError(conn.last_sync_error)
        # 404/410 -> fall through and recreate event

    post_resp = client.post(
        f"{GOOGLE_CALENDAR_API_BASE}/calendars/{cal_seg}/events",
        headers=headers,
        json=body,
    )
    if post_resp.status_code not in (200, 201):
        conn.last_sync_error = (
            f"Google Calendar event create failed (HTTP {post_resp.status_code})."
        )
        db.commit()
        raise GoogleCalendarSyncError(conn.last_sync_error)

    created = post_resp.json()
    google_event_id = (created.get("id") or "").strip()
    if not google_event_id:
        conn.last_sync_error = "Google Calendar event create returned no event ID."
        db.commit()
        raise GoogleCalendarSyncError(conn.last_sync_error)

    if link is None:
        link = GoogleCalendarEventLink(
            tenant_id=booking.tenant_id,
            connection_id=conn.id,
            booking_id=booking.id,
            google_event_id=google_event_id,
            google_calendar_id=conn.calendar_id,
            etag=created.get("etag"),
            last_pushed_at=now_utc,
        )
        db.add(link)
    else:
        link.google_event_id = google_event_id
        link.google_calendar_id = conn.calendar_id
        link.etag = created.get("etag")
        link.last_pushed_at = now_utc

    conn.last_sync_error = None
    db.commit()


def safe_sync_booking_to_google_calendar(
    db: Session,
    booking: Booking,
    *,
    action: str = "upsert",
    http_client: Optional[httpx.Client] = None,
) -> None:
    """Booking-safe wrapper: catches all sync failures so committed bookings never fail."""
    try:
        sync_booking_to_google_calendar(
            db, booking, action=action, http_client=http_client
        )
    except Exception as exc:
        logger.warning(
            "Google Calendar outbound sync failed for tenant_id=%s booking_id=%s action=%s: %s",
            getattr(booking, "tenant_id", None),
            getattr(booking, "id", None),
            action,
            exc,
        )


def run_booking_google_calendar_sync_in_background(
    booking_id: int,
    tenant_id: int,
    action: str = "upsert",
) -> None:
    """FastAPI BackgroundTasks entrypoint using an isolated SessionLocal()."""
    if not is_google_calendar_configured():
        return
    db = SessionLocal()
    try:
        booking = (
            db.query(Booking)
            .filter(Booking.id == booking_id, Booking.tenant_id == tenant_id)
            .first()
        )
        if booking is None:
            return
        safe_sync_booking_to_google_calendar(db, booking, action=action)
    except Exception as exc:
        logger.warning(
            "Background Google Calendar sync failed for tenant_id=%s booking_id=%s action=%s: %s",
            tenant_id,
            booking_id,
            action,
            exc,
        )
    finally:
        db.close()


def _parse_google_event_window(
    item: Dict[str, Any], tenant_tz: ZoneInfo | timezone
) -> Optional[tuple[datetime, datetime, bool]]:
    start_obj = item.get("start") or {}
    end_obj = item.get("end") or {}

    if start_obj.get("dateTime") and end_obj.get("dateTime"):
        try:
            start_dt = datetime.fromisoformat(
                str(start_obj["dateTime"]).replace("Z", "+00:00")
            )
            end_dt = datetime.fromisoformat(
                str(end_obj["dateTime"]).replace("Z", "+00:00")
            )
        except ValueError:
            return None
        start_utc = _as_utc(start_dt)
        end_utc = _as_utc(end_dt)
        if end_utc <= start_utc:
            return None
        return start_utc, end_utc, False

    if start_obj.get("date") and end_obj.get("date"):
        try:
            s_date = date.fromisoformat(str(start_obj["date"]))
            e_date = date.fromisoformat(str(end_obj["date"]))
        except ValueError:
            return None
        start_local = datetime(s_date.year, s_date.month, s_date.day, 0, 0, 0, tzinfo=tenant_tz)
        end_local = datetime(e_date.year, e_date.month, e_date.day, 0, 0, 0, tzinfo=tenant_tz)
        start_utc = start_local.astimezone(timezone.utc)
        end_utc = end_local.astimezone(timezone.utc)
        if end_utc <= start_utc:
            return None
        return start_utc, end_utc, True

    return None


def _resolve_tenant_tz(db: Session, tenant_id: int) -> ZoneInfo | timezone:
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    tz_name = (getattr(tenant, "timezone", None) or "").strip() if tenant else ""
    if not tz_name:
        return timezone.utc
    try:
        return ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        return timezone.utc


def pull_google_calendar_busy_blocks(
    db: Session,
    connection: GoogleCalendarConnection,
    *,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Pull inbound busy blocks from Google Calendar using incremental syncToken.

    Acquires an atomic conditional lease on ``sync_locked_until`` (120s) before
    calling the Google Calendar API and always releases it in ``finally:``.
    Persists fixed safe summary ``"Google Calendar Busy"`` (zero PII).
    """
    now_utc = datetime.now(timezone.utc)
    lease_until = now_utc + timedelta(seconds=GCAL_SYNC_LEASE_SECONDS)
    lease_stmt = (
        sa.update(GoogleCalendarConnection)
        .where(
            GoogleCalendarConnection.id == connection.id,
            sa.or_(
                GoogleCalendarConnection.sync_locked_until.is_(None),
                GoogleCalendarConnection.sync_locked_until < now_utc,
            ),
        )
        .values(sync_locked_until=lease_until)
        .execution_options(synchronize_session=False)
    )
    lease_result = db.execute(lease_stmt)
    db.commit()
    if lease_result.rowcount == 0:
        return {
            "pulled": 0,
            "deleted": 0,
            "full_resync": False,
            "skipped_locked": True,
        }

    connection_id = connection.id
    try:
        db.refresh(connection)
        access_token = ensure_valid_access_token(
            db, connection, http_client=http_client
        )
        tenant_tz = _resolve_tenant_tz(db, connection.tenant_id)
        cal_seg = quote(connection.calendar_id, safe="")
        headers = {"Authorization": f"Bearer {access_token}"}

        client, should_close = _get_client(http_client)
        try:
            full_resync = False
            all_items: List[Dict[str, Any]] = []
            next_sync_token: Optional[str] = None

            def _fetch_all_pages(use_sync_token: Optional[str]) -> tuple[List[Dict[str, Any]], Optional[str], int]:
                items_acc: List[Dict[str, Any]] = []
                page_token: Optional[str] = None
                final_sync_token: Optional[str] = None
                while True:
                    params: Dict[str, str] = {"singleEvents": "true"}
                    if use_sync_token:
                        params["syncToken"] = use_sync_token
                    else:
                        params["timeMin"] = (now_utc - timedelta(days=7)).isoformat()
                        params["timeMax"] = (now_utc + timedelta(days=90)).isoformat()
                    if page_token:
                        params["pageToken"] = page_token
                    try:
                        resp = client.get(
                            f"{GOOGLE_CALENDAR_API_BASE}/calendars/{cal_seg}/events",
                            headers=headers,
                            params=params,
                        )
                    except httpx.HTTPError as exc:
                        connection.last_sync_error = (
                            "Network error pulling events from Google Calendar."
                        )
                        db.commit()
                        raise GoogleCalendarSyncError(connection.last_sync_error) from exc

                    if resp.status_code == 410 and use_sync_token:
                        return [], None, 410
                    if resp.status_code != 200:
                        connection.last_sync_error = (
                            f"Google Calendar events pull failed (HTTP {resp.status_code})."
                        )
                        db.commit()
                        raise GoogleCalendarSyncError(connection.last_sync_error)

                    payload = resp.json()
                    items_acc.extend(payload.get("items") or [])
                    page_token = payload.get("nextPageToken")
                    if payload.get("nextSyncToken"):
                        final_sync_token = payload.get("nextSyncToken")
                    if not page_token:
                        break
                return items_acc, final_sync_token, 200

            if connection.sync_token:
                all_items, next_sync_token, status_code = _fetch_all_pages(
                    connection.sync_token
                )
                if status_code == 410:
                    # Sync token invalidated by Google -> clear blocks and perform full resync
                    full_resync = True
                    connection.sync_token = None
                    db.query(GoogleCalendarBusyBlock).filter(
                        GoogleCalendarBusyBlock.connection_id == connection.id
                    ).delete(synchronize_session=False)
                    db.commit()
                    all_items, next_sync_token, _ = _fetch_all_pages(None)
            else:
                full_resync = True
                all_items, next_sync_token, _ = _fetch_all_pages(None)
        finally:
            if should_close:
                client.close()

        upserted_count = 0
        deleted_count = 0
        sync_ts = datetime.now(timezone.utc)

        for item in all_items:
            google_event_id = (item.get("id") or "").strip()
            if not google_event_id:
                continue

            # Echo-loop suppression: skip events pushed by FastAPI Bookings
            private_props = (
                (item.get("extendedProperties") or {}).get("private") or {}
            )
            if private_props.get("fb_booking_id"):
                stale = (
                    db.query(GoogleCalendarBusyBlock)
                    .filter(
                        GoogleCalendarBusyBlock.connection_id == connection.id,
                        GoogleCalendarBusyBlock.google_event_id == google_event_id,
                    )
                    .first()
                )
                if stale is not None:
                    db.delete(stale)
                    deleted_count += 1
                continue

            # Cancelled or transparent ("free") events must not block availability
            if (
                item.get("status") == "cancelled"
                or item.get("transparency") == "transparent"
            ):
                existing = (
                    db.query(GoogleCalendarBusyBlock)
                    .filter(
                        GoogleCalendarBusyBlock.connection_id == connection.id,
                        GoogleCalendarBusyBlock.google_event_id == google_event_id,
                    )
                    .first()
                )
                if existing is not None:
                    db.delete(existing)
                    deleted_count += 1
                continue

            parsed = _parse_google_event_window(item, tenant_tz)
            if parsed is None:
                continue
            start_utc, end_utc, is_all_day = parsed

            existing = (
                db.query(GoogleCalendarBusyBlock)
                .filter(
                    GoogleCalendarBusyBlock.connection_id == connection.id,
                    GoogleCalendarBusyBlock.google_event_id == google_event_id,
                )
                .first()
            )
            if existing is None:
                db.add(
                    GoogleCalendarBusyBlock(
                        tenant_id=connection.tenant_id,
                        connection_id=connection.id,
                        provider_id=connection.provider_id,
                        google_event_id=google_event_id,
                        summary=GCAL_BUSY_SUMMARY,
                        start_time=start_utc,
                        end_time=end_utc,
                        is_all_day=is_all_day,
                        updated_at=sync_ts,
                    )
                )
            else:
                existing.provider_id = connection.provider_id
                existing.summary = GCAL_BUSY_SUMMARY
                existing.start_time = start_utc
                existing.end_time = end_utc
                existing.is_all_day = is_all_day
                existing.updated_at = sync_ts
            upserted_count += 1

        if next_sync_token:
            connection.sync_token = next_sync_token
        connection.last_synced_at = sync_ts
        connection.last_sync_error = None
        connection.updated_at = sync_ts
        db.commit()

        return {
            "pulled": upserted_count,
            "deleted": deleted_count,
            "full_resync": full_resync,
            "skipped_locked": False,
        }
    finally:
        try:
            db.execute(
                sa.update(GoogleCalendarConnection)
                .where(GoogleCalendarConnection.id == connection_id)
                .values(sync_locked_until=None)
                .execution_options(synchronize_session=False)
            )
            db.commit()
        except Exception as release_exc:
            logger.warning(
                "Failed releasing Google Calendar sync lease for connection_id=%s: %s",
                connection_id,
                release_exc,
            )


def disconnect_google_calendar_connection(
    db: Session,
    connection: GoogleCalendarConnection,
    *,
    http_client: Optional[httpx.Client] = None,
) -> None:
    """Best-effort Google token revocation followed by cascading connection deletion."""
    token_to_revoke: Optional[str] = None
    try:
        token_to_revoke = connection.refresh_token
    except Exception:
        try:
            token_to_revoke = connection.access_token
        except Exception:
            token_to_revoke = None

    if token_to_revoke:
        client, should_close = _get_client(http_client)
        try:
            client.post(GOOGLE_REVOKE_URL, data={"token": token_to_revoke})
        except Exception as exc:
            logger.warning(
                "Best-effort Google OAuth revoke failed for tenant_id=%s connection_id=%s: %s",
                connection.tenant_id,
                connection.id,
                exc,
            )
        finally:
            if should_close:
                client.close()

    db.delete(connection)
    db.commit()


def _run_periodic_sync_tick() -> None:
    if not is_google_calendar_configured():
        return
    db = SessionLocal()
    try:
        conn_ids = [
            row[0]
            for row in db.query(GoogleCalendarConnection.id)
            .filter(GoogleCalendarConnection.sync_enabled.is_(True))
            .all()
        ]
    finally:
        db.close()

    for conn_id in conn_ids:
        conn_db = SessionLocal()
        try:
            conn = (
                conn_db.query(GoogleCalendarConnection)
                .filter(
                    GoogleCalendarConnection.id == conn_id,
                    GoogleCalendarConnection.sync_enabled.is_(True),
                )
                .first()
            )
            if conn is None:
                continue
            pull_google_calendar_busy_blocks(conn_db, conn)
        except Exception as exc:
            logger.warning(
                "Periodic Google Calendar pull failed for connection_id=%s: %s",
                conn_id,
                exc,
            )
        finally:
            conn_db.close()


async def start_google_calendar_sync_worker_loop(
    *,
    interval_seconds: float = 300.0,
    stop_event: Optional[asyncio.Event] = None,
) -> None:
    """Periodic background loop pulling Google Calendar busy blocks every 5 minutes."""
    local_stop = stop_event or asyncio.Event()
    while not local_stop.is_set():
        try:
            await asyncio.to_thread(_run_periodic_sync_tick)
        except Exception as exc:
            logger.warning("Google Calendar sync worker tick failed: %s", exc)
        try:
            await asyncio.wait_for(local_stop.wait(), timeout=interval_seconds)
        except asyncio.TimeoutError:
            continue
