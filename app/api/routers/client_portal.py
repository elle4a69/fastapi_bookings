"""Client Self-Service Portal & Dispute Center API router.

Provides endpoints for:
- Client passwordless OTP authentication & token issuance
- Client profile inspection
- Client booking overview, 1-tap reschedule, and 1-tap cancellation
- Client invoice and receipt lookup
- Client quality dispute lodging & status tracking
- Admin dispute triage and resolution
"""

import hashlib
import random
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from sqlalchemy import or_, func
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError

from ...core.config import settings
from ...core.redis import get_redis_client
from ...core.security import create_access_token
from ...core.state_machine import BookingStatus, is_valid_transition
from ...db.database import get_db
from ...services import slot_allocation_service, scheduling_service
from ...services.scheduling_utils import resolve_effective_buffers
from ...services.outbox_service import create_outbox_event
from ...services.sms.arrival_event_broker import arrival_event_broker
from ...services.calendar.google_calendar_service import run_booking_google_calendar_sync_in_background
from ...services.booking.itinerary_service import recalculate_provider_itinerary
from ...models.booking import Booking
from ...models.client import Client
from ...models.client_dispute import ClientDispute
from ...models.checkout import Invoice
from ...models.provider import Provider
from ...models.sms_account import SmsAccount
from .phone_verification import _normalise, _phone_digest, _require_identity_constraint, _resolve_verified_phone
from ...services.sms.verification_challenges import issue_verification, consume_verification, verification_source
from ...models.service import Service
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.client_portal import (
    ClientOtpSendRequest,
    ClientOtpVerifyRequest,
    ClientProfile,
    ClientPortalAuthResponse,
    ClientPortalAuthData,
    ClientBookingItem,
    ClientRescheduleRequest,
    ClientCancelRequest,
    ClientInvoiceItem,
    ClientInvoiceLineItem,
    ClientDisputeCreate,
    ClientDisputeResponse,
    AdminDisputeResolveRequest,
)
from ..deps import get_current_tenant, get_current_client, get_current_admin


router = APIRouter(tags=["client_portal"])

OTP_TTL_SECONDS = 600
OTP_RATE_LIMIT_MAX = 3

VERIFY_AND_DELETE_LUA = """
local current = redis.call('get', KEYS[1])
if current and current == ARGV[1] then
    redis.call('del', KEYS[1])
    return 1
else
    return 0
end
"""

# Resilient in-memory fallback stores if Redis is temporarily unreachable
_OTP_FALLBACK: Dict[str, Dict[str, any]] = {}
_OTP_RATE_FALLBACK: Dict[str, List[datetime]] = {}


def _normalize_target(target: str) -> str:
    cleaned = target.strip().lower()
    # If phone digits
    digits = "".join(c for c in cleaned if c.isdigit())
    if len(digits) >= 8 and "@" not in cleaned:
        return digits
    return cleaned


@router.get("/api/portal/auth/providers")
def client_otp_providers(db: Session = Depends(get_db), tenant: Tenant = Depends(get_current_tenant)):
    """List providers with exactly one supported enabled verification sender."""
    pairs = db.query(Provider, SmsAccount).join(SmsAccount, SmsAccount.provider_id == Provider.id).filter(
        Provider.tenant_id == tenant.id, Provider.active.is_(True), Provider.deleted_at.is_(None),
        SmsAccount.tenant_id == tenant.id, SmsAccount.is_enabled.is_(True)).all()
    grouped = {}
    for provider, account in pairs:
        grouped.setdefault(provider.id, []).append((provider, account))
    return {"ok": True, "data": [{"id": pid, "name": entries[0][0].name}
        for pid, entries in grouped.items() if len(entries) == 1
        and entries[0][1].transport_type in ("mobilemessage", "android_gateway")]}


@router.post("/api/portal/auth/send-otp")
async def send_client_otp(payload: ClientOtpSendRequest, request: Request,
                          db: Session = Depends(get_db), tenant: Tenant = Depends(get_current_tenant)):
    _require_identity_constraint(db)
    phone = _normalise(payload.phone_or_email)
    source = verification_source(request)
    challenge_id, outcome = await issue_verification(db, tenant.id, payload.provider_id, phone, source, purpose="portal")
    message = ("We could not confirm delivery. If a code arrives, enter it below."
               if outcome == "unknown" else "Verification code requested. Check your messages.")
    return {"ok": True, "message": message, "challenge_id": challenge_id, "delivery_status": outcome}


@router.post("/api/portal/auth/verify-otp", response_model=ClientPortalAuthResponse)
def verify_client_otp(payload: ClientOtpVerifyRequest, db: Session = Depends(get_db),
                      tenant: Tenant = Depends(get_current_tenant)):
    _require_identity_constraint(db)
    phone = _normalise(payload.phone_or_email)
    consume_verification(tenant.id, payload.provider_id, phone, payload.challenge_id, payload.code, purpose="portal")
    client = _resolve_verified_phone(db, tenant.id, phone)
    token = create_access_token({"sub": str(client.id), "role": "client", "tenant_id": tenant.id,
        "phone_verified": True, "phone_digest": _phone_digest(phone)})
    profile = ClientProfile.model_validate(client).model_copy(update={"name": None})
    return ClientPortalAuthResponse(ok=True, message="Client verified successfully",
        data=ClientPortalAuthData(access_token=token, client=profile))

@router.get("/api/portal/me", response_model=ClientProfile)
def get_client_profile(
    client: Client = Depends(get_current_client),
):
    """Return authenticated client profile details."""
    return ClientProfile.model_validate(client).model_copy(update={"name": None})


@router.get("/api/portal/bookings", response_model=List[ClientBookingItem])
def list_client_bookings(
    client: Client = Depends(get_current_client),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
):
    """List all appointments belonging to the authenticated client."""
    bookings = (
        db.query(Booking)
        .filter(
            Booking.tenant_id == tenant.id,
            Booking.client_id == client.id,
        )
        .order_by(Booking.start_time.asc())
        .all()
    )

    # Preload disputes for client
    disputes = (
        db.query(ClientDispute)
        .filter(
            ClientDispute.tenant_id == tenant.id,
            ClientDispute.client_id == client.id,
        )
        .all()
    )
    dispute_by_booking = {d.booking_id: d for d in disputes if d.booking_id}

    items = []
    now = datetime.now(timezone.utc)
    for b in bookings:
        service_name = b.service.name if b.service else "Service"
        provider_name = b.provider.name if b.provider else "Staff"
        location_name = b.location.name if b.location else "Main Center"
        price = float(b.service.price) if (b.service and b.service.price) else 0.0
        duration = b.service.duration if (b.service and b.service.duration) else int((b.end_time - b.start_time).total_seconds() / 60)

        # Status string
        status_val = b.status.value if hasattr(b.status, "value") else str(b.status)
        is_active = status_val.lower() in ("pending", "confirmed")
        st = b.start_time
        if st.tzinfo is None:
            st = st.replace(tzinfo=timezone.utc)
        is_upcoming = st > now

        disp = dispute_by_booking.get(b.id)


        item = ClientBookingItem(
            client_name=b.client_name,
            id=b.id,
            tenant_id=b.tenant_id,
            client_id=b.client_id,
            provider_id=b.provider_id,
            service_id=b.service_id,
            location_id=b.location_id,
            start_time=b.start_time,
            end_time=b.end_time,
            status=status_val,
            notes=b.notes,
            service_name=service_name,
            provider_name=provider_name,
            location_name=location_name,
            price=price,
            duration=duration,
            can_reschedule=is_active and is_upcoming,
            can_cancel=is_active,
            has_dispute=disp is not None,
            dispute_id=disp.id if disp else None,
            dispute_status=disp.status if disp else None,
        )
        items.append(item)

    return items


@router.post("/api/portal/bookings/{booking_id}/reschedule", response_model=ClientBookingItem)
def client_reschedule_booking(
    booking_id: int,
    payload: ClientRescheduleRequest,
    background_tasks: BackgroundTasks,
    client: Client = Depends(get_current_client),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
):
    """1-Tap Reschedule an upcoming appointment to a new start time."""
    booking = (
        db.query(Booking)
        .filter(
            Booking.id == booking_id,
            Booking.tenant_id == tenant.id,
        )
        .first()
    )

    if not booking or booking.client_id != client.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking not found or not authorized for this client.",
        )

    original_provider_id = booking.provider_id
    provider = db.query(Provider).filter(Provider.id == original_provider_id, Provider.tenant_id == tenant.id).with_for_update().first()
    if not provider:
        raise HTTPException(status_code=409, detail="Provider is no longer available")
    db.refresh(booking, with_for_update=True)
    if booking.provider_id != original_provider_id or booking.client_id != client.id or booking.tenant_id != tenant.id:
        raise HTTPException(status_code=409, detail="Booking changed; please retry")

    current_status = booking.status.value if hasattr(booking.status, "value") else str(booking.status)
    if current_status.lower() not in ("pending", "confirmed", "rescheduled"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Cannot reschedule a booking with status '{current_status}'.",
        )

    # Compute duration
    b_end = booking.end_time.replace(tzinfo=timezone.utc) if booking.end_time.tzinfo is None else booking.end_time
    b_start = booking.start_time.replace(tzinfo=timezone.utc) if booking.start_time.tzinfo is None else booking.start_time
    duration = b_end - b_start
    new_start = payload.start_time
    if new_start.tzinfo is None:
        new_start = new_start.replace(tzinfo=timezone.utc)
    new_end = new_start + duration


    # Check provider conflicting bookings
    conflict = (
        db.query(Booking)
        .filter(
            Booking.tenant_id == tenant.id,
            Booking.provider_id == booking.provider_id,
            Booking.id != booking.id,
            Booking.status.notin_([BookingStatus.CANCELLED, "cancelled", "CANCELLED"]),
            Booking.start_time < new_end,
            Booking.end_time > new_start,
        )
        .first()
    )
    if conflict:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="The requested time slot conflicts with an existing provider booking.",
        )

    old_date = booking.start_time.date()
    before, after = resolve_effective_buffers(booking.service, booking.service_mode)
    try:
        scheduling_service.release_resources(db, booking=booking, commit=False)
        db.flush()
        db.expire(booking, ["resource_allocations"])
        slots = scheduling_service.compute_availability(
            db, service=booking.service, provider=provider, location=booking.location,
            start_time=new_start, end_time=new_end,
            desired_duration=int(duration.total_seconds() / 60),
            service_mode=booking.service_mode or "in_call", exclude_booking_id=booking.id,
            client_suburb=booking.client_suburb, client_postcode=booking.client_postcode,
            service_address=booking.service_address,
            enforce_min_notice=True,
        )
        if not any(datetime.fromisoformat(slot["start_time"]) == new_start and
                   datetime.fromisoformat(slot["end_time"]) == new_end for slot in slots):
            raise HTTPException(status_code=409, detail="The requested time is not available")
        slot_allocation_service.reschedule_allocations_for_booking(
            db, booking=booking, new_start=new_start, new_end=new_end,
            buffer_before=before, buffer_after=after,
        )
        scheduling_service.allocate_resources(db, booking=booking, commit=False)
        recalculate_provider_itinerary(db, provider_id=booking.provider_id, target_date=new_start.date())
        if old_date != new_start.date():
            recalculate_provider_itinerary(db, provider_id=booking.provider_id, target_date=old_date)
        create_outbox_event(db, "booking.rescheduled", {
            "id": booking.id, "client_id": booking.client_id, "provider_id": booking.provider_id,
            "service_id": booking.service_id, "start_time": booking.start_time.isoformat(),
            "end_time": booking.end_time.isoformat(), "status": booking.status,
        }, tenant_id=tenant.id)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if slot_allocation_service.is_slot_allocation_conflict(exc):
            raise HTTPException(status_code=409, detail="The requested time slot is no longer available")
        raise
    except Exception:
        db.rollback()
        raise
    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(tenant.id, "calendar_refresh", {"booking_id": booking.id})
    background_tasks.add_task(run_booking_google_calendar_sync_in_background, booking.id, tenant.id, "upsert")

    service_name = booking.service.name if booking.service else "Service"
    provider_name = booking.provider.name if booking.provider else "Staff"
    location_name = booking.location.name if booking.location else "Main Center"
    price = float(booking.service.price) if (booking.service and booking.service.price) else 0.0
    duration_mins = int((booking.end_time - booking.start_time).total_seconds() / 60)

    return ClientBookingItem(
        client_name=booking.client_name,
        id=booking.id,
        tenant_id=booking.tenant_id,
        client_id=booking.client_id,
        provider_id=booking.provider_id,
        service_id=booking.service_id,
        location_id=booking.location_id,
        start_time=booking.start_time,
        end_time=booking.end_time,
        status=booking.status.value if hasattr(booking.status, "value") else str(booking.status),
        notes=booking.notes,
        service_name=service_name,
        provider_name=provider_name,
        location_name=location_name,
        price=price,
        duration=duration_mins,
        can_reschedule=True,
        can_cancel=True,
        has_dispute=False,
    )


@router.post("/api/portal/bookings/{booking_id}/cancel")
def client_cancel_booking(
    booking_id: int,
    background_tasks: BackgroundTasks,
    payload: Optional[ClientCancelRequest] = None,
    client: Client = Depends(get_current_client),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
):
    """1-Tap Cancel an appointment with an optional cancellation note."""
    booking = (
        db.query(Booking)
        .filter(
            Booking.id == booking_id,
            Booking.tenant_id == tenant.id,
        )
        .first()
    )

    if not booking or booking.client_id != client.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking not found or not authorized for this client.",
        )

    original_provider_id = booking.provider_id
    provider = db.query(Provider).filter(Provider.id == original_provider_id, Provider.tenant_id == tenant.id).with_for_update().first()
    if not provider:
        raise HTTPException(status_code=409, detail="Provider is no longer available")
    db.refresh(booking, with_for_update=True)
    if booking.provider_id != original_provider_id or booking.client_id != client.id or booking.tenant_id != tenant.id:
        raise HTTPException(status_code=409, detail="Booking changed; please retry")

    if not is_valid_transition(booking.status, BookingStatus.CANCELLED):
        raise HTTPException(status_code=400, detail="Invalid status transition")
    booking.status = BookingStatus.CANCELLED
    booking.updated_at = datetime.now(timezone.utc)
    if payload and payload.reason:
        reason_line = f"Client cancellation reason: {payload.reason.strip()}"
        booking.notes = f"{booking.notes}\n{reason_line}" if booking.notes else reason_line

    try:
        db.flush()
        slot_allocation_service.release_allocations_for_booking(db, booking.id)
        scheduling_service.release_resources(db, booking=booking, commit=False)
        if booking.start_time:
            recalculate_provider_itinerary(db, provider_id=booking.provider_id, target_date=booking.start_time.date())
        create_outbox_event(db, "booking.cancelled", {
            "id": booking.id, "client_id": booking.client_id, "provider_id": booking.provider_id,
            "service_id": booking.service_id, "start_time": booking.start_time.isoformat(),
            "end_time": booking.end_time.isoformat(), "status": booking.status,
        }, tenant_id=tenant.id)
        db.commit()
    except Exception:
        db.rollback()
        raise
    arrival_event_broker.publish_tenant_event(tenant.id, "calendar_refresh", {"booking_id": booking.id})
    background_tasks.add_task(run_booking_google_calendar_sync_in_background, booking.id, tenant.id, "delete")
    return {"ok": True, "message": "Booking cancelled successfully."}


@router.get("/api/portal/invoices", response_model=List[ClientInvoiceItem])
def list_client_invoices(
    client: Client = Depends(get_current_client),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
):
    """Retrieve billing history and receipts for the authenticated client."""
    invoices = (
        db.query(Invoice)
        .filter(
            Invoice.tenant_id == tenant.id,
            Invoice.client_id == client.id,
        )
        .order_by(Invoice.created_at.desc())
        .all()
    )

    result = []
    for inv in invoices:
        service_name = None
        if inv.booking and inv.booking.service:
            service_name = inv.booking.service.name

        lines = [
            ClientInvoiceLineItem(
                id=line.id,
                description=line.description or "Service charge",
                quantity=line.quantity,
                unit_price=float(line.unit_price),
                total=float(line.total),
            )
            for line in (inv.lines or [])
        ]

        result.append(
            ClientInvoiceItem(
                id=inv.id,
                tenant_id=inv.tenant_id,
                booking_id=inv.booking_id,
                service_name=service_name,
                subtotal=float(inv.subtotal),
                discount_total=float(inv.discount_total),
                tax_total=float(inv.tax_total),
                tip_total=float(inv.tip_total),
                total=float(inv.total),
                amount_paid=float(inv.amount_paid),
                status=inv.status,
                currency=inv.currency,
                notes=inv.notes,
                created_at=inv.created_at,
                lines=lines,
            )
        )

    return result


@router.post("/api/portal/disputes", response_model=ClientDisputeResponse)
def lodge_client_dispute(
    payload: ClientDisputeCreate,
    client: Client = Depends(get_current_client),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
):
    """Lodge a quality or billing dispute for a service booking."""
    booking = None
    booking_service_name = None
    booking_start_time = None

    if payload.booking_id:
        booking = (
            db.query(Booking)
            .filter(
                Booking.id == payload.booking_id,
                Booking.tenant_id == tenant.id,
            )
            .first()
        )
        if not booking or booking.client_id != client.id:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Booking not found or does not belong to the current client.",
            )
        if booking.service:
            booking_service_name = booking.service.name
        booking_start_time = booking.start_time

    dispute = ClientDispute(
        tenant_id=tenant.id,
        client_id=client.id,
        booking_id=payload.booking_id,
        status="submitted",
        reason=payload.reason,
        description=payload.description.strip(),
        preferred_resolution=payload.preferred_resolution,
        photos=payload.photos or [],
        created_at=datetime.now(timezone.utc),
    )
    db.add(dispute)
    db.commit()
    db.refresh(dispute)

    return ClientDisputeResponse(
        id=dispute.id,
        tenant_id=dispute.tenant_id,
        client_id=dispute.client_id,
        client_name=(dispute.booking.client_name or "name not recorded") if dispute.booking else f"Client #{client.id}",
        client_phone=client.phone,
        client_email=client.email,
        booking_id=dispute.booking_id,
        booking_service_name=booking_service_name,
        booking_start_time=booking_start_time,
        status=dispute.status,
        reason=dispute.reason,
        description=dispute.description,
        preferred_resolution=dispute.preferred_resolution,
        resolution_notes=dispute.resolution_notes,
        photos=dispute.photos,
        created_at=dispute.created_at,
        resolved_at=dispute.resolved_at,
    )


@router.get("/api/portal/disputes", response_model=List[ClientDisputeResponse])
def list_client_disputes(
    client: Client = Depends(get_current_client),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
):
    """Retrieve all dispute cases filed by the authenticated client."""
    disputes = (
        db.query(ClientDispute)
        .filter(
            ClientDispute.tenant_id == tenant.id,
            ClientDispute.client_id == client.id,
        )
        .order_by(ClientDispute.created_at.desc())
        .all()
    )

    items = []
    for d in disputes:
        booking_service_name = None
        booking_start_time = None
        if d.booking:
            if d.booking.service:
                booking_service_name = d.booking.service.name
            booking_start_time = d.booking.start_time

        items.append(
            ClientDisputeResponse(
                id=d.id,
                tenant_id=d.tenant_id,
                client_id=d.client_id,
                client_name=(d.booking.client_name or "name not recorded") if d.booking else f"Client #{client.id}",
                client_phone=client.phone,
                client_email=client.email,
                booking_id=d.booking_id,
                booking_service_name=booking_service_name,
                booking_start_time=booking_start_time,
                status=d.status,
                reason=d.reason,
                description=d.description,
                preferred_resolution=d.preferred_resolution,
                resolution_notes=d.resolution_notes,
                photos=d.photos,
                created_at=d.created_at,
                resolved_at=d.resolved_at,
            )
        )
    return items


# ==========================================
# ADMIN DISPUTE RESOLUTION ENDPOINTS
# ==========================================


@router.get("/api/admin/disputes", response_model=List[ClientDisputeResponse])
def admin_list_disputes(
    status_filter: Optional[str] = None,
    admin: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
):
    """List all client disputes for the tenant with optional status filter."""
    query = (
        db.query(ClientDispute)
        .filter(ClientDispute.tenant_id == tenant.id)
    )
    if status_filter:
        query = query.filter(ClientDispute.status == status_filter.lower())

    disputes = query.order_by(ClientDispute.created_at.desc()).all()

    items = []
    for d in disputes:
        client_name = (d.booking.client_name or "name not recorded") if d.booking else f"Client #{d.client_id}"
        client_phone = d.client.phone if d.client else None
        client_email = d.client.email if d.client else None

        booking_service_name = None
        booking_start_time = None
        if d.booking:
            if d.booking.service:
                booking_service_name = d.booking.service.name
            booking_start_time = d.booking.start_time

        items.append(
            ClientDisputeResponse(
                id=d.id,
                tenant_id=d.tenant_id,
                client_id=d.client_id,
                client_name=client_name,
                client_phone=client_phone,
                client_email=client_email,
                booking_id=d.booking_id,
                booking_service_name=booking_service_name,
                booking_start_time=booking_start_time,
                status=d.status,
                reason=d.reason,
                description=d.description,
                preferred_resolution=d.preferred_resolution,
                resolution_notes=d.resolution_notes,
                photos=d.photos,
                created_at=d.created_at,
                resolved_at=d.resolved_at,
            )
        )
    return items


@router.put("/api/admin/disputes/{dispute_id}/resolve", response_model=ClientDisputeResponse)
def admin_resolve_dispute(
    dispute_id: int,
    payload: AdminDisputeResolveRequest,
    admin: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
):
    """Review and update the status of a dispute (under_review, resolved, rejected)."""
    dispute = (
        db.query(ClientDispute)
        .filter(
            ClientDispute.id == dispute_id,
            ClientDispute.tenant_id == tenant.id,
        )
        .first()
    )

    if not dispute:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dispute not found.",
        )

    dispute.status = payload.status.lower()
    if payload.resolution_notes is not None:
        dispute.resolution_notes = payload.resolution_notes

    if payload.status.lower() in ("resolved", "rejected"):
        dispute.resolved_at = datetime.now(timezone.utc)

    db.commit()
    db.refresh(dispute)

    client_name = (dispute.booking.client_name or "name not recorded") if dispute.booking else f"Client #{dispute.client_id}"
    client_phone = dispute.client.phone if dispute.client else None
    client_email = dispute.client.email if dispute.client else None

    booking_service_name = None
    booking_start_time = None
    if dispute.booking:
        if dispute.booking.service:
            booking_service_name = dispute.booking.service.name
        booking_start_time = dispute.booking.start_time

    return ClientDisputeResponse(
        id=dispute.id,
        tenant_id=dispute.tenant_id,
        client_id=dispute.client_id,
        client_name=client_name,
        client_phone=client_phone,
        client_email=client_email,
        booking_id=dispute.booking_id,
        booking_service_name=booking_service_name,
        booking_start_time=booking_start_time,
        status=dispute.status,
        reason=dispute.reason,
        description=dispute.description,
        preferred_resolution=dispute.preferred_resolution,
        resolution_notes=dispute.resolution_notes,
        photos=dispute.photos,
        created_at=dispute.created_at,
        resolved_at=dispute.resolved_at,
    )
