"""ORM models for Native Bulk SMS Campaigns and Per-Account SMS Opt-Outs."""

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import relationship

from ..db.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class SmsOptOut(Base):
    """Per-account SMS opt-out record keyed by (tenant_id, sms_account_id, phone_e164)."""

    __tablename__ = "sms_opt_outs"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id",
            "sms_account_id",
            "phone_e164",
            name="uq_sms_opt_outs_tenant_account_phone",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sms_account_id = Column(
        Integer,
        ForeignKey("sms_accounts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    phone_e164 = Column(String(32), nullable=False, index=True)
    opted_out = Column(
        Boolean, default=True, server_default=text("true"), nullable=False, index=True
    )
    source = Column(
        String(32),
        default="inbound_stop",
        server_default=text("'inbound_stop'"),
        nullable=False,
    )  # inbound_stop | inbound_unstop | admin_manual
    last_keyword = Column(String(32), nullable=True)
    opted_out_at = Column(DateTime(timezone=True), nullable=True)
    opted_in_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    tenant = relationship("Tenant")
    sms_account = relationship("SmsAccount")

    def __repr__(self) -> str:
        return (
            f"<SmsOptOut id={self.id} tenant_id={self.tenant_id} "
            f"sms_account_id={self.sms_account_id} opted_out={self.opted_out}>"
        )


class BulkSmsCampaign(Base):
    """Tenant-scoped rate-limited, time-windowed bulk SMS campaign."""

    __tablename__ = "bulk_sms_campaigns"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    sms_account_id = Column(
        Integer,
        ForeignKey("sms_accounts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    created_by_id = Column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    name = Column(String(160), nullable=False)
    body_template = Column(Text, nullable=False)
    include_opt_out_footer = Column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    hide_from_thread = Column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    status = Column(
        String(32),
        default="draft",
        server_default=text("'draft'"),
        nullable=False,
        index=True,
    )  # draft | scheduled | running | paused | completed | cancelled | failed
    timezone = Column(
        String(64),
        default="Australia/Sydney",
        server_default=text("'Australia/Sydney'"),
        nullable=False,
    )
    send_window_start = Column(
        String(5), default="09:00", server_default=text("'09:00'"), nullable=False
    )
    send_window_end = Column(
        String(5), default="19:00", server_default=text("'19:00'"), nullable=False
    )
    rate_per_minute = Column(
        Integer, default=6, server_default=text("6"), nullable=False
    )
    scheduled_at = Column(DateTime(timezone=True), nullable=True, index=True)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    paused_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    last_dispatched_at = Column(DateTime(timezone=True), nullable=True)
    next_send_at = Column(DateTime(timezone=True), nullable=True, index=True)
    pause_reason = Column(String(255), nullable=True)
    lease_token = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    total_recipients = Column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    sent_count = Column(Integer, default=0, server_default=text("0"), nullable=False)
    failed_count = Column(Integer, default=0, server_default=text("0"), nullable=False)
    skipped_opt_out_count = Column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    tenant = relationship("Tenant")
    sms_account = relationship("SmsAccount")
    created_by = relationship("User")
    recipients = relationship(
        "BulkSmsRecipient",
        back_populates="campaign",
        cascade="all, delete-orphan",
        order_by="BulkSmsRecipient.position",
    )

    def __repr__(self) -> str:
        return (
            f"<BulkSmsCampaign id={self.id} tenant_id={self.tenant_id} "
            f"status={self.status}>"
        )


class BulkSmsRecipient(Base):
    """Individual recipient row for a bulk SMS campaign."""

    __tablename__ = "bulk_sms_recipients"
    __table_args__ = (
        UniqueConstraint(
            "campaign_id",
            "phone_e164",
            name="uq_bulk_sms_recipients_campaign_phone",
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True
    )
    campaign_id = Column(
        Integer,
        ForeignKey("bulk_sms_campaigns.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    client_id = Column(
        Integer, ForeignKey("clients.id", ondelete="SET NULL"), nullable=True, index=True
    )
    phone_e164 = Column(String(32), nullable=False, index=True)
    recipient_name = Column(String(160), nullable=True)
    rendered_body = Column(Text, nullable=False)
    position = Column(Integer, default=0, server_default=text("0"), nullable=False)
    status = Column(
        String(32),
        default="pending",
        server_default=text("'pending'"),
        nullable=False,
        index=True,
    )  # pending | sending | sent | failed | skipped_opt_out | cancelled
    attempt_count = Column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    provider_message_id = Column(String(128), nullable=True)
    error_code = Column(String(128), nullable=True)
    lease_token = Column(String(64), nullable=True)
    lease_expires_at = Column(DateTime(timezone=True), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    tenant = relationship("Tenant")
    campaign = relationship("BulkSmsCampaign", back_populates="recipients")
    client = relationship("Client")

    def __repr__(self) -> str:
        return (
            f"<BulkSmsRecipient id={self.id} campaign_id={self.campaign_id} "
            f"status={self.status}>"
        )
