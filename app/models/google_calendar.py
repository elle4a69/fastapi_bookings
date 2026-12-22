"""SQLAlchemy ORM models for per-tenant Google Calendar OAuth 2-way sync.

Stores Fernet-encrypted OAuth access/refresh tokens (domain-separated from
SMS credentials), outbound booking-to-Google-event links, and inbound
Historical Google Calendar busy blocks retained for compatibility and never used for app availability.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken
import sqlalchemy as sa
from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from ..core.config import settings
from ..db.database import Base

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _get_gcal_fernet() -> Fernet:
    """Derive a domain-separated Fernet cipher from settings.SECRET_KEY.

    Fails closed with ValueError if SECRET_KEY is unset or blank.
    """
    secret = (settings.SECRET_KEY or "").strip()
    if not secret:
        raise ValueError(
            "SECRET_KEY must be configured to encrypt or decrypt Google Calendar OAuth tokens."
        )
    key_bytes = hashlib.sha256(
        f"google-calendar-oauth-v1:{secret}".encode("utf-8")
    ).digest()
    fernet_key = base64.urlsafe_b64encode(key_bytes)
    return Fernet(fernet_key)


def encrypt_gcal_token(plaintext: str) -> str:
    """Encrypt an OAuth token string using domain-separated Fernet. Fails closed."""
    if not isinstance(plaintext, str) or not plaintext.strip():
        raise ValueError("Google Calendar OAuth token must be a non-empty string.")
    fernet = _get_gcal_fernet()
    return fernet.encrypt(plaintext.encode("utf-8")).decode("utf-8")


def decrypt_gcal_token(ciphertext: str) -> str:
    """Decrypt a Fernet-encrypted Google Calendar OAuth token. Fails closed."""
    if not isinstance(ciphertext, str) or not ciphertext.strip():
        raise ValueError("Encrypted Google Calendar OAuth token is empty or invalid.")
    fernet = _get_gcal_fernet()
    try:
        return fernet.decrypt(ciphertext.encode("utf-8")).decode("utf-8")
    except (InvalidToken, ValueError, TypeError) as exc:
        raise ValueError("Failed to decrypt Google Calendar OAuth token.") from exc


class GoogleCalendarConnection(Base):
    """Per-tenant (optionally per-provider) Google Calendar OAuth connection."""

    __tablename__ = "google_calendar_connections"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "provider_id",
            name="uq_gcal_conn_tenant_provider",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider_id = Column(
        Integer,
        ForeignKey("providers.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    google_account_email = Column(String(255), nullable=False)
    calendar_id = Column(
        String(255),
        nullable=False,
        default="primary",
        server_default="primary",
    )
    encrypted_access_token = Column(Text, nullable=False)
    encrypted_refresh_token = Column(Text, nullable=False)
    token_expires_at = Column(DateTime(timezone=True), nullable=False)
    sync_token = Column(Text, nullable=True)
    sync_enabled = Column(
        Boolean,
        nullable=False,
        default=True,
        server_default=sa.text("true"),
    )
    sync_locked_until = Column(DateTime(timezone=True), nullable=True)
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    last_sync_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=_utc_now)
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
    )

    event_links = relationship(
        "GoogleCalendarEventLink",
        back_populates="connection",
        cascade="all, delete-orphan",
    )
    busy_blocks = relationship(
        "GoogleCalendarBusyBlock",
        back_populates="connection",
        cascade="all, delete-orphan",
    )

    @property
    def access_token(self) -> str:
        return decrypt_gcal_token(self.encrypted_access_token)

    @access_token.setter
    def access_token(self, value: str) -> None:
        self.encrypted_access_token = encrypt_gcal_token(value)

    @property
    def refresh_token(self) -> str:
        return decrypt_gcal_token(self.encrypted_refresh_token)

    @refresh_token.setter
    def refresh_token(self, value: str) -> None:
        self.encrypted_refresh_token = encrypt_gcal_token(value)


class GoogleCalendarEventLink(Base):
    """Outbound link mapping a FastAPI booking to its Google Calendar event."""

    __tablename__ = "google_calendar_event_links"
    __table_args__ = (
        UniqueConstraint(
            "connection_id",
            "booking_id",
            name="uq_gcal_event_link_conn_booking",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    connection_id = Column(
        Integer,
        ForeignKey("google_calendar_connections.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    booking_id = Column(
        Integer,
        ForeignKey("bookings.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    google_event_id = Column(String(255), nullable=False)
    google_calendar_id = Column(String(255), nullable=False)
    etag = Column(String(255), nullable=True)
    last_pushed_at = Column(DateTime(timezone=True), nullable=False, default=_utc_now)

    connection = relationship("GoogleCalendarConnection", back_populates="event_links")


class GoogleCalendarBusyBlock(Base):
    """Historical imported interval; never an application availability constraint."""

    __tablename__ = "google_calendar_busy_blocks"
    __table_args__ = (
        UniqueConstraint(
            "connection_id",
            "google_event_id",
            name="uq_gcal_busy_block_conn_event",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    connection_id = Column(
        Integer,
        ForeignKey("google_calendar_connections.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider_id = Column(
        Integer,
        ForeignKey("providers.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    google_event_id = Column(String(255), nullable=False)
    summary = Column(String(255), nullable=True)
    start_time = Column(DateTime(timezone=True), nullable=False, index=True)
    end_time = Column(DateTime(timezone=True), nullable=False, index=True)
    is_all_day = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=sa.text("false"),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=_utc_now,
        onupdate=_utc_now,
    )

    connection = relationship("GoogleCalendarConnection", back_populates="busy_blocks")
