"""Tenant-scoped operational settings for Arrivals v2, Mobile App, Quick Replies, and Voice Trigger."""

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    Text,
    text,
)
from sqlalchemy.orm import relationship

from ..db.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class TenantOperationalSettings(Base):
    """Per-tenant operational configuration for Arrivals v2, WebRTC, Quick Replies, and Mobile App."""

    __tablename__ = "tenant_operational_settings"

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(
        Integer,
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )

    # Arrival v2 window & policy
    arrival_window_before_minutes = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    arrival_window_after_minutes = Column(
        Integer, nullable=False, default=30, server_default=text("30")
    )
    client_manage_cutoff_minutes = Column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    voice_call_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    arrival_chat_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    allow_call_before_checkin = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    require_checkin_for_chat_and_call = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )

    # Arrival guest instructions & media
    arrival_address = Column(
        String(500), nullable=False, default="", server_default=text("''")
    )
    arrival_parking_instructions = Column(
        Text, nullable=False, default="", server_default=text("''")
    )
    arrival_parking_image_rel_path = Column(String(255), nullable=True)
    arrival_google_maps_url = Column(
        String(2000), nullable=False, default="", server_default=text("''")
    )
    arrival_welcome_message = Column(
        Text,
        nullable=False,
        default="You'll receive instructions to find my apartment. I'll send instructions here, so don't close this window.",
        server_default=text(
            "'You''ll receive instructions to find my apartment. I''ll send instructions here, so don''t close this window.'"
        ),
    )

    # 6 canonical arrival quick reply slots (JSON list of {slot, label, message, image_rel_path?})
    arrival_quick_replies_json = Column(JSON, nullable=True)

    # Mobile / Android App & SMS trigger settings
    arrival_trigger_sms_numbers_json = Column(JSON, nullable=True)
    arrival_trigger_sms_keywords_json = Column(JSON, nullable=True)
    new_booking_chime_count = Column(
        Integer, nullable=False, default=2, server_default=text("2")
    )

    # WebRTC STUN / TURN overrides (empty = fall back to env WEBRTC_* / ARRIVAL_WEBRTC_ICE_SERVERS_JSON)
    webrtc_stun_urls_json = Column(JSON, nullable=True)
    webrtc_turn_urls_json = Column(JSON, nullable=True)
    webrtc_turn_username = Column(
        String(255), nullable=False, default="", server_default=text("''")
    )
    webrtc_turn_password = Column(
        String(255), nullable=False, default="", server_default=text("''")
    )
    webrtc_force_relay = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # Voice-activated offline deterrence trigger settings
    voice_trigger_enabled = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    voice_trigger_phrase = Column(
        String(100),
        nullable=False,
        default="emergency",
        server_default=text("'emergency'"),
    )
    voice_trigger_message_1 = Column(
        String(300),
        nullable=False,
        default="Your current location and request for assistance has been sent to Police.",
        server_default=text(
            "'Your current location and request for assistance has been sent to Police.'"
        ),
    )
    voice_trigger_message_2 = Column(
        String(300),
        nullable=False,
        default="Monitoring continues. Help is on the way.",
        server_default=text("'Monitoring continues. Help is on the way.'"),
    )

    # Browser alarm defaults (synced across admin sessions)
    browser_alarm_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    browser_alarm_volume = Column(
        Integer, nullable=False, default=65, server_default=text("65")
    )

    # Late-Client Appointment Monitor (Port 3)
    appointment_workflow_enabled = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    appointment_grace_minutes = Column(
        Integer, nullable=False, default=5, server_default=text("5")
    )
    appointment_followup_interval_minutes = Column(
        Integer, nullable=False, default=10, server_default=text("10")
    )
    appointment_max_followups = Column(
        Integer, nullable=False, default=2, server_default=text("2")
    )
    appointment_no_show_threshold_minutes = Column(
        Integer, nullable=False, default=25, server_default=text("25")
    )
    appointment_ignore_buffer_on_late_reschedule = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    appointment_auto_reschedule_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    appointment_escalate_on_conflict = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )

    # Global SMS AI / Training Mode toggles (Batch A P0-1)
    global_ai_enabled = Column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    training_mode_enabled = Column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )

    # Monotonic config version for SSE config_updated invalidation
    config_version = Column(
        Integer, nullable=False, default=1, server_default=text("1")
    )

    created_at = Column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at = Column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    tenant = relationship("Tenant")

    def __repr__(self) -> str:
        return (
            f"<TenantOperationalSettings id={self.id} tenant_id={self.tenant_id} "
            f"config_version={self.config_version}>"
        )
