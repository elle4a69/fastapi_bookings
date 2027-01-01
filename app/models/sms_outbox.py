from datetime import datetime, timezone
from sqlalchemy import Column, DateTime, Integer, ForeignKey, Text, String, JSON, text
from sqlalchemy.orm import relationship
from ..db.database import Base

class SmsOutboundJob(Base):
    __tablename__ = "sms_outbound_jobs"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True, index=True)
    message_id = Column(Integer, ForeignKey("sms_messages.id", ondelete="CASCADE"), nullable=False, index=True)
    sms_account_id = Column(Integer, ForeignKey("sms_accounts.id", ondelete="CASCADE"), nullable=True, index=True)
    status = Column(String, default="PENDING", nullable=False, index=True)  # 'PENDING', 'PROCESSING', 'SUCCESS', 'FAILED', 'SUPPRESSED'
    retry_count = Column(Integer, default=0, nullable=False)
    max_attempts = Column(Integer, default=5, server_default=text("5"), nullable=False)
    correlation_id = Column(String(64), nullable=True, index=True)
    lease_owner = Column(String(128), nullable=True)
    lease_token = Column(String(36), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True, index=True)
    intent_type = Column(String(64), nullable=True)
    expected_booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="SET NULL"), nullable=True, index=True)
    expected_booking_version = Column(Integer, nullable=True)
    expected_booking_status = Column(String(32), nullable=True)
    expected_booking_start_at = Column(DateTime(timezone=True), nullable=True)
    dispatch_disposition = Column(String(32), nullable=True)
    suppression_reason = Column(String(128), nullable=True)
    error_log = Column(Text, nullable=True)
    
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    processed_at = Column(DateTime(timezone=True), nullable=True)

    # Relationships
    tenant = relationship("Tenant")
    message = relationship("SmsMessage")
    sms_account = relationship("SmsAccount")

    def __repr__(self) -> str:
        return f"<SmsOutboundJob id={self.id} tenant_id={self.tenant_id} message_id={self.message_id} status={self.status}>"


class SmsAiJob(Base):
    __tablename__ = "sms_ai_jobs"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True, index=True)
    conversation_id = Column(Integer, ForeignKey("sms_conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    customer_turn_ref = Column(String, nullable=False, index=True)
    job_type = Column(String(32), default="ai_reply", nullable=False)  # 'ai_reply', 'first_contact_autoresponder'
    source_message_id = Column(Integer, ForeignKey("sms_messages.id", ondelete="SET NULL"), nullable=True)
    status = Column(String, default="PENDING", nullable=False, index=True)  # 'PENDING', 'PROCESSING', 'CANCELLED', 'PROCESSED', 'FAILED'
    retry_count = Column(Integer, default=0, server_default=text("0"), nullable=False)
    correlation_id = Column(String(64), nullable=True)
    lease_owner = Column(String(128), nullable=True)
    lease_token = Column(String(36), nullable=True)
    
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    run_at = Column(DateTime(timezone=True), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True, index=True)

    # Relationships
    tenant = relationship("Tenant")
    conversation = relationship("SmsConversation")

    def __repr__(self) -> str:
        return f"<SmsAiJob id={self.id} tenant_id={self.tenant_id} conversation_id={self.conversation_id} status={self.status}>"


class SmsConversationEvent(Base):
    __tablename__ = "sms_conversation_events"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True, index=True)
    conversation_id = Column(Integer, ForeignKey("sms_conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    type = Column(String, nullable=False, index=True)  # e.g., 'arrival', 'takeover', 'ai-reply-skipped', 'ai-reply-cancelled'
    meta = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    # Relationships
    tenant = relationship("Tenant")
    conversation = relationship("SmsConversation")

    def __repr__(self) -> str:
        return f"<SmsConversationEvent id={self.id} tenant_id={self.tenant_id} conversation_id={self.conversation_id} type={self.type}>"


class SmsNote(Base):
    __tablename__ = "sms_notes"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=True, index=True)
    conversation_id = Column(Integer, ForeignKey("sms_conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    author_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    text = Column(Text, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    # Relationships
    tenant = relationship("Tenant")
    conversation = relationship("SmsConversation")
    author = relationship("User")

    def __repr__(self) -> str:
        return f"<SmsNote id={self.id} tenant_id={self.tenant_id} conversation_id={self.conversation_id} author_id={self.author_id}>"
