import base64
from datetime import datetime, timezone
import hashlib
import json
import logging
import uuid
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Boolean, Column, DateTime, Integer, String, ForeignKey, Text, JSON
from sqlalchemy.orm import relationship
from ..core.config import settings
from ..db.database import Base

logger = logging.getLogger(__name__)


def _get_credentials_fernet() -> Fernet:
    """Derive a Fernet cipher from settings.SECRET_KEY, failing closed if unconfigured."""
    secret = (settings.SECRET_KEY or "").strip()
    if not secret:
        raise ValueError("SECRET_KEY must be configured to encrypt or decrypt SMS account credentials.")
    key_bytes = hashlib.sha256(secret.encode("utf-8")).digest()
    fernet_key = base64.urlsafe_b64encode(key_bytes)
    return Fernet(fernet_key)


class SmsAccount(Base):
    __tablename__ = "sms_accounts"

    id = Column(Integer, primary_key=True, index=True)
    public_id = Column(String, unique=True, index=True, default=lambda: str(uuid.uuid4()), nullable=False)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    provider_id = Column(Integer, ForeignKey("providers.id", ondelete="CASCADE"), nullable=False, index=True)
    transport_type = Column(String, nullable=False)  # 'simulator', 'mobilemessage', 'android_gateway'
    display_name = Column(String, nullable=False)
    sender_address = Column(String, nullable=False)  # E.164 phone number
    _credentials = Column("credentials", JSON, nullable=True)  # Mapped database column
    is_enabled = Column(Boolean, default=True, nullable=False)

    @property
    def credentials(self) -> dict:
        """Decrypts and returns credentials from the database JSON field. Fails closed on errors."""
        if not self._credentials:
            return {}
        if isinstance(self._credentials, dict) and "encrypted_data" in self._credentials:
            fernet = _get_credentials_fernet()
            encrypted_str = self._credentials["encrypted_data"]
            if not isinstance(encrypted_str, str) or not encrypted_str:
                raise ValueError(f"Corrupted encrypted credentials payload for SmsAccount {self.id}.")
            try:
                decrypted_bytes = fernet.decrypt(encrypted_str.encode("utf-8"))
                decoded = json.loads(decrypted_bytes.decode("utf-8"))
            except (InvalidToken, ValueError, TypeError) as exc:
                logger.error("Failed to decrypt credentials for SmsAccount %s.", self.id)
                raise ValueError(f"Failed to decrypt credentials for SmsAccount {self.id}.") from exc
            if not isinstance(decoded, dict):
                raise ValueError(f"Decrypted credentials for SmsAccount {self.id} must be a JSON object.")
            return decoded
        if isinstance(self._credentials, dict):
            return dict(self._credentials)
        raise ValueError(f"Invalid stored credentials format for SmsAccount {self.id}.")

    @credentials.setter
    def credentials(self, value: dict):
        """Encrypts credentials before storing them in the database JSON field. Fails closed on errors."""
        if value is None or value == {}:
            self._credentials = {}
            return
        if not isinstance(value, dict):
            raise ValueError("SMS account credentials must be a dictionary.")
        fernet = _get_credentials_fernet()
        try:
            serialized = json.dumps(value)
            encrypted_str = fernet.encrypt(serialized.encode("utf-8")).decode("utf-8")
        except Exception as exc:
            logger.error("Failed to encrypt credentials for SmsAccount %s.", self.id)
            raise ValueError(f"Failed to encrypt credentials for SmsAccount {self.id}.") from exc
        self._credentials = {"encrypted_data": encrypted_str}
    
    # Autoresponder config
    autoresponder_enabled = Column(Boolean, default=False, nullable=False)
    autoresponder_text = Column(Text, nullable=True)
    autoresponder_cooldown_days = Column(Integer, default=30, nullable=False)
    autoresponder_delay_seconds = Column(Integer, default=0, nullable=False)
    
    # AI controls
    ai_enabled = Column(Boolean, default=False, nullable=False)
    ai_mode = Column(String, default="off", nullable=False)  # off, draft, autopilot, paused
    line_prompt = Column(Text, nullable=True)
    ai_debounce_min_seconds = Column(Integer, default=30, nullable=False)
    ai_debounce_max_seconds = Column(Integer, default=120, nullable=False)
    restrict_au_mobile_only = Column(Boolean, default=True, nullable=False)
    
    catchup_cutoff_days = Column(Integer, default=30, nullable=False)
    
    # Rate Limiting & Quiet Hours
    throughput_limit = Column(Integer, default=60, nullable=False)
    quiet_hours_start = Column(String, nullable=True)
    quiet_hours_end = Column(String, nullable=True)
    
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    # Relationships
    tenant = relationship("Tenant")
    provider = relationship("Provider")

    def __repr__(self) -> str:
        return f"<SmsAccount id={self.id} display_name={self.display_name} transport_type={self.transport_type}>"
