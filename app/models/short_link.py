"""Native Postgres ShortLink model for general and encrypted arrival redirects."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Column, DateTime, ForeignKey, Integer, String, Text, text
from sqlalchemy.orm import relationship

from ..core.config import settings
from ..db.database import Base


def _get_short_link_fernet() -> Fernet:
    """Derive a domain-separated Fernet cipher from settings.SECRET_KEY.

    Fails closed when SECRET_KEY is empty or unconfigured.
    """
    secret = (settings.SECRET_KEY or "").strip()
    if not secret:
        raise ValueError("SECRET_KEY must be configured to encrypt or decrypt arrival short links.")
    digest = hashlib.sha256(f"short-link-fragment:{secret}".encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_arrival_fragment(raw_token: str) -> str:
    """Encrypt a raw arrival bearer token for storage in short_links.encrypted_fragment."""
    normalized = (raw_token or "").strip()
    if not normalized:
        raise ValueError("Arrival token must not be empty.")
    fernet = _get_short_link_fernet()
    return fernet.encrypt(normalized.encode("utf-8")).decode("utf-8")


def decrypt_arrival_fragment(encrypted_fragment: str) -> str:
    """Decrypt a stored arrival fragment. Fails closed on invalid/corrupted ciphertext."""
    if not encrypted_fragment or not isinstance(encrypted_fragment, str):
        raise ValueError("Missing encrypted arrival fragment.")
    fernet = _get_short_link_fernet()
    try:
        raw = fernet.decrypt(encrypted_fragment.encode("utf-8")).decode("utf-8").strip()
    except (InvalidToken, ValueError, TypeError) as exc:
        raise ValueError("Failed to decrypt arrival short link fragment.") from exc
    if not raw:
        raise ValueError("Decrypted arrival fragment is empty.")
    return raw


class ShortLink(Base):
    """Tenant-scoped short URL persisted in PostgreSQL/SQLite.

    - ``kind="general"`` stores a validated ``target_url`` and resolves via ``GET /s/{code}``.
    - ``kind="arrival"`` stores NO plaintext token in ``target_url`` (must be NULL);
      instead it stores a Fernet-encrypted token in ``encrypted_fragment`` linked to
      ``sms_arrival_sessions.id`` and resolves via ``GET /a/{code}`` to ``/arrive#<token>``.
    """

    __tablename__ = "short_links"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    code = Column(String(32), unique=True, index=True, nullable=False)
    kind = Column(
        String(32),
        nullable=False,
        default="general",
        server_default=text("'general'"),
    )
    target_url = Column(Text, nullable=True)
    encrypted_fragment = Column(Text, nullable=True)
    arrival_session_id = Column(
        Integer,
        ForeignKey("sms_arrival_sessions.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    created_by_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    click_count = Column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
    )
    last_accessed_at = Column(DateTime(timezone=True), nullable=True)
    revoked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    tenant = relationship("Tenant")
    arrival_session = relationship("SmsArrivalSession")
    created_by = relationship("User")

    def __repr__(self) -> str:
        return f"<ShortLink id={self.id} tenant_id={self.tenant_id} kind={self.kind} code={self.code}>"
