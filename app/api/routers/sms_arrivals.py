"""Public arrival capability and tenant-scoped staff arrival operations."""

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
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
    ArrivalCallSignalRequest,
    ArrivalCallSignalResponse,
    ArrivalCheckInRequest,
    ArrivalCheckInResponse,
    ArrivalListItem,
    ArrivalMessageItem,
)
from ...services.sms.arrival_event_broker import arrival_event_broker
from ...services.sms.arrival_service import (
    ArrivalExpiredError,
    ArrivalNotFoundError,
    ArrivalStateError,
    acknowledge_arrival as acknowledge_arrival_service,
    arrival_expires_at,
    build_admin_arrival_detail,
    create_arrival_session_for_booking,
    create_call_signal,
    create_staff_arrival_message,
    get_tenant_arrival_detail,
    list_tenant_arrivals,
    mark_customer_arrived,
)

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
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival is not available for this booking.",
        ) from None
    db.commit()
    return ArrivalCheckInResponse(
        status="arrived" if mutation.changed else "already_arrived",
        arrived_at=mutation.scoped.session.arrived_at,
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
    """Acknowledge and close an arrived session in the active tenant."""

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


@router.get("", response_model=list[ArrivalListItem])
async def list_arrivals(
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> list[ArrivalListItem]:
    """List structural arrival state without bearer tokens or customer PII."""

    now = datetime.now(timezone.utc)
    results: list[ArrivalListItem] = []
    for scoped in list_tenant_arrivals(db, tenant_id=tenant.id):
        expires_at = arrival_expires_at(scoped.session, scoped.booking)
        if scoped.session.acknowledged_at is not None:
            lifecycle_state = "acknowledged"
        elif expires_at <= now:
            lifecycle_state = "expired"
        elif scoped.session.arrived_at is not None:
            lifecycle_state = "arrived"
        else:
            lifecycle_state = "invited"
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
                arrived_at=scoped.session.arrived_at,
                acknowledged_at=scoped.session.acknowledged_at,
                created_at=scoped.session.created_at,
                expires_at=expires_at,
                booking_time=scoped.booking.start_time,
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
    """Create a digest-backed arrival capability for a tenant booking.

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
    """Post a staff reply into arrival_messages and auto-pause the AI concierge."""

    try:
        scoped, message = create_staff_arrival_message(
            db,
            tenant_id=tenant.id,
            arrival_id=arrival_id,
            actor_user_id=admin.id,
            body=payload.body,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    db.commit()
    db.refresh(message)
    return AdminArrivalReplyResponse(
        message=ArrivalMessageItem.model_validate(message),
        concierge_enabled=bool(scoped.session.concierge_enabled),
    )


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
