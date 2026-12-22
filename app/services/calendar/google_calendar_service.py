"""Google Calendar authentication and outbound booking-mirror support.

The application calendar is authoritative. Google events and free/busy
data never become application availability constraints.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from typing import Any, Dict, List, Optional
from urllib.parse import quote, urlencode, urlparse

import httpx
from sqlalchemy.orm import Session

from ...core.config import settings
from ...db.database import SessionLocal
from ...models.booking import Booking
from ...models.google_calendar import (
    GoogleCalendarConnection,
    GoogleCalendarEventLink,
)

logger = logging.getLogger(__name__)

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"
GOOGLE_CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"

GOOGLE_CALENDAR_SCOPES = (
    "https://www.googleapis.com/auth/calendar.events "
    "https://www.googleapis.com/auth/calendar.calendarlist.readonly "
    "openid email"
)

GCAL_BUSY_SUMMARY = "Google Calendar Busy"
GCAL_HTTP_TIMEOUT = httpx.Timeout(connect=3.0, read=5.0, write=5.0, pool=3.0)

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
    """Exchange OAuth authorization code and persist the encrypted connection."""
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

    # Google is outbound-only; connecting never imports events or availability.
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
    db: Session, booking: Booking, *, action: str = "upsert",
    http_client: Optional[httpx.Client] = None,
) -> None:
    """Legacy direct writes are disabled; durable capture is the sole writer."""
    raise GoogleCalendarSyncError("Direct booking updates to Google Calendar are disabled.")


def safe_sync_booking_to_google_calendar(
    db: Session, booking: Booking, *, action: str = "upsert",
    http_client: Optional[httpx.Client] = None,
) -> None:
    """Compatibility hook: the database transaction captures booking changes."""
    return None


def run_booking_google_calendar_sync_in_background(
    booking_id: int, tenant_id: int, action: str = "upsert",
) -> None:
    """Compatibility hook: no external write; the durable worker owns delivery."""
    return None


def pull_google_calendar_busy_blocks(
    db: Session, connection: GoogleCalendarConnection, *,
    http_client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Retired legacy entry point: importing Google availability is unsupported."""
    raise GoogleCalendarSyncError("Google Calendar availability import is no longer supported.")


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


async def start_google_calendar_sync_worker_loop(
    *, interval_seconds: float = 300.0, stop_event: Optional[asyncio.Event] = None,
) -> None:
    """Retired legacy entry point; inbound Google polling cannot be started."""
    raise GoogleCalendarSyncError("Google Calendar availability import is no longer supported.")
