"""Admin & provider-scoped API router for Native Autonomous Appointment Workflows."""

from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from ..deps import DatabaseId, get_current_tenant, get_db, require_role
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.appointment_workflow import (
    AppointmentAssistantMessageReplyResponse,
    AppointmentAssistantMessageRequest,
    AppointmentAssistantMessageResponse,
    AppointmentAssistantThreadResponse,
    AppointmentWorkflowAlertAckRequest,
    AppointmentWorkflowAlertAckResponse,
    AppointmentWorkflowCaseActionRequest,
    AppointmentWorkflowCaseDetailResponse,
    AppointmentWorkflowCaseListItem,
    AppointmentWorkflowEtaRequest,
    AppointmentWorkflowNudgeRequest,
    AppointmentWorkflowPauseRequest,
    AppointmentWorkflowRescheduleRequest,
    AppointmentWorkflowResolveRequest,
    AppointmentWorkflowRunCheckResponse,
)
from ...services.booking.appointment_workflow_service import (
    AppointmentWorkflowAIError,
    AppointmentWorkflowConflictError,
    AppointmentWorkflowDeliveryError,
    AppointmentWorkflowNotFoundError,
    AppointmentWorkflowValidationError,
    acknowledge_assistant_alerts,
    execute_user_case_action,
    get_workflow_case_detail,
    handle_user_enquiry_message,
    list_assistant_thread,
    list_workflow_cases,
    process_appointment_workflow_tick,
    record_staff_eta,
    reschedule_booking_atomically,
    resolve_workflow_case,
    send_manual_nudge,
    set_workflow_pause,
)

router = APIRouter(prefix="/appointment-workflows", tags=["appointment-workflows"])

_STAFF_OR_PROVIDER_DEP = require_role(["owner", "admin", "staff", "provider"])


def _scoped_provider_id(user: User) -> Optional[int]:
    if (user.role or "").lower() == "provider":
        if user.provider_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Provider account is not linked to a provider profile.",
            )
        return user.provider_id
    return None


@router.get("", response_model=List[AppointmentWorkflowCaseListItem])
def list_cases(
    bucket: Optional[str] = Query(
        None,
        description="Optional queue bucket: active, escalated, eta_received, resolved, all",
    ),
    state: Optional[str] = Query(None, description="Optional exact workflow state filter"),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> List[AppointmentWorkflowCaseListItem]:
    """List tenant-scoped (and provider-scoped for provider role) appointment workflow cases."""
    items = list_workflow_cases(
        db,
        tenant_id=tenant.id,
        bucket=bucket,
        state=state,
        provider_id=_scoped_provider_id(current_user),
    )
    return [AppointmentWorkflowCaseListItem(**item) for item in items]


# Static routes MUST be declared BEFORE /{case_id} to avoid path shadowing
@router.get("/assistant/thread", response_model=AppointmentAssistantThreadResponse)
def get_assistant_thread(
    case_id: Optional[int] = Query(None, description="Optional case filter"),
    limit: int = Query(100, ge=1, le=200),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentAssistantThreadResponse:
    """Return persistent phone-redacted Appointment Assistant messages and unacked alert count."""
    data = list_assistant_thread(
        db,
        tenant_id=tenant.id,
        provider_id=_scoped_provider_id(current_user),
        case_id=case_id,
        limit=limit,
    )
    return AppointmentAssistantThreadResponse(
        messages=[
            AppointmentAssistantMessageResponse.model_validate(m) for m in data["messages"]
        ],
        unacked_alert_count=data["unacked_alert_count"],
    )


@router.post("/assistant/message", response_model=AppointmentAssistantMessageReplyResponse)
async def post_assistant_message(
    payload: AppointmentAssistantMessageRequest,
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentAssistantMessageReplyResponse:
    """Send an operator enquiry to the Appointment Assistant (fails closed on AI error)."""
    try:
        result = await handle_user_enquiry_message(
            db,
            tenant_id=tenant.id,
            user_id=current_user.id,
            text=payload.text,
            provider_id=_scoped_provider_id(current_user),
            case_id=payload.case_id,
        )
    except AppointmentWorkflowNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from None
    except AppointmentWorkflowValidationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from None
    except AppointmentWorkflowAIError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from None

    return AppointmentAssistantMessageReplyResponse(
        user_message=AppointmentAssistantMessageResponse.model_validate(
            result["user_message"]
        ),
        assistant_message=(
            AppointmentAssistantMessageResponse.model_validate(
                result["assistant_message"]
            )
            if result.get("assistant_message") is not None
            else None
        ),
        ai_enabled=bool(result.get("ai_enabled", True)),
    )


@router.post("/alerts/ack", response_model=AppointmentWorkflowAlertAckResponse)
def ack_workflow_alerts(
    payload: Optional[AppointmentWorkflowAlertAckRequest] = Body(default=None),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentWorkflowAlertAckResponse:
    """Acknowledge Appointment Assistant alerts and broadcast appointment_workflow_alert_acked."""
    result = acknowledge_assistant_alerts(
        db,
        tenant_id=tenant.id,
        provider_id=_scoped_provider_id(current_user),
        case_id=payload.case_id if payload else None,
        message_ids=payload.message_ids if payload else None,
    )
    db.commit()
    return AppointmentWorkflowAlertAckResponse(**result)


@router.post("/run-check", response_model=AppointmentWorkflowRunCheckResponse)
async def run_workflow_check(
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentWorkflowRunCheckResponse:
    """Manually trigger an appointment workflow monitoring sweep for the active scope."""
    summary = await process_appointment_workflow_tick(
        db,
        tenant_id=tenant.id,
        provider_id=_scoped_provider_id(current_user),
        force=True,
    )
    db.commit()
    return AppointmentWorkflowRunCheckResponse(
        checked_bookings=summary.checked_bookings,
        cases_created=summary.cases_created,
        check_ins_sent=summary.check_ins_sent,
        late_nudges_sent=summary.late_nudges_sent,
        escalated=summary.escalated,
        auto_resolved=summary.auto_resolved,
    )


@router.get("/{case_id}", response_model=AppointmentWorkflowCaseDetailResponse)
def get_case_detail(
    case_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentWorkflowCaseDetailResponse:
    """Retrieve a single appointment workflow case with its audit timeline."""
    try:
        detail = get_workflow_case_detail(
            db,
            tenant_id=tenant.id,
            case_id=case_id,
            provider_id=_scoped_provider_id(current_user),
        )
    except AppointmentWorkflowNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from None
    return AppointmentWorkflowCaseDetailResponse(**detail)


@router.post(
    "/{case_id}/actions/{action}", response_model=AppointmentWorkflowCaseDetailResponse
)
async def run_case_action(
    case_id: DatabaseId,
    action: str,
    payload: Optional[AppointmentWorkflowCaseActionRequest] = Body(default=None),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentWorkflowCaseDetailResponse:
    """Execute a 1-tap operator action (cancel_booking, dismiss, keep_slot, approve_reschedule, accept_slot)."""
    provider_id = _scoped_provider_id(current_user)
    try:
        await execute_user_case_action(
            db,
            tenant_id=tenant.id,
            case_id=case_id,
            action=action,
            actor_user_id=current_user.id,
            provider_id=provider_id,
            slot_index=payload.slot_index if payload else None,
            new_start=payload.new_start if payload else None,
            new_end=payload.new_end if payload else None,
        )
        db.commit()
        detail = get_workflow_case_detail(
            db, tenant_id=tenant.id, case_id=case_id, provider_id=provider_id
        )
    except AppointmentWorkflowNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from None
    except AppointmentWorkflowValidationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from None
    except AppointmentWorkflowConflictError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from None
    return AppointmentWorkflowCaseDetailResponse(**detail)


@router.post("/{case_id}/eta", response_model=AppointmentWorkflowCaseDetailResponse)
def record_eta(
    case_id: DatabaseId,
    payload: AppointmentWorkflowEtaRequest,
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentWorkflowCaseDetailResponse:
    """Record a staff-entered client ETA (in minutes from now)."""
    provider_id = _scoped_provider_id(current_user)
    try:
        record_staff_eta(
            db,
            tenant_id=tenant.id,
            case_id=case_id,
            eta_minutes=payload.eta_minutes,
            actor_user_id=current_user.id,
            provider_id=provider_id,
        )
        db.commit()
        detail = get_workflow_case_detail(
            db, tenant_id=tenant.id, case_id=case_id, provider_id=provider_id
        )
    except AppointmentWorkflowNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from None
    except AppointmentWorkflowConflictError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from None
    return AppointmentWorkflowCaseDetailResponse(**detail)


@router.post("/{case_id}/nudge", response_model=AppointmentWorkflowCaseDetailResponse)
def nudge_client(
    case_id: DatabaseId,
    payload: AppointmentWorkflowNudgeRequest,
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentWorkflowCaseDetailResponse:
    """Send an explicit operational check-in nudge SMS (fails closed on block/opt-out/error)."""
    provider_id = _scoped_provider_id(current_user)
    try:
        send_manual_nudge(
            db,
            tenant_id=tenant.id,
            case_id=case_id,
            actor_user_id=current_user.id,
            message=payload.message,
            provider_id=provider_id,
        )
        db.commit()
        detail = get_workflow_case_detail(
            db, tenant_id=tenant.id, case_id=case_id, provider_id=provider_id
        )
    except AppointmentWorkflowNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from None
    except AppointmentWorkflowDeliveryError as exc:
        # Persist the fail-closed audit event and escalation before returning 409
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from None
    except AppointmentWorkflowConflictError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from None
    return AppointmentWorkflowCaseDetailResponse(**detail)


@router.post("/{case_id}/reschedule", response_model=AppointmentWorkflowCaseDetailResponse)
def reschedule_case_booking(
    case_id: DatabaseId,
    payload: AppointmentWorkflowRescheduleRequest,
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentWorkflowCaseDetailResponse:
    """Atomically reschedule the case's booking while preserving CONFIRMED status."""
    provider_id = _scoped_provider_id(current_user)
    try:
        existing = get_workflow_case_detail(
            db, tenant_id=tenant.id, case_id=case_id, provider_id=provider_id
        )
        reschedule_booking_atomically(
            db,
            tenant_id=tenant.id,
            booking_id=existing["booking_id"],
            new_start=payload.new_start,
            new_end=payload.new_end,
            actor_user_id=current_user.id,
            notify_client=payload.notify_client,
            provider_id=provider_id,
        )
        db.commit()
        detail = get_workflow_case_detail(
            db, tenant_id=tenant.id, case_id=case_id, provider_id=provider_id
        )
    except AppointmentWorkflowNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from None
    except AppointmentWorkflowValidationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from None
    except AppointmentWorkflowConflictError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from None
    return AppointmentWorkflowCaseDetailResponse(**detail)


@router.post("/{case_id}/resolve", response_model=AppointmentWorkflowCaseDetailResponse)
def resolve_case(
    case_id: DatabaseId,
    payload: AppointmentWorkflowResolveRequest,
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentWorkflowCaseDetailResponse:
    """Resolve a workflow case and optionally mark the booking as NO_SHOW."""
    provider_id = _scoped_provider_id(current_user)
    try:
        resolve_workflow_case(
            db,
            tenant_id=tenant.id,
            case_id=case_id,
            resolution_reason=payload.resolution_reason,
            actor_user_id=current_user.id,
            mark_no_show=payload.mark_no_show,
            provider_id=provider_id,
        )
        db.commit()
        detail = get_workflow_case_detail(
            db, tenant_id=tenant.id, case_id=case_id, provider_id=provider_id
        )
    except AppointmentWorkflowNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from None
    except AppointmentWorkflowConflictError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=str(exc)
        ) from None
    return AppointmentWorkflowCaseDetailResponse(**detail)


@router.post("/{case_id}/pause", response_model=AppointmentWorkflowCaseDetailResponse)
def pause_case(
    case_id: DatabaseId,
    payload: AppointmentWorkflowPauseRequest,
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(_STAFF_OR_PROVIDER_DEP),
    db: Session = Depends(get_db),
) -> AppointmentWorkflowCaseDetailResponse:
    """Pause or resume automated monitoring for a workflow case."""
    provider_id = _scoped_provider_id(current_user)
    try:
        set_workflow_pause(
            db,
            tenant_id=tenant.id,
            case_id=case_id,
            paused=payload.paused,
            actor_user_id=current_user.id,
            provider_id=provider_id,
        )
        db.commit()
        detail = get_workflow_case_detail(
            db, tenant_id=tenant.id, case_id=case_id, provider_id=provider_id
        )
    except AppointmentWorkflowNotFoundError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)
        ) from None
    return AppointmentWorkflowCaseDetailResponse(**detail)
