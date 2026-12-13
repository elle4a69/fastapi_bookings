"""Native Postgres Short Links router (/api/admin/short-links, /s/{code}, /a/{code})."""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
import logging
import secrets
from typing import Literal, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..deps import DatabaseId, get_current_admin, get_current_tenant, get_db
from ...core.config import settings
from ...models.booking import Booking
from ...models.short_link import (
    ShortLink,
    decrypt_arrival_fragment,
    encrypt_arrival_fragment,
)
from ...models.sms_arrival import SmsArrivalSession
from ...models.tenant import Tenant
from ...models.user import User
from ...services.sms.arrival_service import arrival_expires_at, hash_arrival_token
from ...services.sms.short_link_service import (
    ShortLinkExpiredError,
    ShortLinkNotFoundError,
    ShortLinkUnavailableError,
    ShortLinkValidationError,
    create_arrival_short_link,
    generate_short_code,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["short-links"])

_MAX_URL_LENGTH = 2048
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})

_REDIRECT_SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}


class ShortLinkCreateRequest(BaseModel):
    kind: Literal["general", "arrival"] = "general"
    target_url: Optional[str] = Field(default=None, max_length=_MAX_URL_LENGTH)
    arrival_session_id: Optional[int] = Field(default=None, ge=1)
    arrival_token: Optional[SecretStr] = None
    expires_at: Optional[datetime] = None


class ShortLinkCreateResponse(BaseModel):
    id: int
    code: str
    kind: str
    short_path: str
    expires_at: Optional[datetime] = None
    created_at: datetime


class ShortLinkRevokeResponse(BaseModel):
    ok: bool = True
    id: int
    revoked_at: datetime


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _normalize_origin(scheme: str, netloc: str) -> Optional[str]:
    scheme_clean = (scheme or "").strip().lower()
    netloc_clean = (netloc or "").strip().lower()
    if scheme_clean not in {"http", "https"} or not netloc_clean:
        return None
    if "@" in netloc_clean:
        return None
    host_port = netloc_clean
    if scheme_clean == "http" and host_port.endswith(":80"):
        host_port = host_port[:-3]
    elif scheme_clean == "https" and host_port.endswith(":443"):
        host_port = host_port[:-4]
    return f"{scheme_clean}://{host_port}"


def _allowed_origins_for_request(request: Request) -> set[str]:
    allowed: set[str] = set()

    # 1. Active request origin
    proto = (
        request.headers.get("x-forwarded-proto")
        or request.url.scheme
        or "http"
    ).split(",")[0].strip().lower()
    host = (
        request.headers.get("x-forwarded-host")
        or request.headers.get("host")
        or request.url.netloc
        or ""
    ).split(",")[0].strip().lower()
    req_origin = _normalize_origin(proto, host)
    if req_origin:
        allowed.add(req_origin)

    # 2. Configured FRONTEND_ORIGINS (explicitly ignore wildcard '*')
    raw_origins = getattr(settings, "FRONTEND_ORIGINS", "") or ""
    for item in raw_origins.split(","):
        candidate = item.strip()
        if not candidate or candidate == "*":
            continue
        parsed = urlparse(candidate)
        norm = _normalize_origin(parsed.scheme, parsed.netloc)
        if norm:
            allowed.add(norm)

    return allowed


def _validate_general_target_url(raw_url: Optional[str], request: Request) -> str:
    if raw_url is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="target_url is required for general short links.",
        )
    url = raw_url.strip()
    if not url or len(url) > _MAX_URL_LENGTH:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="target_url must be a non-empty URL within length limits.",
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url) or "\\" in url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="target_url contains forbidden characters.",
        )
    if url.startswith("//"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Protocol-relative URLs are not allowed.",
        )

    # Allow clean relative application paths starting with '/'
    if url.startswith("/"):
        return url

    parsed = urlparse(url)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only http, https, or relative '/' URLs are allowed.",
        )
    if not parsed.netloc or "@" in parsed.netloc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid target_url host.",
        )

    hostname = (parsed.hostname or "").strip().lower()
    is_prod = (getattr(settings, "APP_ENV", "development") or "").lower() in {
        "production",
        "prod",
    }
    if is_prod and hostname in _LOOPBACK_HOSTS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Loopback target URLs are not allowed in production.",
        )

    target_origin = _normalize_origin(scheme, parsed.netloc)
    allowed_origins = _allowed_origins_for_request(request)
    if not target_origin or target_origin not in allowed_origins:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Target URL origin is not in the allowed origins list.",
        )

    return url


def _generate_short_code() -> str:
    return generate_short_code()


@router.post(
    "/api/admin/short-links",
    response_model=ShortLinkCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_short_link(
    payload: ShortLinkCreateRequest,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ShortLinkCreateResponse:
    """Create a tenant-scoped general or encrypted arrival short link."""
    now = datetime.now(timezone.utc)
    validated_target_url: Optional[str] = None
    encrypted_fragment: Optional[str] = None
    arrival_session_id: Optional[int] = None
    resolved_expires_at: Optional[datetime] = (
        _as_utc(payload.expires_at) if payload.expires_at is not None else None
    )

    if payload.kind == "general":
        validated_target_url = _validate_general_target_url(payload.target_url, request)
        if resolved_expires_at is not None and resolved_expires_at <= now:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="expires_at must be in the future.",
            )
    else:
        # kind == "arrival"
        if payload.target_url is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="target_url must not be supplied for arrival short links.",
            )
        if payload.arrival_session_id is None or payload.arrival_token is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="arrival_session_id and arrival_token are required for arrival short links.",
            )

        raw_token = payload.arrival_token.get_secret_value().strip()
        try:
            short_link = create_arrival_short_link(
                db,
                tenant_id=tenant.id,
                arrival_session_id=payload.arrival_session_id,
                raw_token=raw_token,
                created_by_user_id=admin.id,
                expires_at=resolved_expires_at,
                commit=True,
                now=now,
            )
        except ShortLinkNotFoundError as exc:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=str(exc),
            ) from None
        except ShortLinkValidationError as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(exc),
            ) from None
        except ShortLinkExpiredError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from None
        except ShortLinkUnavailableError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=str(exc),
            ) from None

        return ShortLinkCreateResponse(
            id=short_link.id,
            code=short_link.code,
            kind=short_link.kind,
            short_path=f"/a/{short_link.code}",
            expires_at=short_link.expires_at,
            created_at=short_link.created_at,
        )

    short_link: Optional[ShortLink] = None
    for _ in range(5):
        code = _generate_short_code()
        candidate = ShortLink(
            tenant_id=tenant.id,
            code=code,
            kind=payload.kind,
            target_url=validated_target_url,
            encrypted_fragment=encrypted_fragment,
            arrival_session_id=arrival_session_id,
            created_by_user_id=admin.id,
            expires_at=resolved_expires_at,
            click_count=0,
            created_at=now,
        )
        db.add(candidate)
        try:
            db.commit()
            db.refresh(candidate)
            short_link = candidate
            break
        except IntegrityError:
            db.rollback()
            continue

    if short_link is None:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Unable to allocate a unique short link code.",
        )

    prefix = "/a" if short_link.kind == "arrival" else "/s"
    return ShortLinkCreateResponse(
        id=short_link.id,
        code=short_link.code,
        kind=short_link.kind,
        short_path=f"{prefix}/{short_link.code}",
        expires_at=short_link.expires_at,
        created_at=short_link.created_at,
    )


@router.delete(
    "/api/admin/short-links/{short_link_id}",
    response_model=ShortLinkRevokeResponse,
    status_code=status.HTTP_200_OK,
)
async def revoke_short_link(
    short_link_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ShortLinkRevokeResponse:
    """Tenant-scoped soft-revoke of a short link."""
    link = (
        db.query(ShortLink)
        .filter(
            ShortLink.id == short_link_id,
            ShortLink.tenant_id == tenant.id,
        )
        .first()
    )
    if link is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Short link not found.",
        )
    if link.revoked_at is None:
        link.revoked_at = datetime.now(timezone.utc)
        db.commit()
        db.refresh(link)
    return ShortLinkRevokeResponse(
        ok=True,
        id=link.id,
        revoked_at=link.revoked_at,
    )


@router.get("/s/{code}", include_in_schema=False)
async def redirect_general_short_link(
    code: str,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Public redirect for general short links."""
    now = datetime.now(timezone.utc)
    link = (
        db.query(ShortLink)
        .filter(
            ShortLink.code == code,
            ShortLink.kind == "general",
            ShortLink.revoked_at.is_(None),
        )
        .first()
    )
    if link is None or not link.target_url:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Short link not found.",
        )
    if link.expires_at is not None and _as_utc(link.expires_at) <= now:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Short link has expired.",
        )

    db.execute(
        update(ShortLink)
        .where(ShortLink.id == link.id)
        .values(click_count=ShortLink.click_count + 1, last_accessed_at=now)
    )
    db.commit()

    return RedirectResponse(
        url=link.target_url,
        status_code=status.HTTP_302_FOUND,
        headers=_REDIRECT_SECURITY_HEADERS,
    )


def _resolve_encrypted_arrival_short_link(
    db: Session,
    code: str,
) -> tuple[ShortLink, str]:
    now = datetime.now(timezone.utc)
    link = (
        db.query(ShortLink)
        .filter(
            ShortLink.code == code,
            ShortLink.kind == "arrival",
            ShortLink.revoked_at.is_(None),
        )
        .first()
    )
    if (
        link is None
        or link.arrival_session_id is None
        or not link.encrypted_fragment
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival short link not found.",
        )
    if link.expires_at is not None and _as_utc(link.expires_at) <= now:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival short link has expired.",
        )

    row = (
        db.query(SmsArrivalSession, Booking)
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .filter(
            SmsArrivalSession.id == link.arrival_session_id,
            Booking.tenant_id == link.tenant_id,
        )
        .first()
    )
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session is unavailable.",
        )
    arrival_session, booking = row
    if arrival_session.status == "closed" or arrival_session.closed_at is not None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session is unavailable.",
        )
    if arrival_expires_at(arrival_session, booking) <= now:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session has expired.",
        )

    try:
        raw_token = decrypt_arrival_fragment(link.encrypted_fragment)
    except ValueError:
        logger.error("Failed to decrypt arrival short link id=%s", link.id)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Arrival short link could not be decrypted.",
        ) from None

    try:
        token_digest = hash_arrival_token(raw_token)
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Arrival short link token is invalid.",
        ) from None

    if not hmac.compare_digest(token_digest, arrival_session.token):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session is unavailable.",
        )

    db.execute(
        update(ShortLink)
        .where(ShortLink.id == link.id)
        .values(click_count=ShortLink.click_count + 1, last_accessed_at=now)
    )
    db.commit()
    return link, raw_token


@router.get("/a/{code}", include_in_schema=False)
async def redirect_arrival_short_link(
    code: str,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Public redirect for encrypted arrival short links to /arrive#<token>."""
    _link, raw_token = _resolve_encrypted_arrival_short_link(db, code)
    return RedirectResponse(
        url=f"/arrive#{raw_token}",
        status_code=status.HTTP_302_FOUND,
        headers=_REDIRECT_SECURITY_HEADERS,
    )


@router.get("/c/{code}", include_in_schema=False)
async def redirect_arrival_call_short_link(
    code: str,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Public redirect for encrypted arrival call wake-up links to /call#<token>."""
    _link, raw_token = _resolve_encrypted_arrival_short_link(db, code)
    return RedirectResponse(
        url=f"/call#{raw_token}",
        status_code=status.HTTP_302_FOUND,
        headers=_REDIRECT_SECURITY_HEADERS,
    )
