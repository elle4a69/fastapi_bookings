from datetime import datetime, timezone
import secrets
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, JSON, String, Text, text
from sqlalchemy.orm import relationship
from ..db.database import Base


class SmsArrivalSession(Base):
    __tablename__ = "sms_arrival_sessions"

    id = Column(Integer, primary_key=True, index=True)
    booking_id = Column(Integer, ForeignKey("bookings.id", ondelete="CASCADE"), nullable=False, index=True)
    conversation_id = Column(Integer, ForeignKey("sms_conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    token = Column(String, unique=True, index=True, default=lambda: secrets.token_urlsafe(32), nullable=False)
    status = Column(String(32), nullable=False, default="invited", server_default=text("'invited'"), index=True)
    arrived_at = Column(DateTime(timezone=True), nullable=True)
    acknowledged_at = Column(DateTime(timezone=True), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    room_details_sent_at = Column(DateTime(timezone=True), nullable=True)
    last_alert_at = Column(DateTime(timezone=True), nullable=True)
    next_alert_at = Column(DateTime(timezone=True), nullable=True)
    deferred_loud_alert_at = Column(DateTime(timezone=True), nullable=True)
    deferred_wait_msg_due_at = Column(DateTime(timezone=True), nullable=True)
    deferred_ai_reply_due_at = Column(DateTime(timezone=True), nullable=True)
    provider_manual_reply_at = Column(DateTime(timezone=True), nullable=True)
    followup_alert_at = Column(DateTime(timezone=True), nullable=True)
    followup_reason = Column(String(64), nullable=True)
    followup_alert_active = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    alert_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    booking_end_alarm_at = Column(DateTime(timezone=True), nullable=True)
    booking_end_alarm_active = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    booking_end_alarm_acked_at = Column(DateTime(timezone=True), nullable=True)
    booking_end_alarm_count = Column(Integer, nullable=False, default=0, server_default=text("0"))
    voice_guard_until = Column(DateTime(timezone=True), nullable=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    last_activity_at = Column(DateTime(timezone=True), nullable=True)
    concierge_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    last_customer_activity_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    # Relationships
    booking = relationship("Booking")
    conversation = relationship("SmsConversation")
    messages = relationship(
        "SmsArrivalMessage",
        back_populates="arrival_session",
        cascade="all, delete-orphan",
        order_by="SmsArrivalMessage.id.asc()",
    )
    call_signals = relationship(
        "SmsArrivalCallSignal",
        back_populates="arrival_session",
        cascade="all, delete-orphan",
        order_by="SmsArrivalCallSignal.id.asc()",
    )
    call_sessions = relationship(
        "SmsArrivalCallSession",
        back_populates="arrival_session",
        cascade="all, delete-orphan",
        order_by="SmsArrivalCallSession.id.desc()",
    )

    def __repr__(self) -> str:
        return f"<SmsArrivalSession id={self.id} booking_id={self.booking_id} arrived_at={self.arrived_at}>"


class SmsArrivalMessage(Base):
    __tablename__ = "arrival_messages"

    id = Column(Integer, primary_key=True, index=True)
    arrival_session_id = Column(
        Integer,
        ForeignKey("sms_arrival_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sender_type = Column(String(32), nullable=False)
    sender_user_id = Column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    body = Column(Text, nullable=False)
    media_rel_path = Column(String(255), nullable=True)
    ai_metadata = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    # Relationships
    arrival_session = relationship("SmsArrivalSession", back_populates="messages")

    def __repr__(self) -> str:
        return (
            f"<SmsArrivalMessage id={self.id} arrival_session_id={self.arrival_session_id} "
            f"sender_type={self.sender_type}>"
        )


class SmsArrivalCallSignal(Base):
    __tablename__ = "arrival_call_signals"

    id = Column(Integer, primary_key=True, index=True)
    arrival_session_id = Column(
        Integer,
        ForeignKey("sms_arrival_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    call_id = Column(String(64), nullable=False, index=True)
    sender_role = Column(String(16), nullable=False)
    signal_type = Column(String(32), nullable=False)
    payload = Column(Text, nullable=False)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    arrival_session = relationship("SmsArrivalSession", back_populates="call_signals")

    def __repr__(self) -> str:
        return (
            f"<SmsArrivalCallSignal id={self.id} arrival_session_id={self.arrival_session_id} "
            f"call_id={self.call_id} signal_type={self.signal_type}>"
        )


class SmsArrivalCallSession(Base):
    __tablename__ = "arrival_call_sessions"

    id = Column(Integer, primary_key=True, index=True)
    arrival_session_id = Column(
        Integer,
        ForeignKey("sms_arrival_sessions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    caller = Column(String(16), nullable=False)
    status = Column(
        String(24),
        nullable=False,
        default="ringing",
        server_default=text("'ringing'"),
        index=True,
    )
    offer_sdp = Column(Text, nullable=True)
    answer_sdp = Column(Text, nullable=True)
    client_candidates_json = Column(JSON, nullable=True)
    provider_candidates_json = Column(JSON, nullable=True)
    sms_wake_sent = Column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("false"),
    )
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    answered_at = Column(DateTime(timezone=True), nullable=True)
    ended_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    arrival_session = relationship("SmsArrivalSession", back_populates="call_sessions")

    def __repr__(self) -> str:
        return (
            f"<SmsArrivalCallSession id={self.id} arrival_session_id={self.arrival_session_id} "
            f"caller={self.caller} status={self.status}>"
        )
