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

    # 7. Atomic Conflict & Buffer Validation
    buf_before, buf_after = resolve_effective_buffers(service_obj, booking_in.service_mode)
    padded_start = start_time - timedelta(minutes=buf_before)
    padded_end = end_time + timedelta(minutes=buf_after)

    active_bookings = (
        db.query(BookingModel)
        .filter(
            BookingModel.provider_id == provider_obj.id,
            BookingModel.status != BookingStatus.CANCELLED,
            BookingModel.start_time < padded_end,
            BookingModel.end_time > padded_start,
        )
        .all()
    )

    for b in active_bookings:
        b_start = b.start_time.replace(tzinfo=timezone.utc) if b.start_time.tzinfo is None else b.start_time
        b_end = b.end_time.replace(tzinfo=timezone.utc) if b.end_time.tzinfo is None else b.end_time
        b_buf_before, b_buf_after = resolve_effective_buffers(
            b.service, getattr(b, "service_mode", "in_call")
        )
        b_blocked_start = b_start - timedelta(minutes=b_buf_before)
        b_blocked_end = b_end + timedelta(minutes=b_buf_after)

        if b_blocked_start < end_time and b_blocked_end > start_time:
            if booking_in.idempotency_key and b.idempotency_key == booking_in.idempotency_key:
                return {"ok": True, "data": b}
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested time slot is no longer available.",
            )

    # 8. Check BlockedTime
    blocked_time = (
        db.query(BlockedTime)
        .filter(
            BlockedTime.tenant_id == current_user.tenant_id,
            BlockedTime.active.is_(True),
            (BlockedTime.provider_id == provider_obj.id) | (BlockedTime.provider_id.is_(None)),
            BlockedTime.start_time < end_time,
            BlockedTime.end_time > start_time,
        )
        .first()
    )
    if blocked_time:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="The requested time slot is blocked by provider schedule.",
        )

    # 9. Atomic single-transaction booking, slot allocation, and resource reservation
    booking_dict = booking_in.model_dump(exclude={"client_name", "client_email", "client_phone"})
    booking_dict["start_time"] = start_time
    booking_dict["end_time"] = end_time

    booking = BookingModel(tenant_id=current_user.tenant_id, **booking_dict)
    db.add(booking)
    db.flush()

    try:
        slot_allocation_service.create_allocations_for_booking(
            db, booking=booking, buffer_before=buf_before, buffer_after=buf_after
        )
        scheduling_service.allocate_resources(db, booking=booking, commit=False)

        payload = {
            "id": booking.id,
            "client_id": booking.client_id,
            "provider_id": booking.provider_id,
            "service_id": booking.service_id,
            "start_time": booking.start_time.isoformat() if booking.start_time else None,
            "end_time": booking.end_time.isoformat() if booking.end_time else None,
            "status": booking.status,
        }
        create_outbox_event(db, "booking.created", payload, tenant_id=current_user.tenant_id)

        # Trigger dynamic itinerary recalculation
        if booking.start_time:
            recalculate_provider_itinerary(
                db,
                provider_id=booking.provider_id,
                target_date=booking.start_time.date(),
            )

        db.commit()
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
            "Unrelated database integrity error during admin booking creation (tenant_id=%s, booking_id=%s): %s",
            current_user.tenant_id,
            booking.id,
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
            "Unexpected error during admin booking creation transaction (tenant_id=%s, booking_id=%s): %s",
            current_user.tenant_id,
            booking.id,
            exc,
            exc_info=True,
        )
        raise

    db.refresh(booking)
    if booking.status == BookingStatus.CONFIRMED:
        from ...services.sms.booking_notification_service import enqueue_booking_confirmation_sms
        enqueue_booking_confirmation_sms(db, booking)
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

    # Lock affected Provider row(s) in deterministic ascending ID order to prevent deadlocks
    affected_provider_ids = sorted(
        {pid for pid in (orig_provider_id, update_data.get("provider_id")) if pid is not None}
    )
    if affected_provider_ids:
        (
            db.query(Provider)
            .filter(
                Provider.id.in_(affected_provider_ids),
                Provider.tenant_id == current_user.tenant_id,
            )
            .order_by(Provider.id.asc())
            .with_for_update()
            .all()
        )

    # Validate status transitions if provided
    if "status" in update_data:
        new_status = update_data["status"]
        if not is_valid_transition(booking.status, new_status):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Cannot transition from {booking.status} to {new_status}",
            )

    reallocation_needed = any(
        k in update_data for k in ("start_time", "end_time", "provider_id", "service_id", "service_mode")
    )

    for field, value in update_data.items():
        setattr(booking, field, value)

    if booking.status == BookingStatus.CANCELLED:
        slot_allocation_service.release_allocations_for_booking(db, booking.id)
        scheduling_service.release_resources(db, booking=booking, commit=False)
    elif reallocation_needed and booking.start_time and booking.end_time:
        new_start = (
            booking.start_time.replace(tzinfo=timezone.utc)
            if booking.start_time.tzinfo is None
            else booking.start_time.astimezone(timezone.utc)
        )
        new_end = (
            booking.end_time.replace(tzinfo=timezone.utc)
            if booking.end_time.tzinfo is None
            else booking.end_time.astimezone(timezone.utc)
        )
        if new_end <= new_start:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="End time must be after start time.",
            )
        service_obj = (
            db.query(Service)
            .filter(Service.id == booking.service_id, Service.tenant_id == current_user.tenant_id)
            .first()
        )
        buf_before, buf_after = resolve_effective_buffers(
            service_obj, getattr(booking, "service_mode", "in_call")
        )
        try:
            scheduling_service.release_resources(db, booking=booking, commit=False)
            slot_allocation_service.reschedule_allocations_for_booking(
                db,
                booking=booking,
                new_start=new_start,
                new_end=new_end,
                buffer_before=buf_before,
                buffer_after=buf_after,
            )
            scheduling_service.allocate_resources(db, booking=booking, commit=False)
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

    # Recalculate dynamic itinerary if relevant attributes changed
    if booking.start_time:
        recalculate_provider_itinerary(db, provider_id=booking.provider_id, target_date=booking.start_time.date())
    if orig_date and (
        orig_date != (booking.start_time.date() if booking.start_time else None)
        or orig_provider_id != booking.provider_id
    ):
        recalculate_provider_itinerary(db, provider_id=orig_provider_id, target_date=orig_date)

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if slot_allocation_service.is_slot_allocation_conflict(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested time slot is no longer available. Please select another time.",
            )
        raise
    db.refresh(booking)
    if orig_status != BookingStatus.CONFIRMED and booking.status == BookingStatus.CONFIRMED:
        from ...services.sms.booking_notification_service import enqueue_booking_confirmation_sms
        enqueue_booking_confirmation_sms(db, booking)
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
    booking = (
        db.query(BookingModel)
        .filter(
            BookingModel.id == booking_id,
            BookingModel.tenant_id == current_user.tenant_id,
        )
        .first()
    )
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")

    if booking.provider_id is not None:
        (
            db.query(Provider)
            .filter(
                Provider.id == booking.provider_id,
                Provider.tenant_id == current_user.tenant_id,
            )
            .with_for_update()
            .first()
        )

    orig_status = booking.status
    target_status = _ADMIN_STATUS_TO_BOOKING_STATUS[payload.status]
    booking.status = target_status

    try:
        db.flush()
        if target_status in (BookingStatus.CANCELLED, BookingStatus.NO_SHOW):
            slot_allocation_service.release_allocations_for_booking(db, booking.id)
            scheduling_service.release_resources(db, booking=booking, commit=False)
        elif orig_status in (BookingStatus.CANCELLED, BookingStatus.NO_SHOW) and booking.start_time and booking.end_time:
            service_obj = (
                db.query(Service)
                .filter(
                    Service.id == booking.service_id,
                    Service.tenant_id == current_user.tenant_id,
                )
                .first()
            )
            buf_before, buf_after = resolve_effective_buffers(
                service_obj, getattr(booking, "service_mode", "in_call")
            )
            slot_allocation_service.create_allocations_for_booking(
                db,
                booking=booking,
                buffer_before=buf_before,
                buffer_after=buf_after,
            )
            scheduling_service.allocate_resources(db, booking=booking, commit=False)
            db.flush()
    except IntegrityError as exc:
        db.rollback()
        err_lower = str(exc).lower()
        if slot_allocation_service.is_slot_allocation_conflict(exc) or (
            "provider_id" in err_lower and "start_time" in err_lower
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested time slot is no longer available.",
            ) from None
        raise
    except HTTPException:
        db.rollback()
        raise

    if booking.start_time and booking.provider_id is not None:
        recalculate_provider_itinerary(
            db,
            provider_id=booking.provider_id,
            target_date=booking.start_time.date(),
        )

    event_payload = {
        "id": booking.id,
        "client_id": booking.client_id,
        "provider_id": booking.provider_id,
        "service_id": booking.service_id,
        "start_time": booking.start_time.isoformat() if booking.start_time else None,
        "end_time": booking.end_time.isoformat() if booking.end_time else None,
        "status": booking.status,
        "admin_status": payload.status,
    }
    create_outbox_event(
        db,
        f"booking.{target_status.value}",
        event_payload,
        tenant_id=booking.tenant_id,
    )

    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        if slot_allocation_service.is_slot_allocation_conflict(exc):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="The requested time slot is no longer available.",
            ) from None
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
    booking = db.query(BookingModel).filter(BookingModel.id == booking_id, BookingModel.tenant_id == current_user.tenant_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if current_user.role == "provider" and booking.provider_id != current_user.provider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot modify another provider's booking")
    if not is_valid_transition(booking.status, BookingStatus.CONFIRMED):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid status transition")
    booking.status = BookingStatus.CONFIRMED
    payload = {
        "id": booking.id,
        "client_id": booking.client_id,
        "provider_id": booking.provider_id,
        "service_id": booking.service_id,
        "start_time": booking.start_time.isoformat() if booking.start_time else None,
        "end_time": booking.end_time.isoformat() if booking.end_time else None,
        "status": booking.status
    }
    create_outbox_event(db, "booking.confirmed", payload, tenant_id=booking.tenant_id)

    # Trigger dynamic itinerary recalculation
    if booking.start_time:
        recalculate_provider_itinerary(db, provider_id=booking.provider_id, target_date=booking.start_time.date())

    db.commit()
    db.refresh(booking)
    from ...services.sms.booking_notification_service import enqueue_booking_confirmation_sms
    enqueue_booking_confirmation_sms(db, booking)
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
    booking = db.query(BookingModel).filter(BookingModel.id == booking_id, BookingModel.tenant_id == current_user.tenant_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if current_user.role == "provider" and booking.provider_id != current_user.provider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot modify another provider's booking")
    if not is_valid_transition(booking.status, BookingStatus.IN_PROGRESS):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Cannot transition from {booking.status} to in_progress")
    booking.status = BookingStatus.IN_PROGRESS
    payload = {
        "id": booking.id,
        "client_id": booking.client_id,
        "provider_id": booking.provider_id,
        "service_id": booking.service_id,
        "start_time": booking.start_time.isoformat() if booking.start_time else None,
        "end_time": booking.end_time.isoformat() if booking.end_time else None,
        "status": booking.status
    }
    create_outbox_event(db, "booking.in_progress", payload, tenant_id=booking.tenant_id)
    db.commit()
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
    booking = db.query(BookingModel).filter(BookingModel.id == booking_id, BookingModel.tenant_id == current_user.tenant_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if current_user.role == "provider" and booking.provider_id != current_user.provider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot modify another provider's booking")
    if not is_valid_transition(booking.status, BookingStatus.CANCELLED):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid status transition")
    # Update status and release slot allocations and resources
    booking.status = BookingStatus.CANCELLED
    db.flush()
    slot_allocation_service.release_allocations_for_booking(db, booking.id)
    scheduling_service.release_resources(db, booking=booking, commit=False)

    # Trigger dynamic itinerary recalculation
    if booking.start_time:
        recalculate_provider_itinerary(db, provider_id=booking.provider_id, target_date=booking.start_time.date())

    payload = {
        "id": booking.id,
        "client_id": booking.client_id,
        "provider_id": booking.provider_id,
        "service_id": booking.service_id,
        "start_time": booking.start_time.isoformat() if booking.start_time else None,
        "end_time": booking.end_time.isoformat() if booking.end_time else None,
        "status": booking.status
    }
    create_outbox_event(db, "booking.cancelled", payload, tenant_id=booking.tenant_id)
    db.commit()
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
    booking = db.query(BookingModel).filter(BookingModel.id == booking_id, BookingModel.tenant_id == current_user.tenant_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if current_user.role == "provider" and booking.provider_id != current_user.provider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot modify another provider's booking")
    if not is_valid_transition(booking.status, BookingStatus.COMPLETED):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid status transition")
    booking.status = BookingStatus.COMPLETED
    # Resources can be considered released at the time the booking is completed
    scheduling_service.release_resources(db, booking=booking, commit=False)
    payload = {
        "id": booking.id,
        "client_id": booking.client_id,
        "provider_id": booking.provider_id,
        "service_id": booking.service_id,
        "start_time": booking.start_time.isoformat() if booking.start_time else None,
        "end_time": booking.end_time.isoformat() if booking.end_time else None,
        "status": booking.status
    }
    create_outbox_event(db, "booking.completed", payload, tenant_id=booking.tenant_id)
    db.commit()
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
    booking = db.query(BookingModel).filter(BookingModel.id == booking_id, BookingModel.tenant_id == current_user.tenant_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if current_user.role == "provider" and booking.provider_id != current_user.provider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cannot modify another provider's booking")
    if not is_valid_transition(booking.status, BookingStatus.NO_SHOW):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid status transition")
    booking.status = BookingStatus.NO_SHOW
    # Release resources on no-show to free up capacity
    scheduling_service.release_resources(db, booking=booking, commit=False)
    payload = {
        "id": booking.id,
        "client_id": booking.client_id,
        "provider_id": booking.provider_id,
        "service_id": booking.service_id,
        "start_time": booking.start_time.isoformat() if booking.start_time else None,
        "end_time": booking.end_time.isoformat() if booking.end_time else None,
        "status": booking.status
    }
    create_outbox_event(db, "booking.no_show", payload, tenant_id=booking.tenant_id)
    db.commit()
    db.refresh(booking)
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
    booking = db.query(BookingModel).filter(BookingModel.id == booking_id, BookingModel.tenant_id == current_user.tenant_id).first()
    if not booking:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Booking not found")
    if booking.status not in {BookingStatus.PENDING, BookingStatus.CONFIRMED, BookingStatus.RESCHEDULED}:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid status transition")

    # Preserve CONFIRMED (or PENDING if still PENDING) and atomically update slot allocations and resources
    orig_date = booking.start_time.date() if booking.start_time else None
    booking.status = (
        BookingStatus.PENDING
        if booking.status == BookingStatus.PENDING
        else BookingStatus.CONFIRMED
    )
    buf_before, buf_after = resolve_effective_buffers(
        booking.service, getattr(booking, "service_mode", "in_call")
    )

    try:
        slot_allocation_service.reschedule_allocations_for_booking(
            db,
            booking=booking,
            new_start=reschedule_in.new_start,
            new_end=reschedule_in.new_end,
            buffer_before=buf_before,
            buffer_after=buf_after,
        )
        scheduling_service.release_resources(db, booking=booking, commit=False)
        scheduling_service.allocate_resources(db, booking=booking, commit=False)

        # Trigger dynamic itinerary recalculation
        new_date = reschedule_in.new_start.date()
        recalculate_provider_itinerary(db, provider_id=booking.provider_id, target_date=new_date)
        if orig_date and orig_date != new_date:
            recalculate_provider_itinerary(db, provider_id=booking.provider_id, target_date=orig_date)

        payload = {
            "id": booking.id,
            "client_id": booking.client_id,
            "provider_id": booking.provider_id,
            "service_id": booking.service_id,
            "start_time": booking.start_time.isoformat() if booking.start_time else None,
            "end_time": booking.end_time.isoformat() if booking.end_time else None,
            "status": booking.status,
        }
        create_outbox_event(db, "booking.rescheduled", payload, tenant_id=current_user.tenant_id)
        db.commit()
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
            booking.id,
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
            booking.id,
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
