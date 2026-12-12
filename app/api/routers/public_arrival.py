"""Public Arrival v2 capability router (header/body token auth only)."""

from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from ..deps import get_db
from ...schemas.sms_arrival import (
    ArrivalCallSignalRequest,
    ArrivalCallSignalResponse,
    ArrivalCheckInRequest,
    ArrivalCheckInResponse,
    ArrivalMessageItem,
    PublicArrivalMessageCreate,
    PublicArrivalMessageResponse,
    PublicArrivalSessionResponse,
)
from ...services.sms.arrival_concierge_service import (
    ConciergeUnavailableError,
    generate_concierge_reply,
)
from ...services.sms.arrival_event_broker import arrival_event_broker
from ...services.sms.arrival_service import (
    ArrivalExpiredError,
    ArrivalNotFoundError,
    ArrivalStateError,
    build_public_arrival_view,
    create_call_signal,
    create_concierge_arrival_message,
    create_customer_arrival_message,
    list_arrival_messages,
    mark_customer_arrived,
    resolve_arrival_token,
)

router = APIRouter(prefix="/api/public/arrival", tags=["public-arrival"])

_INVALID_CAPABILITY_DETAIL = "Arrival session is invalid or expired."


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


@router.get(
    "/session",
    response_model=PublicArrivalSessionResponse,
    status_code=status.HTTP_200_OK,
)
async def get_public_arrival_session(
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> PublicArrivalSessionResponse:
    """Return PII-minimized venue, appointment, state, and chat thread."""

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
async def public_mark_arrived(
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


@router.get(
    "/messages",
    response_model=list[ArrivalMessageItem],
    status_code=status.HTTP_200_OK,
)
async def list_public_arrival_messages(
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
    return [ArrivalMessageItem.model_validate(msg) for msg in messages]


@router.post(
    "/messages",
    response_model=PublicArrivalMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_public_arrival_message(
    payload: PublicArrivalMessageCreate,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> PublicArrivalMessageResponse:
    """Persist a customer message and invoke Waiting Concierge when enabled.

    Fails closed with HTTP 503 if Waiting Concierge is active and the LLM
    provider is unconfigured or unavailable (the customer message remains
    durably persisted for staff).
    """

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
        customer_msg = create_customer_arrival_message(db, scoped=scoped, body=payload.body)
    except (ArrivalNotFoundError, ArrivalExpiredError):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=_INVALID_CAPABILITY_DETAIL,
        ) from None
    except ArrivalStateError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None

    # Commit the customer's message before invoking external LLM so staff
    # never lose a guest's message if the AI concierge fails closed.
    db.commit()
    db.refresh(customer_msg)

    if scoped.session.acknowledged_at is not None:
        return PublicArrivalMessageResponse(
            customer_message=ArrivalMessageItem.model_validate(customer_msg),
            concierge_reply=None,
            concierge_status="acknowledged",
        )

    if not scoped.session.concierge_enabled:
        return PublicArrivalMessageResponse(
            customer_message=ArrivalMessageItem.model_validate(customer_msg),
            concierge_reply=None,
            concierge_status="disabled",
        )

    try:
        reply_text, ai_metadata = await generate_concierge_reply(
            db,
            scoped=scoped,
            customer_message=customer_msg.body,
        )
    except ConciergeUnavailableError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "error_code": "CONCIERGE_UNAVAILABLE",
                "message": "Waiting concierge is temporarily unavailable. Your message has been delivered to staff.",
                "details": {"customer_message_id": customer_msg.id},
            },
        ) from None

    concierge_msg = create_concierge_arrival_message(
        db,
        scoped=scoped,
        body=reply_text,
        ai_metadata=ai_metadata,
    )
    db.commit()
    db.refresh(concierge_msg)

    return PublicArrivalMessageResponse(
        customer_message=ArrivalMessageItem.model_validate(customer_msg),
        concierge_reply=ArrivalMessageItem.model_validate(concierge_msg),
        concierge_status="replied",
    )


@router.get("/events")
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


@router.post(
    "/call/signal",
    response_model=ArrivalCallSignalResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_public_call_signal(
    payload: ArrivalCallSignalRequest,
    x_arrival_token: Optional[str] = Header(default=None, alias="X-Arrival-Token"),
    db: Session = Depends(get_db),
) -> ArrivalCallSignalResponse:
    """Persist and relay an anonymized WebRTC audio signal from the customer."""

    token = _extract_arrival_token(x_arrival_token=x_arrival_token)
    try:
        scoped = resolve_arrival_token(db, token)
        signal = create_call_signal(
            db,
            scoped=scoped,
            call_id=payload.call_id,
            sender_role="customer",
            signal_type=payload.signal_type,
            payload=payload.payload,
        )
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
