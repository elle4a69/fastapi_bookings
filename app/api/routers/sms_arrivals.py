"""Public arrival capability and tenant-scoped staff arrival operations (Arrivals v2)."""

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from ..deps import DatabaseId, get_current_admin, get_current_tenant, get_db
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.sms_arrival import (
    AdminArrivalCreateRequest,
    AdminArrivalCreateResponse,
    AdminArrivalDetailResponse,
    AdminArrivalReplyRequest,
    AdminArrivalReplyResponse,
    ArrivalAcknowledgeResponse,
    ArrivalCallAnswerRequest,
    ArrivalCallCandidateRequest,
    ArrivalCallOfferRequest,
    ArrivalCallSessionResponse,
    ArrivalCallSignalRequest,
    ArrivalCallSignalResponse,
    ArrivalCheckInRequest,
    ArrivalCheckInResponse,
    ArrivalCloseResponse,
    ArrivalEndWarningAckResponse,
    ArrivalListItem,
    ArrivalMessageItem,
)
from ...services.sms.arrival_event_broker import arrival_event_broker
from ...services.sms.arrival_service import (
    ArrivalDeliveryError,
    ArrivalExpiredError,
    ArrivalNotFoundError,
    ArrivalStateError,
    ArrivalWindowClosedError,
    acknowledge_arrival as acknowledge_arrival_service,
    acknowledge_booking_end_warning,
    add_call_ice_candidate,
    answer_call_session,
    arrival_expires_at,
    build_admin_arrival_detail,
    close_arrival_session,
    compute_arrival_state,
    create_arrival_session_for_booking,
    create_call_offer,
    create_call_signal,
    create_staff_arrival_message,
    end_call_session,
    get_active_call_session,
    get_tenant_arrival_detail,
    list_tenant_arrivals,
    mark_customer_arrived,
    serialize_arrival_message,
    serialize_call_session,
    session_ids_with_customer_messages,
)
from ...services.sms.operational_settings_service import get_or_create_operational_settings
from ...services.sms.operations_service import validate_and_save_mms_image

router = APIRouter(prefix="/sms/arrivals", tags=["sms-arrivals"])

_INVALID_CAPABILITY_DETAIL = "Arrival session is invalid or expired."


@router.post(
    "/public/arrive",
    response_model=ArrivalCheckInResponse,
    status_code=status.HTTP_200_OK,
)
async def client_arrive(
    payload: ArrivalCheckInRequest,
    db: Session = Depends(get_db),
) -> ArrivalCheckInResponse:
    """Consume an arrival capability supplied in the request body.

    The bearer value is intentionally excluded from paths, query strings,
    responses, logs and audit event metadata.
    """

    try:
        mutation = mark_customer_arrived(db, payload.token.get_secret_value())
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


@router.post(
    "/{arrival_id}/acknowledge",
    response_model=ArrivalAcknowledgeResponse,
    status_code=status.HTTP_200_OK,
)
async def acknowledge_arrival(
    arrival_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ArrivalAcknowledgeResponse:
    """Acknowledge an arrived session in the active tenant and schedule 2-min follow-up."""

    try:
        mutation = acknowledge_arrival_service(
            db,
            tenant_id=tenant.id,
            arrival_id=arrival_id,
            actor_user_id=admin.id,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival must be recorded before acknowledgement.",
        ) from None
    db.commit()
    return ArrivalAcknowledgeResponse(
        status="acknowledged" if mutation.changed else "already_acknowledged",
        acknowledged_at=mutation.scoped.session.acknowledged_at,
    )


@router.post(
    "/{arrival_id}/ack-end-warning",
    response_model=ArrivalEndWarningAckResponse,
    status_code=status.HTTP_200_OK,
)
async def ack_end_warning(
    arrival_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ArrivalEndWarningAckResponse:
    """Acknowledge an active booking-end warning alarm and silence all connected devices."""

    try:
        mutation = acknowledge_booking_end_warning(
            db,
            tenant_id=tenant.id,
            arrival_id=arrival_id,
            actor_user_id=admin.id,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    db.commit()
    return ArrivalEndWarningAckResponse(
        status="acknowledged" if mutation.changed else "already_acknowledged",
        arrival_id=mutation.scoped.session.id,
        acknowledged_at=mutation.scoped.session.booking_end_alarm_acked_at,
    )


@router.post(
    "/{arrival_id}/close",
    response_model=ArrivalCloseResponse,
    status_code=status.HTTP_200_OK,
)
async def close_arrival(
    arrival_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ArrivalCloseResponse:
    """Close an arrival session, revoke its ShortLinks, and promote deferred guests."""

    try:
        mutation = close_arrival_session(
            db,
            tenant_id=tenant.id,
            arrival_id=arrival_id,
            actor_user_id=admin.id,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    db.commit()
    return ArrivalCloseResponse(
        status="closed" if mutation.changed else "already_closed",
        closed_at=mutation.scoped.session.closed_at or datetime.now(timezone.utc),
    )


@router.get("", response_model=list[ArrivalListItem])
async def list_arrivals(
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> list[ArrivalListItem]:
    """List structural arrival state without bearer tokens or customer PII."""

    now = datetime.now(timezone.utc)
    scoped_items = list_tenant_arrivals(db, tenant_id=tenant.id)
    customer_msg_session_ids = session_ids_with_customer_messages(
        db, [s.session.id for s in scoped_items]
    )
    results: list[ArrivalListItem] = []
    for scoped in scoped_items:
        expires_at = arrival_expires_at(scoped.session, scoped.booking)
        lifecycle_state = compute_arrival_state(scoped.session, scoped.booking, now=now)
        confirmed_arrived = bool(
            scoped.session.arrived_at is not None
            and scoped.session.id in customer_msg_session_ids
        )
        results.append(
            ArrivalListItem(
                id=scoped.session.id,
                booking_id=scoped.booking.id,
                conversation_id=scoped.conversation.id,
                provider_id=scoped.booking.provider_id,
                sms_account_id=scoped.account.id,
                service_id=scoped.booking.service_id,
                location_id=scoped.booking.location_id,
                state=lifecycle_state,
                confirmed_arrived=confirmed_arrived,
                arrived_at=scoped.session.arrived_at,
                acknowledged_at=scoped.session.acknowledged_at,
                created_at=scoped.session.created_at,
                expires_at=expires_at,
                booking_time=scoped.booking.start_time,
                room_details_sent_at=scoped.session.room_details_sent_at,
                booking_end_alarm_at=scoped.session.booking_end_alarm_at,
                booking_end_alarm_active=bool(scoped.session.booking_end_alarm_active),
                booking_end_alarm_acked_at=scoped.session.booking_end_alarm_acked_at,
                followup_alert_active=bool(scoped.session.followup_alert_active),
                followup_reason=scoped.session.followup_reason,
                voice_guard_until=scoped.session.voice_guard_until,
                closed_at=scoped.session.closed_at,
                deferred_loud_alert_at=scoped.session.deferred_loud_alert_at,
            )
        )
    return results


@router.post(
    "",
    response_model=AdminArrivalCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_arrival(
    payload: AdminArrivalCreateRequest,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> AdminArrivalCreateResponse:
    """Create (or cleanly re-issue) a digest-backed arrival capability for a tenant booking.

    Returns the fragment invitation path ``/arrive#<token>`` once to the caller.
    """

    try:
        invitation = create_arrival_session_for_booking(
            db,
            tenant_id=tenant.id,
            booking_id=payload.booking_id,
            conversation_id=payload.conversation_id,
        )
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Booking or conversation not eligible for arrival.",
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None

    db.commit()
    return AdminArrivalCreateResponse(
        arrival_id=invitation.session.id,
        booking_id=invitation.session.booking_id,
        conversation_id=invitation.session.conversation_id,
        invitation_path=f"/arrive#{invitation.token}",
        expires_at=invitation.expires_at,
    )


@router.get("/events")
async def stream_tenant_arrival_events(
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
) -> StreamingResponse:
    """Header-authenticated SSE stream of PII-free tenant arrival and call events."""

    tenant_id = tenant.id

    async def event_generator():
        async with arrival_event_broker.subscribe_tenant(tenant_id) as queue:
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


@router.get(
    "/{arrival_id}",
    response_model=AdminArrivalDetailResponse,
    status_code=status.HTTP_200_OK,
)
async def get_arrival_detail(
    arrival_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> AdminArrivalDetailResponse:
    """Fetch authenticated tenant-scoped arrival detail and live chat messages."""

    try:
        detail = build_admin_arrival_detail(db, tenant_id=tenant.id, arrival_id=arrival_id)
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    return AdminArrivalDetailResponse(**detail)


@router.post(
    "/{arrival_id}/messages",
    response_model=AdminArrivalReplyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def reply_to_arrival(
    arrival_id: DatabaseId,
    payload: AdminArrivalReplyRequest,
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> AdminArrivalReplyResponse:
    """Post a staff reply (or Quick Reply slot 0..5) into arrival_messages with fail-closed SMS/MMS."""

    try:
        scoped, message, meta = create_staff_arrival_message(
            db,
            tenant_id=tenant.id,
            arrival_id=arrival_id,
            actor_user_id=admin.id,
            body=payload.body,
            quick_reply_slot=payload.quick_reply_slot,
            is_room_details=payload.is_room_details,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    except ArrivalDeliveryError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    db.commit()
    db.refresh(message)
    return AdminArrivalReplyResponse(
        message=ArrivalMessageItem(**serialize_arrival_message(message)),
        concierge_enabled=bool(scoped.session.concierge_enabled),
        sms_dispatched=bool(meta["sms_dispatched"]),
        room_details_triggered=bool(meta["room_details_triggered"]),
        voice_guard_until=meta["voice_guard_until"],
        booking_end_alarm_at=meta["booking_end_alarm_at"],
    )


@router.post(
    "/{arrival_id}/messages/mms",
    response_model=AdminArrivalReplyResponse,
    status_code=status.HTTP_201_CREATED,
)
async def reply_to_arrival_mms(
    arrival_id: DatabaseId,
    image: UploadFile = File(...),
    body: str = Form(""),
    is_room_details: bool = Form(False),
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> AdminArrivalReplyResponse:
    """Upload an ad-hoc MMS photo and post it as a staff arrival reply with fail-closed delivery."""

    try:
        scoped_check = get_tenant_arrival_detail(
            db, tenant_id=tenant.id, arrival_id=arrival_id
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    if scoped_check.session.status == "closed" or scoped_check.session.closed_at is not None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot reply to a closed arrival session.",
        )

    raw_bytes = await image.read()
    try:
        saved_meta = validate_and_save_mms_image(raw_bytes)
    except OverflowError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=str(exc),
        ) from None
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None

    saved_rel_path = saved_meta["media_rel_path"]
    saved_content_type = saved_meta.get("content_type")

    try:
        scoped, message, meta = create_staff_arrival_message(
            db,
            tenant_id=tenant.id,
            arrival_id=arrival_id,
            actor_user_id=admin.id,
            body=body,
            is_room_details=is_room_details,
            media_rel_path=saved_rel_path,
            media_content_type=saved_content_type,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    except ArrivalDeliveryError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    db.commit()
    db.refresh(message)
    return AdminArrivalReplyResponse(
        message=ArrivalMessageItem(**serialize_arrival_message(message)),
        concierge_enabled=bool(scoped.session.concierge_enabled),
        sms_dispatched=bool(meta["sms_dispatched"]),
        room_details_triggered=bool(meta["room_details_triggered"]),
        voice_guard_until=meta["voice_guard_until"],
        booking_end_alarm_at=meta["booking_end_alarm_at"],
    )


# ---------------------------------------------------------------------------
# Stateful WebRTC Call Session endpoints (SmsArrivalCallSession)
# ---------------------------------------------------------------------------


@router.get(
    "/{arrival_id}/call",
    response_model=Optional[ArrivalCallSessionResponse],
    status_code=status.HTTP_200_OK,
)
async def get_staff_active_call(
    arrival_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> Optional[ArrivalCallSessionResponse]:
    try:
        scoped = get_tenant_arrival_detail(db, tenant_id=tenant.id, arrival_id=arrival_id)
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    call = get_active_call_session(
        db, tenant_id=tenant.id, arrival_session_id=scoped.session.id
    )
    if call is None:
        return None
    cfg = get_or_create_operational_settings(db, tenant.id)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/{arrival_id}/call/offer",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_staff_call_offer(
    arrival_id: DatabaseId,
    payload: ArrivalCallOfferRequest,
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    """Create a staff-initiated WebRTC offer and send a fail-closed /c/{code} wake SMS."""

    try:
        scoped = get_tenant_arrival_detail(db, tenant_id=tenant.id, arrival_id=arrival_id)
        base_url = str(request.base_url).rstrip("/")
        call = create_call_offer(
            db,
            scoped=scoped,
            caller="staff",
            offer_sdp=payload.offer_sdp,
            base_url=base_url,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    except ArrivalDeliveryError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    cfg = get_or_create_operational_settings(db, tenant.id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/{arrival_id}/call/{call_id}/answer",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_200_OK,
)
async def post_staff_call_answer(
    arrival_id: DatabaseId,
    call_id: DatabaseId,
    payload: ArrivalCallAnswerRequest,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    try:
        scoped = get_tenant_arrival_detail(db, tenant_id=tenant.id, arrival_id=arrival_id)
        call = answer_call_session(
            db, scoped=scoped, call_id=call_id, answer_sdp=payload.answer_sdp
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call session not found.",
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None

    cfg = get_or_create_operational_settings(db, tenant.id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/{arrival_id}/call/{call_id}/candidate",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_200_OK,
)
async def post_staff_call_candidate(
    arrival_id: DatabaseId,
    call_id: DatabaseId,
    payload: ArrivalCallCandidateRequest,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    try:
        scoped = get_tenant_arrival_detail(db, tenant_id=tenant.id, arrival_id=arrival_id)
        call = add_call_ice_candidate(
            db,
            scoped=scoped,
            call_id=call_id,
            role="staff",
            candidate=payload.candidate,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call session not found.",
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from None

    cfg = get_or_create_operational_settings(db, tenant.id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/{arrival_id}/call/{call_id}/end",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_200_OK,
)
async def post_staff_call_end(
    arrival_id: DatabaseId,
    call_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    try:
        scoped = get_tenant_arrival_detail(db, tenant_id=tenant.id, arrival_id=arrival_id)
        call = end_call_session(db, scoped=scoped, call_id=call_id, end_status="ended")
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call session not found.",
        ) from None

    cfg = get_or_create_operational_settings(db, tenant.id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/{arrival_id}/call/{call_id}/decline",
    response_model=ArrivalCallSessionResponse,
    status_code=status.HTTP_200_OK,
)
async def post_staff_call_decline(
    arrival_id: DatabaseId,
    call_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ArrivalCallSessionResponse:
    try:
        scoped = get_tenant_arrival_detail(db, tenant_id=tenant.id, arrival_id=arrival_id)
        call = end_call_session(
            db, scoped=scoped, call_id=call_id, end_status="declined"
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Call session not found.",
        ) from None

    cfg = get_or_create_operational_settings(db, tenant.id)
    db.commit()
    db.refresh(call)
    return ArrivalCallSessionResponse(**serialize_call_session(call, cfg=cfg))


@router.post(
    "/{arrival_id}/call/signal",
    response_model=ArrivalCallSignalResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_staff_call_signal(
    arrival_id: DatabaseId,
    payload: ArrivalCallSignalRequest,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> ArrivalCallSignalResponse:
    """Persist and relay a tenant-scoped anonymized WebRTC audio signal from staff."""

    try:
        scoped = get_tenant_arrival_detail(db, tenant_id=tenant.id, arrival_id=arrival_id)
        signal = create_call_signal(
            db,
            scoped=scoped,
            call_id=payload.call_id,
            sender_role="staff",
            signal_type=payload.signal_type,
            payload=payload.payload,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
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
