"""SMS Booking Proposal model for two-stage conversational SMS booking.

Stage 1 (LLM tool ``propose_booking``) validates live availability and persists
a short-lived ``SmsBookingProposal`` with status ``awaiting_confirmation`` —
creating ZERO ``Booking`` rows and ZERO ``ReservedTime`` holds.

Stage 2 (deterministic server-side confirmation in ``ai_orchestrator.py`` on a
subsequent customer turn) locks the proposal row, enforces cross-turn
confirmation, and executes the atomic booking transaction.
"""

from datetime import datetime, timezone
import secrets

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import relationship

from ..db.database import Base


def _generate_proposal_token() -> str:
    return secrets.token_urlsafe(24)


class SmsBookingProposal(Base):
    """Short-lived server-owned proposal awaiting explicit customer confirmation."""

    __tablename__ = "sms_booking_proposals"

    id = Column(Integer, primary_key=True, index=True)
    proposal_token = Column(
        String(64),
        unique=True,
        nullable=False,
        index=True,
        default=_generate_proposal_token,
    )
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider_id = Column(
        Integer,
        ForeignKey("providers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    sms_account_id = Column(
        Integer,
        ForeignKey("sms_accounts.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    conversation_id = Column(
        Integer,
        ForeignKey("sms_conversations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    service_id = Column(
        Integer,
        ForeignKey("services.id", ondelete="CASCADE"),
        nullable=False,
    )
    location_id = Column(
        Integer,
        ForeignKey("locations.id", ondelete="SET NULL"),
        nullable=True,
    )
    client_id = Column(
        Integer,
        ForeignKey("clients.id", ondelete="SET NULL"),
        nullable=True,
    )
    booking_id = Column(
        Integer,
        ForeignKey("bookings.id", ondelete="SET NULL"),
        nullable=True,
    )
    start_time = Column(DateTime(timezone=True), nullable=False)
    end_time = Column(DateTime(timezone=True), nullable=False)
    service_mode = Column(String(20), default="in_call", nullable=False)
    client_name = Column(String(255), nullable=True)
    service_address = Column(Text, nullable=True)
    notes = Column(Text, nullable=True)
    created_turn_ref = Column(String(128), nullable=False)
    confirmed_turn_ref = Column(String(128), nullable=True)
    status = Column(
        String(32),
        default="awaiting_confirmation",
        nullable=False,
        index=True,
    )
    expires_at = Column(DateTime(timezone=True), nullable=False)
    created_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        nullable=False,
    )
    updated_at = Column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
        nullable=False,
    )

    __table_args__ = (
        Index(
            "ix_sms_booking_proposals_conv_status",
            "tenant_id",
            "conversation_id",
            "status",
        ),
    )

    # Relationships
    tenant = relationship("Tenant")
    provider = relationship("Provider")
    sms_account = relationship("SmsAccount")
    conversation = relationship("SmsConversation")
    service = relationship("Service")
    location = relationship("Location")
    client = relationship("Client")
    booking = relationship("Booking")

    def __repr__(self) -> str:
        return (
            f"<SmsBookingProposal id={self.id} tenant_id={self.tenant_id} "
            f"conversation_id={self.conversation_id} status={self.status}>"
        )
