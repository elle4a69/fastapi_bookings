"""Reusable service helpers for native Postgres arrival short links."""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
import logging
import re
import secrets
from typing import Optional
from urllib.parse import urlparse

from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...core.config import settings
from ...models.booking import Booking
from ...models.short_link import ShortLink, encrypt_arrival_fragment
from ...models.sms_arrival import SmsArrivalSession
from .arrival_service import arrival_expires_at, hash_arrival_token

logger = logging.getLogger(__name__)

_CODE_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_CODE_LENGTH = 8


class ShortLinkError(Exception):
    """Base error for short-link service operations."""


class ShortLinkNotFoundError(ShortLinkError):
    """Target arrival session or link was not found in tenant scope."""


class ShortLinkValidationError(ShortLinkError):
    """Input token or expiration failed validation."""


class ShortLinkExpiredError(ShortLinkError):
    """Arrival session has already expired."""


class ShortLinkUnavailableError(ShortLinkError):
    """Encryption or unique code allocation failed."""


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def generate_short_code() -> str:
    """Generate a URL-safe 8-character short code."""
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))


def get_active_arrival_short_link(
    db: Session,
    *,
    tenant_id: int,
    arrival_session_id: int,
    now: Optional[datetime] = None,
) -> Optional[ShortLink]:
    """Return the most recent non-revoked, non-expired arrival short link for a session."""
    current_time = _as_utc(now or datetime.now(timezone.utc))
    return (
        db.query(ShortLink)
        .filter(
            ShortLink.tenant_id == tenant_id,
            ShortLink.kind == "arrival",
            ShortLink.arrival_session_id == arrival_session_id,
            ShortLink.revoked_at.is_(None),
            or_(ShortLink.expires_at.is_(None), ShortLink.expires_at > current_time),
        )
        .order_by(ShortLink.id.desc())
        .first()
    )


def create_arrival_short_link(
    db: Session,
    *,
    tenant_id: int,
    arrival_session_id: int,
    raw_token: str,
    created_by_user_id: Optional[int] = None,
    expires_at: Optional[datetime] = None,
    commit: bool = True,
    now: Optional[datetime] = None,
) -> ShortLink:
    """Validate an arrival capability and persist an encrypted `/a/{code}` ShortLink."""
    current_time = _as_utc(now or datetime.now(timezone.utc))
    token_clean = (raw_token or "").strip()
    if not token_clean:
        raise ShortLinkValidationError("arrival_token is required for arrival short links.")

    row = (
        db.query(SmsArrivalSession, Booking)
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .filter(
            SmsArrivalSession.id == arrival_session_id,
            Booking.tenant_id == tenant_id,
        )
        .first()
    )
    if row is None:
        raise ShortLinkNotFoundError("Arrival session not found.")
    arrival_session, booking = row

    try:
        token_digest = hash_arrival_token(token_clean)
    except Exception:
        raise ShortLinkValidationError("Invalid arrival token.") from None

    if not hmac.compare_digest(token_digest, arrival_session.token):
        raise ShortLinkValidationError("Arrival token does not match arrival session.")

    session_expires_at = arrival_expires_at(arrival_session, booking)
    if session_expires_at <= current_time:
        raise ShortLinkExpiredError("Arrival session has expired.")

    resolved_expires_at: datetime
    if expires_at is not None:
        requested_expiry = _as_utc(expires_at)
        if requested_expiry <= current_time:
            raise ShortLinkValidationError("expires_at must be in the future.")
        resolved_expires_at = min(requested_expiry, session_expires_at)
    else:
        resolved_expires_at = session_expires_at

    try:
        encrypted_fragment = encrypt_arrival_fragment(token_clean)
    except ValueError as exc:
        logger.error("Failed to encrypt arrival short link fragment: %s", exc)
        raise ShortLinkUnavailableError("Short link encryption is unavailable.") from None

    for _ in range(5):
        code = generate_short_code()
        candidate = ShortLink(
            tenant_id=tenant_id,
            code=code,
            kind="arrival",
            target_url=None,
            encrypted_fragment=encrypted_fragment,
            arrival_session_id=arrival_session.id,
            created_by_user_id=created_by_user_id,
            expires_at=resolved_expires_at,
            click_count=0,
            created_at=current_time,
        )
        if commit:
            db.add(candidate)
            try:
                db.commit()
                db.refresh(candidate)
                return candidate
            except IntegrityError:
                db.rollback()
                continue
        else:
            try:
                with db.begin_nested():
                    db.add(candidate)
                    db.flush()
                return candidate
            except IntegrityError:
                continue

    raise ShortLinkUnavailableError("Unable to allocate a unique short link code.")


def _resolve_public_base_url(base_url: Optional[str] = None) -> str:
    if base_url and base_url.strip():
        return base_url.strip().rstrip("/")
    for attr in ("PUBLIC_BASE_URL", "APP_BASE_URL", "BACKEND_BASE_URL"):
        val = (getattr(settings, attr, None) or "").strip()
        if val:
            return val.rstrip("/")
    raw_origins = (getattr(settings, "FRONTEND_ORIGINS", "") or "").strip()
    for item in raw_origins.split(","):
        candidate = item.strip()
        if not candidate or candidate == "*":
            continue
        parsed = urlparse(candidate)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")
    return ""


def format_arrival_short_url(
    short_link: ShortLink,
    *,
    base_url: Optional[str] = None,
    include_scheme: bool = False,
) -> str:
    """Format an arrival short link for SMS delivery (defaults to scheme-stripped host/a/{code})."""
    path = f"/a/{short_link.code}"
    resolved_base = _resolve_public_base_url(base_url)
    full_url = f"{resolved_base}{path}" if resolved_base else path
    if not include_scheme:
        return re.sub(r"^https?://", "", full_url, flags=re.IGNORECASE)
    return full_url
