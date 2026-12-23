"""Public Arrival v2 capability router (header/body token auth only)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import logging
import mimetypes
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Body, Depends, Header, HTTPException, Query, Request, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from ..deps import DatabaseId, get_db
from ...core.rate_limiter import limiter
from ...core.state_machine import BookingStatus, is_valid_transition
from ...models.operational_settings import TenantOperationalSettings
from ...models.provider import Provider
from ...models.service import Service
from ...models.sms_arrival import SmsArrivalMessage
from ...models.tenant import Tenant
from ...schemas.sms_arrival import (
    ArrivalCallAnswerRequest,
    ArrivalCallCandidateRequest,
    ArrivalCallOfferRequest,
    ArrivalCallSessionResponse,
    ArrivalCallSignalRequest,
    ArrivalCallSignalResponse,
    ArrivalCheckInRequest,
    ArrivalCheckInResponse,
    ArrivalMessageItem,
    PublicArrivalCancelResponse,
    PublicArrivalMessageCreate,
    PublicArrivalMessageResponse,
    PublicArrivalRescheduleRequest,
    PublicArrivalRescheduleResponse,
    PublicArrivalSessionResponse,
    PublicArrivalSlotItem,
    PublicArrivalSlotsResponse,
)
from ...services import scheduling_service
from ...services.availability_service import get_available_slots
from ...services.booking import slot_allocation_service
from ...services.booking.appointment_workflow_service import (
    AppointmentWorkflowConflictError,
    AppointmentWorkflowNotFoundError,
    AppointmentWorkflowValidationError,
    reschedule_booking_atomically,
)
from ...services.booking.itinerary_service import recalculate_provider_itinerary
from ...services.outbox_service import create_outbox_event
from ...services.sms.arrival_event_broker import arrival_event_broker
from ...services.sms.arrival_service import (
    ARRIVAL_POST_BOOKING_GRACE,
    ARRIVAL_TOKEN_MAX_AGE,
    ArrivalExpiredError,
    ArrivalNotFoundError,
    ArrivalStateError,
    ArrivalWindowClosedError,
    add_call_ice_candidate,
    answer_call_session,
    build_public_arrival_view,
    close_arrival_session,
    compute_arrival_window_info,
    create_call_offer,
    create_call_signal,
    create_customer_arrival_message,
    end_call_session,
    get_active_call_session,
    list_arrival_messages,
    mark_customer_arrived,
    resolve_arrival_token,
    serialize_arrival_message,
    serialize_call_session,
)
from ...services.sms.booking_notification_service import build_booking_time_tokens
from ...services.sms.operational_settings_service import (
    get_or_create_operational_settings,
    normalize_quick_replies,
)
from ...services.sms.operations_service import resolve_mms_media_path
from ...services.sms.outbound_service import enqueue_outbound_message_transactional

logger = logging.getLogger(__name__)

_INVALID_CAPABILITY_DETAIL = "Arrival session is invalid or expired."

router = APIRouter(
    prefix="/api/public/arrival",
    tags=["public-arrival"],
)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _extract_arrival_token(
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    payload: Optional[ArrivalCheckInRequest] = None,
) -> str:
    """Extract capability token strictly from header or SecretStr body.

    Never reads URL path or query parameters so bearer tokens cannot enter
    access logs, proxy logs, or traces.
    """

    token = (x_arrival_token or "").strip()
    if not token and payload is not None:
        token = (payload.token.get_secret_value() or "").strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        )
    return token


def _is_media_filename_allowlisted(db: Session, filename: str) -> bool:
    """Strict DB allowlist confirming filename is referenced by an arrival media column."""
    if (
        db.query(TenantOperationalSettings.id)
        .filter(TenantOperationalSettings.arrival_parking_image_rel_path == filename)
        .first()
        is not None
    ):
        return True

    if (
        db.query(SmsArrivalMessage.id)
        .filter(SmsArrivalMessage.media_rel_path == filename)
        .first()
        is not None
    ):
        return True

    for (raw_replies,) in (
        db.query(TenantOperationalSettings.arrival_quick_replies_json)
        .filter(TenantOperationalSettings.arrival_quick_replies_json.isnot(None))
        .all()
    ):
        for item in normalize_quick_replies(raw_replies):
            if item.get("image_rel_path") == filename:
                return True

    return False


@router.get("/media/{filename}")
@limiter.limit("120/minute")
async def get_public_arrival_media(
    request: Request,
    filename: str,
    db: Session = Depends(get_db),
) -> Response:
    """Serve strictly allowlisted arrival media (parking photo / quick-reply / arrival message photo)."""
    clean_name = (filename or "").strip()
    if not clean_name or "/" in clean_name or "\\" in clean_name or ".." in clean_name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found.",
        )

    try:
        resolved_path = resolve_mms_media_path(clean_name)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found.",
        ) from None

    if not _is_media_filename_allowlisted(db, clean_name):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found.",
        )

    if not resolved_path.is_file():
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Media file not found.",
        )

    content = resolved_path.read_bytes()
    guessed_type, _ = mimetypes.guess_type(resolved_path.name)
    media_type = guessed_type or "application/octet-stream"
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get(
    "/session",
    response_model=PublicArrivalSessionResponse,
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def get_public_arrival_session(
    request: Request,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> PublicArrivalSessionResponse:
    """Return PII-minimized venue, appointment, instructions, window gating, and chat thread."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival is not available for this booking.",
        ) from None

    view = build_public_arrival_view(db, scoped)
    return PublicArrivalSessionResponse(**view)


@router.post(
    "/arrive",
    response_model=ArrivalCheckInResponse,
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def public_mark_arrived(
    request: Request,
    payload: Optional[ArrivalCheckInRequest] = Body(default=None),
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> ArrivalCheckInResponse:
    """Idempotently record customer arrival via X-Arrival-Token or SecretStr body."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token, payload=payload)
    try:
        mutation = mark_customer_arrived(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalWindowClosedError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival is not available for this booking.",
        ) from None

    db.commit()
    return ArrivalCheckInResponse(
        status="arrived" if mutation.changed else "already_arrived",
        arrived_at=mutation.scoped.session.arrived_at,
        deferred=mutation.deferred,
    )


@router.get(
    "/messages",
    response_model=list[ArrivalMessageItem],
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def list_public_arrival_messages(
    request: Request,
    after_id: Optional[int] = Query(default=None, ge=0),
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> list[ArrivalMessageItem]:
    """List arrival chat messages for a validated capability token."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival is not available for this booking.",
        ) from None

    messages = list_arrival_messages(
        db,
        tenant_id=scoped.booking.tenant_id,
        arrival_session_id=scoped.session.id,
        after_id=after_id,
    )
    return [ArrivalMessageItem(**serialize_arrival_message(msg)) for msg in messages]


@router.post(
    "/messages",
    response_model=PublicArrivalMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("60/minute")
async def post_public_arrival_message(
    request: Request,
    payload: PublicArrivalMessageCreate,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> PublicArrivalMessageResponse:
    """Persist a customer message (enforcing check-in gating) and schedule debounced concierge."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None

    win = compute_arrival_window_info(db, scoped)
    if not win["can_chat"]:
        if not win["arrival_chat_enabled"]:
            detail = "Arrival chat is disabled for this venue."
        else:
            detail = "Please tap 'I'm Here' to check in before sending a message."
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=detail,
        )

    try:
        customer_msg = create_customer_arrival_message(
            db,
            scoped=scoped,
            body=payload.body,
            schedule_debounced_concierge=True,
        )
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    db.commit()
    db.refresh(customer_msg)

    if scoped.session.acknowledged_at is not None:
        concierge_status = "acknowledged"
    elif (
        not scoped.session.concierge_enabled
        or scoped.session.provider_manual_reply_at is not None
    ):
        concierge_status = "disabled"
    else:
        concierge_status = "scheduled"

    return PublicArrivalMessageResponse(
        customer_message=ArrivalMessageItem(**serialize_arrival_message(customer_msg)),
        concierge_reply=None,
        concierge_status=concierge_status,
    )


@router.get("/events")
@limiter.limit("60/minute")
async def stream_public_arrival_events(
    request: Request,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Header-authenticated (X-Arrival-Token) SSE stream for one customer arrival session."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival is not available for this booking.",
        ) from None

    session_id = scoped.session.id

    async def event_generator():
        async with arrival_event_broker.subscribe_session(session_id) as queue:
            async for frame in arrival_event_broker.stream_queue(queue):
                if await request.is_disconnected():
                    break
                yield frame

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


# ---------------------------------------------------------------------------
# Zero-login client self-service: Slots, Reschedule (1-limit), Cancel
# ---------------------------------------------------------------------------


@router.get(
    "/slots",
    response_model=PublicArrivalSlotsResponse,
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def get_public_arrival_slots(
    request: Request,
    date: str = Query(..., description="Target date in YYYY-MM-DD format"),
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> PublicArrivalSlotsResponse:
    """Return available reschedule slots for the booking's provider and service on a date."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival is not available for this booking.",
        ) from None

    try:
        target_date = datetime.strptime(date.strip(), "%Y-%m-%d").date()
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="date must be in YYYY-MM-DD format.",
        ) from None

    service = (
        db.query(Service)
        .filter(
            Service.id == scoped.booking.service_id,
            Service.tenant_id == scoped.booking.tenant_id,
        )
        .first()
    )
    duration_min = int(service.duration) if service and service.duration else 60
    raw_slots = get_available_slots(
        db=db,
        service_duration=duration_min,
        provider_id=scoped.booking.provider_id,
        date=target_date,
        service_id=scoped.booking.service_id,
        service_mode=scoped.booking.service_mode or "in_call",
        location_id=scoped.booking.location_id,
        exclude_booking_id=scoped.booking.id,
    )
    items = [
        PublicArrivalSlotItem(start=s["start"], end=s["end"])
        for s in raw_slots
        if s.get("start") is not None and s.get("end") is not None
    ]
    return PublicArrivalSlotsResponse(
        date=date.strip(),
        service_duration_minutes=duration_min,
        slots=items,
    )


@router.post(
    "/reschedule",
    response_model=PublicArrivalRescheduleResponse,
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def post_public_arrival_reschedule(
    request: Request,
    payload: PublicArrivalRescheduleRequest,
    background_tasks: BackgroundTasks,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> PublicArrivalRescheduleResponse:
    """Zero-login client self-reschedule (1-reschedule limit, client_manage_cutoff_minutes)."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival is not available for this booking.",
        ) from None

    from ...core.clock import tenant_now

    now = tenant_now(scoped.booking.tenant_id, db)
    win = compute_arrival_window_info(db, scoped, now=now)
    if win["already_rescheduled"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This appointment has already been rescheduled once.",
        )
    if not win["can_reschedule"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Rescheduling is no longer available for this appointment.",
        )

    new_start_utc = _as_utc(payload.new_start)
    if new_start_utc <= now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="New appointment time must be in the future.",
        )

    duration_delta = _as_utc(scoped.booking.end_time) - _as_utc(scoped.booking.start_time)
    if duration_delta.total_seconds() <= 0:
        duration_delta = timedelta(minutes=60)
    new_end_utc = new_start_utc + duration_delta

    try:
        updated_booking = reschedule_booking_atomically(
            db,
            tenant_id=scoped.booking.tenant_id,
            booking_id=scoped.booking.id,
            new_start=new_start_utc,
            new_end=new_end_utc,
            actor_user_id=None,
            actor_type="customer",
            notify_client=False,
            provider_id=scoped.booking.provider_id,
        )
    except AppointmentWorkflowValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    except AppointmentWorkflowNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from None
    except AppointmentWorkflowConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None

    updated_booking.reschedule_count = int(updated_booking.reschedule_count or 0) + 1
    scoped.session.expires_at = min(
        _as_utc(scoped.session.created_at) + ARRIVAL_TOKEN_MAX_AGE,
        new_end_utc + ARRIVAL_POST_BOOKING_GRACE,
    )
    scoped.session.last_activity_at = now
    db.flush()

    # Confirmation SMS (fail-closed if account is enabled and conversation is not blocked)
    if scoped.account.is_enabled and not getattr(scoped.conversation, "is_blocked", False):
        tenant = db.query(Tenant).filter(Tenant.id == updated_booking.tenant_id).first()
        tz_name = getattr(tenant, "timezone", None)
        time_tokens = build_booking_time_tokens(new_start_utc, tz_name=tz_name, now_utc=now)
        formatted_time = time_tokens["time"]
        try:
            enqueue_outbound_message_transactional(
                db=db,
                account=scoped.account,
                conversation=scoped.conversation,
                body=f"Your appointment has been rescheduled to {formatted_time}.",
                author_type="system",
                status="queued",
                client_request_id=f"public-reschedule:{updated_booking.id}:{int(new_start_utc.timestamp())}",
                commit_metering=False,
                ai_metadata={
                    "arrival_session_id": scoped.session.id,
                    "booking_id": updated_booking.id,
                    "type": "public_reschedule_confirmation",
                },
            )
        except Exception as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Unable to dispatch reschedule confirmation SMS: {exc}",
            ) from None

    db.commit()
    db.refresh(updated_booking)

    arrival_event_broker.publish_tenant_event(
        updated_booking.tenant_id,
        "booking_rescheduled",
        {
            "booking_id": updated_booking.id,
            "arrival_session_id": scoped.session.id,
            "new_start": updated_booking.start_time.isoformat(),
            "title": "Booking Rescheduled by Client",
            "bodyLines": ["Client moved their appointment via arrival link."],
        },
    )
    arrival_event_broker.publish_tenant_event(
        updated_booking.tenant_id,
        "calendar_refresh",
        {"booking_id": updated_booking.id},
    )
    from ...services.calendar.google_calendar_service import (
        run_booking_google_calendar_sync_in_background,
    )

    background_tasks.add_task(
        run_booking_google_calendar_sync_in_background,
        updated_booking.id,
        updated_booking.tenant_id,
        "upsert",
    )
    return PublicArrivalRescheduleResponse(
        status="rescheduled",
        booking_start_time=updated_booking.start_time,
        booking_end_time=updated_booking.end_time,
        reschedule_count=int(updated_booking.reschedule_count),
    )


@router.post(
    "/cancel",
    response_model=PublicArrivalCancelResponse,
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def post_public_arrival_cancel(
    request: Request,
    background_tasks: BackgroundTasks,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> PublicArrivalCancelResponse:
    """Zero-login client self-cancel with full provider lock, slot/resource release, itinerary recalc, and outbox."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival is not available for this booking.",
        ) from None

    from ...core.clock import tenant_now

    now = tenant_now(scoped.booking.tenant_id, db)
    win = compute_arrival_window_info(db, scoped, now=now)
    if not win["can_cancel"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cancellation is no longer available for this appointment.",
        )

    booking = scoped.booking
    # Lock Provider row (matches bookings.py concurrency pattern)
    db.query(Provider).filter(
        Provider.id == booking.provider_id,
        Provider.tenant_id == booking.tenant_id,
    ).with_for_update().first()

    if not is_valid_transition(booking.status, BookingStatus.CANCELLED):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Booking cannot be cancelled in its current status.",
        )

    booking.status = BookingStatus.CANCELLED
    db.flush()
    slot_allocation_service.release_allocations_for_booking(db, booking.id)
    scheduling_service.release_resources(db, booking=booking, commit=False)
    if booking.start_time is not None:
        recalculate_provider_itinerary(
            db,
            provider_id=booking.provider_id,
            target_date=_as_utc(booking.start_time).date(),
        )

    close_arrival_session(
        db,
        tenant_id=booking.tenant_id,
        arrival_id=scoped.session.id,
        actor_user_id=None,
        now=now,
    )

    outbox_payload = {
        "id": booking.id,
        "client_id": booking.client_id,
        "provider_id": booking.provider_id,
        "service_id": booking.service_id,
        "start_time": booking.start_time.isoformat() if booking.start_time else None,
        "end_time": booking.end_time.isoformat() if booking.end_time else None,
        "status": booking.status.value,
        "cancelled_by": "customer",
    }
    create_outbox_event(
        db, "booking.cancelled", outbox_payload, tenant_id=booking.tenant_id
    )
    db.commit()

    arrival_event_broker.publish_tenant_event(
        booking.tenant_id,
        "calendar_refresh",
        {"booking_id": booking.id},
    )
    from ...services.calendar.google_calendar_service import (
        run_booking_google_calendar_sync_in_background,
    )

    background_tasks.add_task(
        run_booking_google_calendar_sync_in_background,
        booking.id,
        booking.tenant_id,
        "delete",
    )
    return PublicArrivalCancelResponse(status="cancelled", cancelled_at=now)


# ---------------------------------------------------------------------------
# Stateful WebRTC Call Session endpoints (customer side)
# ---------------------------------------------------------------------------


@router.get(
    "/call",
    response_model=Optional[ArrivalCallSessionResponse],
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def get_public_active_call(
    request: Request,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> Optional[ArrivalCallSessionResponse]:
    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival is not available for this booking.",
        ) from None

    call = get_active_call_session(
        db, tenant_id=scoped.booking.tenant_id, arrival_session_id=scoped.session.id
    )
    if call is None:
        return None
    cfg = get_or_create_operational_settings(db, scoped.booking.tenant_id)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/call/offer",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("60/minute")
async def post_public_call_offer(
    request: Request,
    payload: ArrivalCallOfferRequest,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None

    win = compute_arrival_window_info(db, scoped)
    if not win["can_call"]:
        detail = (
            "Voice calling is disabled for this venue."
            if not win["voice_call_enabled"]
            else "Please tap 'I'm Here' to check in before placing a call."
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    try:
        call = create_call_offer(
            db,
            scoped=scoped,
            caller="customer",
            offer_sdp=payload.offer_sdp,
        )
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    cfg = get_or_create_operational_settings(db, scoped.booking.tenant_id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/call/{call_id}/answer",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def post_public_call_answer(
    request: Request,
    call_id: DatabaseId,
    payload: ArrivalCallAnswerRequest,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
        call = answer_call_session(
            db, scoped=scoped, call_id=call_id, answer_sdp=payload.answer_sdp
        )
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call session not found.",
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None

    cfg = get_or_create_operational_settings(db, scoped.booking.tenant_id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/call/{call_id}/candidate",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def post_public_call_candidate(
    request: Request,
    call_id: DatabaseId,
    payload: ArrivalCallCandidateRequest,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
        call = add_call_ice_candidate(
            db,
            scoped=scoped,
            call_id=call_id,
            role="customer",
            candidate=payload.candidate,
        )
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call session not found.",
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None

    cfg = get_or_create_operational_settings(db, scoped.booking.tenant_id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/call/{call_id}/end",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def post_public_call_end(
    request: Request,
    call_id: DatabaseId,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
        call = end_call_session(db, scoped=scoped, call_id=call_id, end_status="ended")
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call session not found.",
        ) from None

    cfg = get_or_create_operational_settings(db, scoped.booking.tenant_id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/call/{call_id}/decline",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_200_OK,
)
@limiter.limit("60/minute")
async def post_public_call_decline(
    request: Request,
    call_id: DatabaseId,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
        call = end_call_session(
            db, scoped=scoped, call_id=call_id, end_status="declined"
        )
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call session not found.",
        ) from None

    cfg = get_or_create_operational_settings(db, scoped.booking.tenant_id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/call/signal",
    response_model=ArrivalCallSignalResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("120/minute")
async def post_public_call_signal(
    request: Request,
    payload: ArrivalCallSignalRequest,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> ArrivalCallSignalResponse:
    """Persist and relay an anonymized WebRTC audio signal from the customer."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
        if payload.signal_type == "offer":
            win = compute_arrival_window_info(db, scoped)
            if not win["can_call"]:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Please check in before placing a call.",
                )
        signal = create_call_signal(
            db,
            scoped=scoped,
            call_id=payload.call_id,
            sender_role="customer",
            signal_type=payload.signal_type,
            payload=payload.payload,
        )
    except HTTPException:
        raise
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError as exc:
        detail_msg = str(exc)
        status_code = (
            status.HTTP_413_CONTENT_TOO_LARGE
            if "exceeds maximum size" in detail_msg
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=status_code, detail=detail_msg) from None

    db.commit()
    db.refresh(signal)
    return ArrivalCallSignalResponse.model_validate(signal)
