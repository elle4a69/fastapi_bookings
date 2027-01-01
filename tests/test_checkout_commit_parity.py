"""Tests for checkout_commit parity with BookingCommandService (Phase 1B)."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import json
from types import SimpleNamespace
from unittest.mock import patch

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models import (
    Booking,
    BookingSlotAllocation,
    Client,
    Invoice,
    InvoiceLine,
    Provider,
    Service,
    ServiceProvider,
    Tenant,
)
from app.models.outbox import BookingEvent, BookingEventType, OutboxEvent
from app.models.schedule import ProviderWorkDay


def test_checkout_commit_creates_slot_allocations_and_outbox_atomically_with_invoice(
    client, db_session
):
    """checkout_commit must create Booking, BookingSlotAllocation, OutboxEvent, BookingEvent, and Invoice atomically."""
    tenant = Tenant(
        name="Checkout Parity Tenant",
        subdomain="checkout-parity",
        timezone="UTC",
        allow_in_call=True,
    )
    db_session.add(tenant)
    db_session.flush()

    client_obj = Client(
        tenant_id=tenant.id,
        name="Checkout Client",
        email="checkout-client@example.com",
        phone="+61400000123",
    )
    provider = Provider(
        tenant_id=tenant.id,
        name="Checkout Provider",
        active=True,
    )
    service = Service(
        tenant_id=tenant.id,
        name="Checkout Service",
        duration=60,
        price=120.0,
        deposit_amount=50.0,
        active=True,
        buffer_before=0,
        buffer_after=0,
    )
    db_session.add_all([client_obj, provider, service])
    db_session.flush()

    db_session.add(
        ServiceProvider(
            tenant_id=tenant.id,
            service_id=service.id,
            provider_id=provider.id,
        )
    )

    target_date = (datetime.now(timezone.utc) + timedelta(days=4)).date()
    start_time = datetime.combine(target_date, time(hour=10), tzinfo=timezone.utc)
    end_time = start_time + timedelta(minutes=60)

    db_session.add(
        ProviderWorkDay(
            tenant_id=tenant.id,
            provider_id=provider.id,
            weekday=start_time.weekday(),
            start_time="08:00",
            end_time="18:00",
            is_working=True,
        )
    )
    db_session.commit()

    token = create_access_token({"sub": tenant.subdomain})
    headers = {"X-Tenant": tenant.subdomain, "X-Token": token}
    payload = {
        "stripe_session_id": "cs_test_parity_001",
        "client_id": client_obj.id,
        "provider_id": provider.id,
        "service_id": service.id,
        "start_time": start_time.isoformat(),
        "end_time": end_time.isoformat(),
        "idempotency_key": "checkout-parity-idem-1",
    }

    with patch(
        "stripe.checkout.Session.retrieve",
        return_value=SimpleNamespace(payment_status="paid"),
    ):
        resp = client.post("/api/public/checkout/commit", json=payload, headers=headers)

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    booking_id = body["data"]["booking_id"]
    invoice_id = body["data"]["invoice_id"]

    booking = db_session.query(Booking).filter(Booking.id == booking_id).one()
    assert booking.status == BookingStatus.CONFIRMED
    assert booking.version == 1

    allocs = (
        db_session.query(BookingSlotAllocation)
        .filter(BookingSlotAllocation.booking_id == booking_id)
        .all()
    )
    assert len(allocs) > 0

    outbox_events = (
        db_session.query(OutboxEvent)
        .filter(
            OutboxEvent.tenant_id == tenant.id,
            OutboxEvent.type == "booking.created",
        )
        .all()
    )
    assert any(
        json.loads(evt.payload).get("id") == booking_id for evt in outbox_events
    )

    booking_events = (
        db_session.query(BookingEvent)
        .filter(
            BookingEvent.booking_id == booking_id,
            BookingEvent.type == BookingEventType.CREATED,
        )
        .all()
    )
    assert len(booking_events) == 1

    invoice = db_session.query(Invoice).filter(Invoice.id == invoice_id).one()
    assert invoice.booking_id == booking_id
    assert invoice.status == "paid"
    lines = (
        db_session.query(InvoiceLine)
        .filter(InvoiceLine.invoice_id == invoice_id)
        .all()
    )
    assert len(lines) == 1
