import logging
"""Public booking routes.

This router exposes the intended public booking endpoint under
/api/public/bookings. The final booking submission is the sole contention
point and follows an atomic first-confirmed-submission-wins model.
"""

from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..deps import get_public_tenant, get_db
from .phone_verification import router as phone_verification_router, get_phone_verified_booking_client
from ...models.tenant import Tenant
from ...core.state_machine import BookingStatus
from ...core.capability_validator import validate_booking_service_mode, ServiceModeValidationError
from ...models import Service, Provider, Client, Location, BlockedTime, ReservedTime
from ...models.booking import Booking as BookingModel
from ...schemas.booking import BookingCreate, BookingResponse
from ...services import scheduling_service, slot_allocation_service
from ...services.booking.booking_command_service import (
    BookingCommandError,
    BookingCommandService,
)
from ...services.scheduling_utils import resolve_effective_buffers
from ...services.booking.itinerary_service import recalculate_provider_itinerary
from ...services.outbox_service import create_outbox_event
from ...services.sms.arrival_event_broker import arrival_event_broker
from ...services.calendar.google_calendar_service import (
    run_booking_google_calendar_sync_in_background,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/public", tags=["public-bookings"])
router.include_router(phone_verification_router)


@router.post("/bookings", response_model=BookingResponse)
def create_public_booking(
    booking_in: BookingCreate,
    background_tasks: BackgroundTasks,
    client: Client = Depends(get_phone_verified_booking_client),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_public_tenant),
) -> dict:
    """Create a public booking using atomic first-confirmed-submission-wins.

    Public bookings are created with status `pending`. Re-checks live
    availability and buffers inside a single transaction with row locking.
    """
    if getattr(client, "_verified_booking_provider_id", None) != booking_in.provider_id:
        raise HTTPException(status_code=403, detail="Phone verification does not match the selected provider")
    if getattr(client, "_verified_booking_service_id", None) != booking_in.service_id:
        raise HTTPException(status_code=403, detail="Phone verification does not match the selected service")
    if client.tenant_id != tenant.id or (booking_in.client_id is not None and booking_in.client_id != client.id):
        raise HTTPException(status_code=403, detail="Client identity does not match booking")

    # 0. Check idempotency key if provided
    if booking_in.idempotency_key:
        existing_booking = (
            db.query(BookingModel)
            .filter(
                BookingModel.tenant_id == tenant.id,
                BookingModel.idempotency_key == booking_in.idempotency_key,
                BookingModel.client_id == client.id,
            )
            .first()
        )
        if existing_booking:
            return {"ok": True, "data": existing_booking}

    # 1. Enforce UTC timezone awareness and minimum lead time (30 min)
    start_time = booking_in.start_time
    if start_time.tzinfo is None:
        start_time = start_time.replace(tzinfo=timezone.utc)
    end_time = booking_in.end_time
    if end_time.tzinfo is None:
        end_time = end_time.replace(tzinfo=timezone.utc)

    if start_time >= end_time:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Booking start time must be before end time.",
        )

    from ...core.clock import tenant_now
    from ...services.sms.operational_settings_service import get_min_booking_notice_minutes

    now_utc = tenant_now(tenant.id, db)
    min_notice = get_min_booking_notice_minutes(db, tenant.id)
    if min_notice > 0 and start_time < now_utc + timedelta(minutes=min_notice):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Bookings must be made at least {min_notice} minutes in advance.",
        )

    # 2. Verify service belongs to active tenant
    service_obj = db.query(Service).filter(
        Service.id == booking_in.service_id,
        Service.tenant_id == tenant.id,
        Service.deleted_at.is_(None)
    ).first()
    if not service_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service not found")
    if not service_obj.active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Service is not active")

    # 3. Lock and verify provider belongs to active tenant
    provider_obj = (
        db.query(Provider)
        .filter(
            Provider.id == booking_in.provider_id,
            Provider.tenant_id == tenant.id,
            Provider.deleted_at.is_(None),
        )
        .with_for_update()
        .first()
    )
    if not provider_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    if not provider_obj.active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Provider is not active")

    # 4. Verify provider eligibility for service
    if service_obj.providers:
        provider_ids = {sp.provider_id for sp in service_obj.providers}
        if booking_in.provider_id not in provider_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Provider is not eligible for this service",
            )

    # 4.5. Validate booking service_mode against service, provider, and tenant
    try:
        validate_booking_service_mode(
            service_mode=booking_in.service_mode,
            service=service_obj,
            provider=provider_obj,
            tenant=tenant,
        )
    except ServiceModeValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    # Identity comes from the authenticated tenant-scoped principal, never a
    # supplied ID, name, email or phone number.
    client_obj = client

    if client_obj.management_approval_required:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Client requires management approval before booking.",
        )

    # 6. Verify location (if provided) belongs to active tenant
    location_obj = None
    if booking_in.location_id:
        location_obj = db.query(Location).filter(
            Location.id == booking_in.location_id,
            Location.tenant_id == tenant.id
        ).first()
        if not location_obj:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Location not found")

    # 7. Verify resource availability
    resources = scheduling_service.find_available_resources(
        db,
        service=service_obj,
        start_time=start_time,
        end_time=end_time,
        provider=provider_obj,
        location=location_obj,
    )
    if resources is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Required resources are not available for this time slot.",
        )

    # 8. Atomic single-transaction booking, slot allocation, resource reservation, outbox, and itinerary via BookingCommandService
    try:
        booking = BookingCommandService.create_booking(
            db,
            tenant_id=tenant.id,
            client_id=client_obj.id,
            provider_id=booking_in.provider_id,
            service_id=booking_in.service_id,
            start_time=start_time,
            end_time=end_time,
            location_id=booking_in.location_id,
            client_name=booking_in.client_name,
            notes=booking_in.notes,
            idempotency_key=booking_in.idempotency_key,
            status=BookingStatus.PENDING,
            service_mode=booking_in.service_mode,
            client_suburb=booking_in.client_suburb,
            client_postcode=booking_in.client_postcode,
            service_address=booking_in.service_address,
            chargeable_travel_distance_km=booking_in.chargeable_travel_distance_km,
            chargeable_travel_fee=booking_in.chargeable_travel_fee,
            check_blocked_time=True,
            source="public_api",
        )
        if booking.status == BookingStatus.CONFIRMED:
            from ...services.sms.booking_notification_service import enqueue_booking_confirmation_sms
            enqueue_booking_confirmation_sms(db, booking, commit=False, raise_on_error=True)
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        if booking_in.idempotency_key:
            existing = (
                db.query(BookingModel)
                .filter(
                    BookingModel.tenant_id == tenant.id,
                    BookingModel.idempotency_key == booking_in.idempotency_key,
                )
                .first()
            )
            if existing:
                return {"ok": True, "data": existing}
        if slot_allocation_service.is_slot_allocation_conflict(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested time slot or buffer has just been booked. Please select another available time.",
            )
        logger.error(
            "Unrelated database integrity error during public booking creation (tenant_id=%s): %s",
            tenant.id,
            exc,
            exc_info=True,
        )
        raise
    except HTTPException:
        db.rollback()
        raise
    except Exception as exc:
        db.rollback()
        logger.error(
            "Unexpected error during public booking creation transaction (tenant_id=%s): %s",
            tenant.id,
            exc,
            exc_info=True,
        )
        raise

    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(
        tenant.id,
        "new_booking",
        {
            "booking_id": booking.id,
            "title": "New Public Booking",
            "bodyLines": [f"Booking #{booking.id} has been scheduled."],
            "deepLinkPath": "/admin/calendar",
        },
    )
    arrival_event_broker.publish_tenant_event(
        tenant.id,
        "calendar_refresh",
        {"booking_id": booking.id},
    )
    background_tasks.add_task(
        run_booking_google_calendar_sync_in_background,
        booking.id,
        booking.tenant_id,
        "upsert",
    )
    return {"ok": True, "data": booking}

