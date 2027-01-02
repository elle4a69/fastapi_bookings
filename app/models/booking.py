"""Booking model.

Represents an appointment between a client and a provider for a given
service at a specific time. The status of a booking follows the
finite state machine defined in :mod:`..core.state_machine`.
"""

import enum
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import Boolean, Column, DateTime, Enum, Float, ForeignKey, Integer, Numeric, String, Text, Index, UniqueConstraint, text
from sqlalchemy.orm import relationship

from ..db.database import Base
from ..core.state_machine import BookingStatus


class ServiceMode(str, enum.Enum):
    IN_CALL = "in_call"
    OUT_CALL = "out_call"



class Booking(Base):
    __tablename__ = "bookings"

    __table_args__ = (
        Index(
            "uq_active_bookings",
            "provider_id",
            "start_time",
            unique=True,
            sqlite_where=text("status NOT IN ('CANCELLED', 'cancelled')"),
            postgresql_where=text("status != 'CANCELLED'::bookingstatus"),
        ),
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_tenant_booking_idempotency"),
    )

    id = Column(Integer, primary_key=True, index=True)
    tenant_id = Column(Integer, ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False, index=True)
    client_id = Column(Integer, ForeignKey("clients.id"), nullable=False)
    # Name supplied for this appointment; historical bookings may be unknown.
    client_name = Column(String(200), nullable=True)
    provider_id = Column(Integer, ForeignKey("providers.id"), nullable=False)
    service_id = Column(Integer, ForeignKey("services.id"), nullable=False)
    location_id = Column(Integer, ForeignKey("locations.id"), nullable=True)
    series_id = Column(Integer, ForeignKey("booking_series.id"), nullable=True)
    start_time = Column(DateTime(timezone=True), nullable=False)
    end_time = Column(DateTime(timezone=True), nullable=False)
    status = Column(Enum(BookingStatus), default=BookingStatus.PENDING, nullable=False)
    notes = Column(Text, nullable=True)
    idempotency_key = Column(String, nullable=True, index=True)

    # In-Call / Out-Call Delivery & Travel Snapshot
    service_mode = Column(String, default=ServiceMode.IN_CALL.value, nullable=False)
    client_suburb = Column(String, nullable=True)
    client_postcode = Column(String, nullable=True)
    service_address = Column(String, nullable=True)
    chargeable_travel_distance_km = Column(Float, nullable=True)
    chargeable_travel_fee = Column(Numeric(10, 2), nullable=True)

    # Phase 4: Dynamic Itinerary & Conflict Sentinel
    has_itinerary_conflict = Column(Boolean, default=False, nullable=False, server_default=text("false"))
    itinerary_conflict = Column(Text, nullable=True)

    # Phase 3: Buffer Override & Minute-Level Forecast Fields
    ignore_buffers = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    forecast_arrival_time = Column(DateTime(timezone=True), nullable=True)
    forecast_start_time = Column(DateTime(timezone=True), nullable=True)
    forecast_end_time = Column(DateTime(timezone=True), nullable=True)

    # Port 2B: Client self-service reschedule limit counter
    reschedule_count = Column(Integer, default=0, nullable=False, server_default=text("0"))

    # Optimistic concurrency & lifecycle timestamps
    version = Column(Integer, nullable=False, default=1, server_default=text("1"))
    actual_arrival_time = Column(DateTime(timezone=True), nullable=True)
    actual_start_time = Column(DateTime(timezone=True), nullable=True)
    actual_end_time = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    no_show_at = Column(DateTime(timezone=True), nullable=True)

    @property
    def itinerary_conflict_reason(self) -> Optional[str]:
        return self.itinerary_conflict

    @itinerary_conflict_reason.setter
    def itinerary_conflict_reason(self, val: Optional[str]) -> None:
        self.itinerary_conflict = val

    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc), nullable=False)

    # Relationships
    tenant = relationship("Tenant")
    client = relationship("Client", back_populates="bookings")
    provider = relationship("Provider", back_populates="bookings")
    service = relationship("Service", back_populates="bookings")
    location = relationship("Location", back_populates="bookings")
    series = relationship("BookingSeries", back_populates="bookings")

    # Resources allocated to this booking
    resource_allocations = relationship(
        "BookingResourceAllocation",
        back_populates="booking",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    # Slot allocations for atomic first-submit-wins concurrency
    slot_allocations = relationship(
        "BookingSlotAllocation",
        back_populates="booking",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    def __repr__(self) -> str:
        return f"<Booking id={self.id} status={self.status}>"