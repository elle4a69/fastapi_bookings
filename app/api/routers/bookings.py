import logging
from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from ..deps import get_current_admin, get_current_staff, get_current_company, get_db, get_current_tenant, get_public_tenant, DatabaseId
from ...models.tenant import Tenant
from ...core.pagination import paginate_query, pagination_params
from ...core.state_machine import BookingStatus, is_valid_transition
from ...core.capability_validator import validate_booking_service_mode, ServiceModeValidationError
from ...services import scheduling_service, slot_allocation_service
from ...services.booking.booking_command_service import (
    BookingCommandError,
    BookingCommandService,
)
from ...services.scheduling_utils import resolve_effective_buffers
from ...services.booking.itinerary_service import recalculate_provider_itinerary
from ...models.booking import Booking as BookingModel
from ...models import Service, Provider, Client, Location, BlockedTime, ReservedTime
from ...models.sms_arrival import SmsArrivalSession
from ...models.sms_conversation import SmsConversation
from ...services.outbox_service import create_outbox_event
from ...services.sms.arrival_event_broker import arrival_event_broker
from ...services.sms.arrival_service import session_ids_with_customer_messages
from ...services.calendar.google_calendar_service import (
    run_booking_google_calendar_sync_in_background,
)
from ...schemas.booking import (
    Booking,
    BookingAdminStatusUpdate,
    BookingCreate,
    BookingListResponse,
    BookingResponse,
    BookingUpdate,
    BookingReschedule,
)


router = APIRouter()

_ADMIN_STATUS_TO_BOOKING_STATUS: dict[str, BookingStatus] = {
    "scheduled": BookingStatus.CONFIRMED,
    "arrived": BookingStatus.IN_PROGRESS,
    "not_arrived": BookingStatus.PENDING,
    "no_show": BookingStatus.NO_SHOW,
    "cancelled": BookingStatus.CANCELLED,
}


def _raise_http_from_command_error(exc: BookingCommandError) -> None:
    raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _enrich_bookings(
    db: Session,
    tenant_id: int,
    bookings: list[BookingModel],
) -> list[Booking]:
    """Attach computed operational arrival & conversation metadata to booking responses."""
    if not bookings:
        return []

    booking_ids = [b.id for b in bookings]
    client_ids = list({b.client_id for b in bookings if b.client_id is not None})

    latest_session_by_booking: dict[int, SmsArrivalSession] = {}
    session_rows = (
        db.query(SmsArrivalSession)
        .join(BookingModel, SmsArrivalSession.booking_id == BookingModel.id)
        .filter(
            BookingModel.tenant_id == tenant_id,
            SmsArrivalSession.booking_id.in_(booking_ids),
        )
        .order_by(SmsArrivalSession.id.desc())
        .all()
    )
    for sess in session_rows:
        if sess.booking_id not in latest_session_by_booking:
            latest_session_by_booking[sess.booking_id] = sess

    confirmed_msg_session_ids = session_ids_with_customer_messages(
        db, [s.id for s in latest_session_by_booking.values()]
    )

    latest_conv_by_client: dict[int, int] = {}
    if client_ids:
        conv_rows = (
            db.query(SmsConversation.id, SmsConversation.client_id)
            .filter(
                SmsConversation.tenant_id == tenant_id,
                SmsConversation.deleted_at.is_(None),
                SmsConversation.client_id.in_(client_ids),
            )
            .order_by(SmsConversation.id.desc())
            .all()
        )
        for conv_id, client_id in conv_rows:
            if client_id is not None and client_id not in latest_conv_by_client:
                latest_conv_by_client[client_id] = conv_id

    enriched: list[Booking] = []
    for b in bookings:
        sess = latest_session_by_booking.get(b.id)
        arrival_session_id = sess.id if sess is not None else None
        conversation_id = (
            sess.conversation_id
            if sess is not None and sess.conversation_id is not None
            else (latest_conv_by_client.get(b.client_id) if b.client_id is not None else None)
        )
        session_confirmed_arrived = bool(
            sess is not None
            and sess.arrived_at is not None
            and sess.id in confirmed_msg_session_ids
        )

        b_status = b.status
        if b_status == BookingStatus.CANCELLED:
            admin_status = "cancelled"
            arrived = False
            arrived_at = None
        elif b_status == BookingStatus.NO_SHOW:
            admin_status = "no_show"
            arrived = False
            arrived_at = None
        elif b_status == BookingStatus.PENDING:
            admin_status = "not_arrived"
            arrived = False
            arrived_at = None
        elif b_status in (BookingStatus.IN_PROGRESS, BookingStatus.COMPLETED):
            admin_status = "arrived"
            arrived = True
            arrived_at = (
                sess.arrived_at
                if sess is not None and sess.arrived_at is not None
                else b.updated_at
            )
        else:
            arrived = session_confirmed_arrived
            admin_status = "arrived" if arrived else "scheduled"
            arrived_at = sess.arrived_at if (arrived and sess is not None) else None

        dto = Booking.model_validate(b)
        dto.arrived = arrived
        dto.arrived_at = arrived_at
        dto.admin_status = admin_status
        dto.arrival_session_id = arrival_session_id
        dto.conversation_id = conversation_id
        enriched.append(dto)

    return enriched


def _enrich_booking(
    db: Session,
    tenant_id: int,
    booking: BookingModel,
) -> Booking:
    return _enrich_bookings(db, tenant_id, [booking])[0]


@router.get("/bookings", response_model=BookingListResponse, tags=["bookings"])
def list_bookings(
    params: dict = Depends(pagination_params),
    status_filter: Optional[BookingStatus] = Query(None, description="Filter by status"),
    client_id: Optional[int] = Query(None, description="Filter by client id"),
    provider_id: Optional[int] = Query(None, description="Filter by provider id"),
    date_from: Optional[datetime] = Query(None, description="Filter bookings starting after this date"),
    date_to: Optional[datetime] = Query(None, description="Filter bookings starting before this date"),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_staff),
) -> dict:
    """Return a paginated list of bookings with optional filters."""
    query = db.query(BookingModel).options(
        joinedload(BookingModel.client),
        joinedload(BookingModel.provider),
        joinedload(BookingModel.service),
        joinedload(BookingModel.location)
    ).filter(BookingModel.tenant_id == current_user.tenant_id)
    if status_filter:
        query = query.filter(BookingModel.status == status_filter)
    if client_id:
        query = query.filter(BookingModel.client_id == client_id)

    # Provider scoping: when role is provider, strictly scope to current_user.provider_id
    if current_user.role == "provider":
        query = query.filter(BookingModel.provider_id == current_user.provider_id)
    elif provider_id:
        query = query.filter(BookingModel.provider_id == provider_id)

    if date_from:
        query = query.filter(BookingModel.start_time >= date_from)
    if date_to:
        query = query.filter(BookingModel.start_time <= date_to)
    query = query.order_by(BookingModel.id.desc())
    items, meta = paginate_query(query, params["page"], params["page_size"])
    return {"ok": True, "data": _enrich_bookings(db, current_user.tenant_id, items), "meta": meta}


@router.post("/bookings", response_model=BookingResponse, tags=["bookings"])
def create_booking(
    booking_in: BookingCreate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin),
) -> dict:
    """Create a new booking as an admin using atomic first-submit-wins."""
    # 0. Check idempotency key if provided
    if booking_in.idempotency_key:
        existing_booking = (
            db.query(BookingModel)
            .filter(
                BookingModel.tenant_id == current_user.tenant_id,
                BookingModel.idempotency_key == booking_in.idempotency_key,
            )
            .first()
        )
        if existing_booking:
            return {"ok": True, "data": existing_booking}

    # 1. Enforce UTC timezone awareness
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

    # 2. Verify service belongs to active tenant
    service_obj = db.query(Service).filter(
        Service.id == booking_in.service_id,
        Service.tenant_id == current_user.tenant_id,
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
            Provider.tenant_id == current_user.tenant_id,
            Provider.deleted_at.is_(None),
        )
        .with_for_update()
        .first()
    )
    if not provider_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    if not provider_obj.active:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Provider is not active")

    # 4. Verify client belongs to active tenant
    client_obj = db.query(Client).filter(
        Client.id == booking_in.client_id,
        Client.tenant_id == current_user.tenant_id,
        Client.deleted_at.is_(None)
    ).first()
    if not client_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Client not found")

    # 5. Verify location (if provided) belongs to active tenant
    location_obj = None
    if booking_in.location_id:
        location_obj = db.query(Location).filter(
            Location.id == booking_in.location_id,
            Location.tenant_id == current_user.tenant_id
        ).first()
        if not location_obj:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Location not found")

    # 6. Validate provider eligibility for the service
    if service_obj.providers:
        provider_ids = {sp.provider_id for sp in service_obj.providers}
        if booking_in.provider_id not in provider_ids:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Provider is not eligible for this service")

    # 6.5. Validate booking service_mode against service, provider, and tenant
    try:
        tenant_obj = db.query(Tenant).filter(Tenant.id == current_user.tenant_id).first()
        validate_booking_service_mode(
            service_mode=booking_in.service_mode,
            service=service_obj,
            provider=provider_obj,
            tenant=tenant_obj,
        )
    except ServiceModeValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    # 7. Atomic single-transaction booking, slot allocation, resource reservation, outbox, and itinerary via BookingCommandService
    try:
        booking = BookingCommandService.create_booking(
            db,
            tenant_id=current_user.tenant_id,
            client_id=booking_in.client_id,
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
            source="admin_api",
        )
        if booking.status == BookingStatus.CONFIRMED:
            from ...services.sms.booking_notification_service import enqueue_booking_confirmation_sms
            enqueue_booking_confirmation_sms(db, booking, commit=False, raise_on_error=True)
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        _raise_http_from_command_error(exc)
    except IntegrityError as exc:
        db.rollback()
        if booking_in.idempotency_key:
            existing = (
                db.query(BookingModel)
                .filter(
                    BookingModel.tenant_id == current_user.tenant_id,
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
            "Unrelated database integrity error during admin booking creation (tenant_id=%s): %s",
            current_user.tenant_id,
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
            "Unexpected error during admin booking creation transaction (tenant_id=%s): %s",
            current_user.tenant_id,
            exc,
            exc_info=True,
        )
        raise

    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(
        booking.tenant_id,
        "new_booking",
        {
            "booking_id": booking.id,
            "title": "New Booking Confirmed" if booking.status == BookingStatus.CONFIRMED else "New Booking Created",
            "bodyLines": [f"Booking #{booking.id} has been scheduled."],
            "deepLinkPath": "/admin/calendar",
        },
    )
    arrival_event_broker.publish_tenant_event(
        booking.tenant_id,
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


@router.get("/bookings/{booking_id}", response_model=BookingResponse, tags=["bookings"])
def get_booking(booking_id: DatabaseId, db: Session = Depends(get_db), current_user = Depends(get_current_staff)) -> dict:
    """Retrieve a booking by its ID."""
    query = db.query(BookingModel).filter(BookingModel.id == booking_id, BookingModel.tenant_id == current_user.tenant_id)
    if current_user.role == "provider":
        query = query.filter(BookingModel.provider_id == current_user.provider_id)
    booking = query.first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    return {"ok": True, "data": _enrich_booking(db, current_user.tenant_id, booking)}


@router.put("/bookings/{booking_id}", response_model=BookingResponse, tags=["bookings"])
def update_booking(
    booking_id: DatabaseId,
    booking_in: BookingUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_staff),
) -> dict:
    """Update a booking's details, re-allocating slots/resources atomically when schedule fields change."""
    booking = db.query(BookingModel).filter(BookingModel.id == booking_id, BookingModel.tenant_id == current_user.tenant_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if current_user.role == "provider" and booking.provider_id != current_user.provider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot modify another provider's booking")
    update_data = booking_in.model_dump(exclude_unset=True)
    orig_status = booking.status
    orig_date = booking.start_time.date() if booking.start_time else None
    orig_provider_id = booking.provider_id

    # Validate tenant ownership of any modified provider_id / service_id / location_id (IDOR prevention)
    if "provider_id" in update_data and update_data["provider_id"] is not None:
        new_provider_id = update_data["provider_id"]
        if current_user.role == "provider" and new_provider_id != current_user.provider_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot reassign booking to another provider")
        prov_check = db.query(Provider).filter(
            Provider.id == new_provider_id,
            Provider.tenant_id == current_user.tenant_id,
            Provider.deleted_at.is_(None),
        ).first()
        if not prov_check:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")

    if "service_id" in update_data and update_data["service_id"] is not None:
        svc_check = db.query(Service).filter(
            Service.id == update_data["service_id"],
            Service.tenant_id == current_user.tenant_id,
            Service.deleted_at.is_(None),
        ).first()
        if not svc_check:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Service not found")

    if "location_id" in update_data and update_data["location_id"] is not None:
        loc_check = db.query(Location).filter(
            Location.id == update_data["location_id"],
            Location.tenant_id == current_user.tenant_id,
        ).first()
        if not loc_check:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Location not found")

    scoped_provider_id = current_user.provider_id if current_user.role == "provider" else None
    try:
        booking = BookingCommandService.update_booking_details(
            db,
            tenant_id=current_user.tenant_id,
            booking_id=booking_id,
            updates=update_data,
            expected_version=update_data.get("expected_version"),
            scoped_provider_id=scoped_provider_id,
            actor_user_id=current_user.id,
            source="admin_update",
        )
        if orig_status != BookingStatus.CONFIRMED and booking.status == BookingStatus.CONFIRMED:
            from ...services.sms.booking_notification_service import enqueue_booking_confirmation_sms
            enqueue_booking_confirmation_sms(db, booking, commit=False, raise_on_error=True)
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        _raise_http_from_command_error(exc)
    except IntegrityError as exc:
        db.rollback()
        if slot_allocation_service.is_slot_allocation_conflict(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested time slot is no longer available. Please select another time.",
            )
        raise
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise
    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(
        booking.tenant_id,
        "calendar_refresh",
        {"booking_id": booking.id},
    )
    gcal_action = (
        "delete"
        if booking.status in (BookingStatus.CANCELLED, BookingStatus.NO_SHOW)
        else "upsert"
    )
    background_tasks.add_task(
        run_booking_google_calendar_sync_in_background,
        booking.id,
        booking.tenant_id,
        gcal_action,
    )
    return {"ok": True, "data": _enrich_booking(db, current_user.tenant_id, booking)}


@router.patch("/bookings/{booking_id}/admin-status", response_model=BookingResponse, tags=["bookings"])
def update_booking_admin_status(
    booking_id: DatabaseId,
    payload: BookingAdminStatusUpdate,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin),
) -> dict:
    """Admin-only operational status override mapping directly onto BookingStatus."""
    target_status = _ADMIN_STATUS_TO_BOOKING_STATUS[payload.status]
    try:
        booking = BookingCommandService.transition_status(
            db,
            tenant_id=current_user.tenant_id,
            booking_id=booking_id,
            target_status=target_status,
            expected_version=payload.expected_version,
            allow_admin_reopen=True,
            reason=payload.reason or f"admin_status:{payload.status}",
            actor_user_id=current_user.id,
            source="admin_status",
        )
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        _raise_http_from_command_error(exc)
    except IntegrityError as exc:
        db.rollback()
        if slot_allocation_service.is_slot_allocation_conflict(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested time slot is no longer available.",
            ) from None
        raise
    except HTTPException:
        db.rollback()
        raise

    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(
        booking.tenant_id,
        "calendar_refresh",
        {"booking_id": booking.id},
    )
    gcal_action = (
        "delete"
        if booking.status in (BookingStatus.CANCELLED, BookingStatus.NO_SHOW)
        else "upsert"
    )
    background_tasks.add_task(
        run_booking_google_calendar_sync_in_background,
        booking.id,
        booking.tenant_id,
        gcal_action,
    )
    return {"ok": True, "data": _enrich_booking(db, current_user.tenant_id, booking)}


@router.post("/bookings/{booking_id}/confirm", response_model=BookingResponse, tags=["bookings"])
def confirm_booking(
    booking_id: DatabaseId,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_staff),
) -> dict:
    """Confirm a pending booking."""
    scoped_provider_id = current_user.provider_id if current_user.role == "provider" else None
    try:
        booking = BookingCommandService.transition_status(
            db,
            tenant_id=current_user.tenant_id,
            booking_id=booking_id,
            target_status=BookingStatus.CONFIRMED,
            scoped_provider_id=scoped_provider_id,
            actor_user_id=current_user.id,
            source="api_confirm",
        )
        from ...services.sms.booking_notification_service import enqueue_booking_confirmation_sms
        enqueue_booking_confirmation_sms(db, booking, commit=False, raise_on_error=True)
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        _raise_http_from_command_error(exc)
    except Exception:
        db.rollback()
        raise
    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(
        booking.tenant_id,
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


@router.post("/bookings/{booking_id}/start", response_model=BookingResponse, tags=["bookings"])
@router.post("/bookings/{booking_id}/in-progress", response_model=BookingResponse, tags=["bookings"])
def start_booking(
    booking_id: DatabaseId,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_staff),
) -> dict:
    """Mark a booking as in-progress."""
    scoped_provider_id = current_user.provider_id if current_user.role == "provider" else None
    try:
        booking = BookingCommandService.transition_status(
            db,
            tenant_id=current_user.tenant_id,
            booking_id=booking_id,
            target_status=BookingStatus.IN_PROGRESS,
            scoped_provider_id=scoped_provider_id,
            actor_user_id=current_user.id,
            source="api_start",
        )
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        _raise_http_from_command_error(exc)
    db.refresh(booking)
    return {"ok": True, "data": booking}


@router.post("/bookings/{booking_id}/cancel", response_model=BookingResponse, tags=["bookings"])
@router.patch("/bookings/{booking_id}/cancel", response_model=BookingResponse, tags=["bookings"])
def cancel_booking(
    booking_id: DatabaseId,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_staff),
) -> dict:
    """Cancel a booking."""
    scoped_provider_id = current_user.provider_id if current_user.role == "provider" else None
    try:
        booking = BookingCommandService.transition_status(
            db,
            tenant_id=current_user.tenant_id,
            booking_id=booking_id,
            target_status=BookingStatus.CANCELLED,
            scoped_provider_id=scoped_provider_id,
            actor_user_id=current_user.id,
            source="api_cancel",
        )
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        _raise_http_from_command_error(exc)
    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(
        booking.tenant_id,
        "calendar_refresh",
        {"booking_id": booking.id},
    )
    background_tasks.add_task(
        run_booking_google_calendar_sync_in_background,
        booking.id,
        booking.tenant_id,
        "delete",
    )
    return {"ok": True, "data": booking}


@router.post("/bookings/{booking_id}/complete", response_model=BookingResponse, tags=["bookings"])
def complete_booking(
    booking_id: DatabaseId,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_staff),
) -> dict:
    """Mark a booking as completed."""
    scoped_provider_id = current_user.provider_id if current_user.role == "provider" else None
    try:
        booking = BookingCommandService.transition_status(
            db,
            tenant_id=current_user.tenant_id,
            booking_id=booking_id,
            target_status=BookingStatus.COMPLETED,
            scoped_provider_id=scoped_provider_id,
            actor_user_id=current_user.id,
            source="api_complete",
        )
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        _raise_http_from_command_error(exc)
    db.refresh(booking)
    return {"ok": True, "data": booking}


@router.post("/bookings/{booking_id}/noshow", response_model=BookingResponse, tags=["bookings"])
def noshow_booking(
    booking_id: DatabaseId,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_staff),
) -> dict:
    """Mark a booking as no‑show."""
    scoped_provider_id = current_user.provider_id if current_user.role == "provider" else None
    try:
        booking = BookingCommandService.transition_status(
            db,
            tenant_id=current_user.tenant_id,
            booking_id=booking_id,
            target_status=BookingStatus.NO_SHOW,
            scoped_provider_id=scoped_provider_id,
            actor_user_id=current_user.id,
            source="api_noshow",
        )
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        _raise_http_from_command_error(exc)
    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(
        booking.tenant_id,
        "calendar_refresh",
        {"booking_id": booking.id},
    )
    background_tasks.add_task(
        run_booking_google_calendar_sync_in_background,
        booking.id,
        booking.tenant_id,
        "delete",
    )
    return {"ok": True, "data": booking}


@router.post("/bookings/{booking_id}/reschedule", response_model=BookingResponse, tags=["bookings"])
def reschedule_booking(
    booking_id: DatabaseId,
    reschedule_in: BookingReschedule,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin),
) -> dict:
    """Reschedule a booking to a new time.

    Allows admin rescheduling from PENDING, CONFIRMED, or RESCHEDULED without a
    30-minute lockout, preserving CONFIRMED (or PENDING if still PENDING).
    """
    existing = (
        db.query(BookingModel)
        .filter(BookingModel.id == booking_id, BookingModel.tenant_id == current_user.tenant_id)
        .first()
    )
    if not existing:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if existing.status not in {BookingStatus.PENDING, BookingStatus.CONFIRMED, BookingStatus.RESCHEDULED}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid status transition")

    try:
        booking = BookingCommandService.reschedule_booking(
            db,
            tenant_id=current_user.tenant_id,
            booking_id=booking_id,
            new_start=reschedule_in.new_start,
            new_end=reschedule_in.new_end,
            expected_version=reschedule_in.expected_version,
            preserve_confirmed_or_pending=True,
            check_blocked_time=True,
            actor_user_id=current_user.id,
            source="admin_reschedule",
        )
        db.commit()
    except BookingCommandError as exc:
        db.rollback()
        _raise_http_from_command_error(exc)
    except IntegrityError as exc:
        db.rollback()
        if slot_allocation_service.is_slot_allocation_conflict(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested new time slot is no longer available. Please select another time.",
            )
        logger.error(
            "Unrelated database integrity error during booking reschedule (tenant_id=%s, booking_id=%s): %s",
            current_user.tenant_id,
            booking_id,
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
            "Unexpected error during booking reschedule transaction (tenant_id=%s, booking_id=%s): %s",
            current_user.tenant_id,
            booking_id,
            exc,
            exc_info=True,
        )
        raise

    db.refresh(booking)
    arrival_event_broker.publish_tenant_event(
        booking.tenant_id,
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
