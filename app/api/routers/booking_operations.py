"""Admin REST API for Versioned Booking Operations Policy & Multi-Booking Disruption Engine."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from ..deps import DatabaseId, get_current_tenant, get_db, require_role
from ...models.disruption import (
    ClientCommitment,
    DisruptionCase,
    DisruptionParticipant,
    DisruptionPlan,
)
from ...models.provider import Provider
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.booking_operations import (
    CandidatePlanPreviewResponse,
    ClientCommitmentListResponse,
    ClientCommitmentResponse,
    CommitmentRespondRequest,
    DisruptionCaseActionRequest,
    DisruptionCaseDetailResponse,
    DisruptionCaseListResponse,
    DisruptionCaseSummaryResponse,
    DisruptionNegotiateRequest,
    DisruptionPreviewRequest,
    DisruptionPreviewResponse,
    LifecycleCorrectionCreateRequest,
    LifecycleCorrectionResponse,
    OperationsPolicyResponse,
    OperationsPolicyUpdateRequest,
    ProjectedAppointmentPreviewResponse,
    ScheduledActionCreateRequest,
    ScheduledActionListResponse,
    ScheduledActionResponse,
)
from ...services.booking.disruption_engine import (
    DisruptionAuthorityError,
    DisruptionConflictError,
    DisruptionError,
    DisruptionNotFoundError,
    DisruptionValidationError,
    close_disruption_case,
    commit_disruption_plan,
    detect_or_update_disruption,
    escalate_disruption_case,
    pause_disruption_case,
    preview_disruption_impact,
    resume_disruption_case,
)
from ...services.booking.negotiation_service import (
    record_client_negotiation_response,
    request_downstream_eta_or_pushback,
)
from ...services.booking.operations_policy_service import (
    PolicyNotFoundError,
    PolicyValidationError,
    get_effective_policy,
    upsert_policy,
)
from ...services.booking.lifecycle_correction_service import record_lifecycle_correction
from ...services.booking.scheduled_action_service import (
    cancel_scheduled_action,
    create_scheduled_action,
    list_scheduled_actions,
)

router = APIRouter(
    prefix="/api/admin/booking-operations",
    tags=["booking-operations"],
)


def _assert_user_tenant(current_user: User, tenant: Tenant) -> None:
    if (
        not getattr(current_user, "is_platform_owner", False)
        and getattr(current_user, "tenant_id", None) != tenant.id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User does not belong to the active tenant.",
        )


def _map_disruption_error(exc: DisruptionError) -> HTTPException:
    if isinstance(exc, DisruptionNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, DisruptionAuthorityError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, DisruptionConflictError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, DisruptionValidationError):
        return HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get(
    "/policy",
    response_model=OperationsPolicyResponse,
    summary="Get effective booking operations policy",
)
def get_booking_operations_policy(
    provider_id: Optional[int] = Query(None, ge=1),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> OperationsPolicyResponse:
    _assert_user_tenant(current_user, tenant)
    if provider_id is not None:
        provider = (
            db.query(Provider)
            .filter(
                Provider.id == provider_id,
                Provider.tenant_id == tenant.id,
                Provider.deleted_at.is_(None),
            )
            .first()
        )
        if provider is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Provider not found for tenant.",
            )

    effective = get_effective_policy(
        db,
        tenant_id=tenant.id,
        provider_id=provider_id,
    )
    return OperationsPolicyResponse(**effective.to_dict())


@router.put(
    "/policy",
    response_model=OperationsPolicyResponse,
    summary="Create or update tenant or provider booking operations policy",
)
def put_booking_operations_policy(
    payload: OperationsPolicyUpdateRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> OperationsPolicyResponse:
    _assert_user_tenant(current_user, tenant)
    raw = payload.model_dump(exclude_unset=True)
    provider_id = raw.pop("provider_id", None)

    try:
        upsert_policy(
            db,
            tenant_id=tenant.id,
            provider_id=provider_id,
            updates=raw,
            actor_user_id=current_user.id,
        )
        db.commit()
    except PolicyNotFoundError as exc:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except PolicyValidationError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        )

    effective = get_effective_policy(
        db,
        tenant_id=tenant.id,
        provider_id=provider_id,
    )
    return OperationsPolicyResponse(**effective.to_dict())


@router.get(
    "/disruptions",
    response_model=DisruptionCaseListResponse,
    summary="List disruption cases for the active tenant",
)
def list_disruption_cases(
    state: Optional[str] = Query(None),
    provider_id: Optional[int] = Query(None, ge=1),
    target_local_date: Optional[date] = Query(None),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> DisruptionCaseListResponse:
    _assert_user_tenant(current_user, tenant)
    query = db.query(DisruptionCase).filter(DisruptionCase.tenant_id == tenant.id)
    if state is not None:
        query = query.filter(DisruptionCase.state == state)
    if provider_id is not None:
        query = query.filter(DisruptionCase.provider_id == provider_id)
    if target_local_date is not None:
        query = query.filter(DisruptionCase.target_local_date == target_local_date)

    total = query.count()
    items = (
        query.order_by(DisruptionCase.created_at.desc(), DisruptionCase.id.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return DisruptionCaseListResponse(
        items=[DisruptionCaseSummaryResponse.model_validate(item) for item in items],
        total=total,
    )


@router.post(
    "/disruptions/preview",
    response_model=DisruptionPreviewResponse,
    summary="Preview disruption impact without mutating database state",
)
def preview_disruption_case(
    payload: DisruptionPreviewRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> DisruptionPreviewResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        result = preview_disruption_impact(
            db,
            tenant_id=tenant.id,
            provider_id=payload.provider_id,
            target_local_date=payload.target_local_date,
            trigger_booking_id=payload.trigger_booking_id,
            simulated_delay_minutes=payload.simulated_delay_minutes,
        )
    except DisruptionError as exc:
        raise _map_disruption_error(exc)

    return DisruptionPreviewResponse(
        provider_id=result["provider_id"],
        target_local_date=result["target_local_date"],
        policy_version=result["policy_version"],
        autonomy_level=result["autonomy_level"],
        is_working_day=result["is_working_day"],
        shift_start=result["shift_start"],
        shift_end=result["shift_end"],
        total_predicted_wait_minutes=result["total_predicted_wait_minutes"],
        disrupted_booking_ids=result["disrupted_booking_ids"],
        appointments=[
            ProjectedAppointmentPreviewResponse(
                booking_id=a.booking_id,
                client_start=a.client_start,
                client_end=a.client_end,
                service_mode=a.service_mode,
                ignore_buffers=a.ignore_buffers,
                pre_buffer_minutes=a.pre_buffer_minutes,
                post_buffer_minutes=a.post_buffer_minutes,
                inbound_travel_minutes=a.inbound_travel_minutes,
                onward_travel_minutes=a.onward_travel_minutes,
                forecast_arrival=a.forecast_arrival,
                forecast_start=a.forecast_start,
                forecast_end=a.forecast_end,
                predicted_wait_minutes=a.predicted_wait_minutes,
                overlaps_previous=a.overlaps_previous,
                overlaps_shift=a.overlaps_shift,
            )
            for a in result["appointments"]
        ],
        candidate_plans=[
            CandidatePlanPreviewResponse(
                plan_key=c.plan_key,
                feasible=c.feasible,
                hard_constraint_violations=c.hard_constraint_violations,
                score_tuple=c.score_tuple,
                rationale=c.rationale,
                steps=c.steps,
            )
            for c in result["candidate_plans"]
        ],
    )


@router.get(
    "/disruptions/{case_id}",
    response_model=DisruptionCaseDetailResponse,
    summary="Get disruption case detail including participants and plans",
)
def get_disruption_case(
    case_id: DatabaseId,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> DisruptionCaseDetailResponse:
    _assert_user_tenant(current_user, tenant)
    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant.id)
        .first()
    )
    if case is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Disruption case not found.",
        )
    return DisruptionCaseDetailResponse.model_validate(case)


@router.post(
    "/disruptions/{case_id}/actions",
    response_model=DisruptionCaseDetailResponse,
    summary="Execute an operator action on a disruption case",
)
def perform_disruption_case_action(
    case_id: DatabaseId,
    payload: DisruptionCaseActionRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> DisruptionCaseDetailResponse:
    _assert_user_tenant(current_user, tenant)
    case = (
        db.query(DisruptionCase)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant.id)
        .first()
    )
    if case is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Disruption case not found.",
        )

    now_utc = datetime.now(timezone.utc)
    try:
        if payload.consent_updates:
            parts_by_booking = {
                p.booking_id: p
                for p in (
                    db.query(DisruptionParticipant)
                    .filter(DisruptionParticipant.case_id == case.id)
                    .all()
                )
            }
            for cu in payload.consent_updates:
                part = parts_by_booking.get(cu.booking_id)
                if part is None:
                    raise DisruptionNotFoundError(
                        f"Participant booking {cu.booking_id} not found in case."
                    )
                part.consent_status = cu.consent_status
                part.consent_recorded_at = now_utc
                part.consent_evidence_ref = cu.consent_evidence_ref
            db.flush()

            # Refresh plan feasibility if consent was the only remaining blocker
            if payload.expected_plan_version is not None or payload.plan_id is not None:
                plan_q = db.query(DisruptionPlan).filter(DisruptionPlan.case_id == case.id)
                if payload.plan_id is not None:
                    plan_q = plan_q.filter(DisruptionPlan.id == payload.plan_id)
                else:
                    plan_q = plan_q.filter(
                        DisruptionPlan.plan_version == payload.expected_plan_version
                    )
                target_plan = plan_q.first()
                if target_plan is not None and not target_plan.feasible:
                    remaining_violations = [
                        v
                        for v in (target_plan.hard_constraint_violations_json or [])
                        if v != "MISSING_CLIENT_CONSENT"
                    ]
                    if not remaining_violations:
                        step_ids = [
                            int(s["booking_id"]) for s in (target_plan.steps_json or [])
                        ]
                        if all(
                            parts_by_booking.get(bid) is not None
                            and parts_by_booking[bid].consent_status == "granted"
                            for bid in step_ids
                        ):
                            target_plan.hard_constraint_violations_json = []
                            target_plan.feasible = True
                            db.flush()

        if payload.action == "approve":
            if payload.expected_plan_version is None:
                raise DisruptionValidationError(
                    "expected_plan_version is required for 'approve' action."
                )
            case = commit_disruption_plan(
                db,
                tenant_id=tenant.id,
                case_id=case.id,
                expected_plan_version=payload.expected_plan_version,
                plan_id=payload.plan_id,
                actor_user_id=current_user.id,
                is_autonomous=False,
            )
        elif payload.action == "reject":
            plan_q = db.query(DisruptionPlan).filter(DisruptionPlan.case_id == case.id)
            if payload.plan_id is not None:
                plan_q = plan_q.filter(DisruptionPlan.id == payload.plan_id)
            elif payload.expected_plan_version is not None:
                plan_q = plan_q.filter(
                    DisruptionPlan.plan_version == payload.expected_plan_version
                )
            else:
                plan_q = plan_q.filter(DisruptionPlan.status.in_(["selected", "candidate"]))
            target_plan = plan_q.order_by(DisruptionPlan.plan_version.desc()).first()
            if target_plan is None:
                raise DisruptionNotFoundError("Target disruption plan not found.")
            target_plan.status = "rejected"
            case.updated_at = now_utc
            db.flush()
        elif payload.action == "replan":
            refreshed = detect_or_update_disruption(
                db,
                tenant_id=tenant.id,
                provider_id=case.provider_id,
                target_local_date=case.target_local_date,
                trigger_source="operator_replan",
                correlation_id=case.correlation_id,
            )
            if refreshed is not None:
                case = refreshed
        elif payload.action == "pause":
            case = pause_disruption_case(
                db,
                tenant_id=tenant.id,
                case_id=case.id,
                actor_user_id=current_user.id,
            )
        elif payload.action == "resume":
            case = resume_disruption_case(
                db,
                tenant_id=tenant.id,
                case_id=case.id,
            )
        elif payload.action == "escalate":
            case = escalate_disruption_case(
                db,
                tenant_id=tenant.id,
                case_id=case.id,
                reason=payload.reason,
            )
        elif payload.action == "close":
            case = close_disruption_case(
                db,
                tenant_id=tenant.id,
                case_id=case.id,
                reason=payload.reason,
            )

        db.commit()
        db.refresh(case)
        return DisruptionCaseDetailResponse.model_validate(case)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.post(
    "/bookings/{booking_id}/lifecycle-corrections",
    response_model=LifecycleCorrectionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record or correct a booking lifecycle timestamp",
)
def post_booking_lifecycle_correction(
    booking_id: DatabaseId,
    payload: LifecycleCorrectionCreateRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> LifecycleCorrectionResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        correction = record_lifecycle_correction(
            db,
            tenant_id=tenant.id,
            booking_id=booking_id,
            field_name=payload.field_name,
            corrected_value=payload.corrected_value,
            reason=payload.reason,
            idempotency_key=payload.idempotency_key,
            effective_at=payload.effective_at,
            actor_user_id=current_user.id,
            expected_version=payload.expected_version,
        )
        db.commit()
        db.refresh(correction)
        return LifecycleCorrectionResponse.model_validate(correction)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.get(
    "/scheduled-actions",
    response_model=ScheduledActionListResponse,
    summary="List durable operator scheduled actions for the active tenant",
)
def get_scheduled_actions(
    status_filter: Optional[str] = Query(None, alias="status"),
    booking_id: Optional[int] = Query(None, ge=1),
    disruption_case_id: Optional[int] = Query(None, ge=1),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ScheduledActionListResponse:
    _assert_user_tenant(current_user, tenant)
    items, total = list_scheduled_actions(
        db,
        tenant_id=tenant.id,
        status=status_filter,
        booking_id=booking_id,
        disruption_case_id=disruption_case_id,
        limit=limit,
        offset=offset,
    )
    return ScheduledActionListResponse(
        items=[ScheduledActionResponse.model_validate(item) for item in items],
        total=total,
    )


@router.post(
    "/scheduled-actions",
    response_model=ScheduledActionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a durable operator scheduled action",
)
def post_scheduled_action(
    payload: ScheduledActionCreateRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ScheduledActionResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        action = create_scheduled_action(
            db,
            tenant_id=tenant.id,
            action_type=payload.action_type,
            due_at=payload.due_at,
            idempotency_key=payload.idempotency_key,
            provider_id=payload.provider_id,
            booking_id=payload.booking_id,
            disruption_case_id=payload.disruption_case_id,
            expires_at=payload.expires_at,
            preconditions=payload.preconditions.model_dump(),
            payload=payload.payload,
            expected_booking_version=payload.expected_booking_version,
            created_by_user_id=current_user.id,
            actor_role=current_user.role,
        )
        db.commit()
        db.refresh(action)
        return ScheduledActionResponse.model_validate(action)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.delete(
    "/scheduled-actions/{action_id}",
    response_model=ScheduledActionResponse,
    summary="Cancel a pending durable operator scheduled action",
)
def delete_scheduled_action(
    action_id: DatabaseId,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ScheduledActionResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        action = cancel_scheduled_action(
            db,
            tenant_id=tenant.id,
            action_id=action_id,
            actor_user_id=current_user.id,
        )
        db.commit()
        db.refresh(action)
        return ScheduledActionResponse.model_validate(action)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.get(
    "/disruptions/{case_id}/commitments",
    response_model=ClientCommitmentListResponse,
    summary="List client negotiation commitments for a disruption case",
)
def list_disruption_commitments(
    case_id: DatabaseId,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ClientCommitmentListResponse:
    _assert_user_tenant(current_user, tenant)
    case = (
        db.query(DisruptionCase.id)
        .filter(DisruptionCase.id == case_id, DisruptionCase.tenant_id == tenant.id)
        .first()
    )
    if case is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Disruption case not found.",
        )

    items = (
        db.query(ClientCommitment)
        .filter(
            ClientCommitment.disruption_case_id == case_id,
            ClientCommitment.tenant_id == tenant.id,
        )
        .order_by(ClientCommitment.recorded_at.desc(), ClientCommitment.id.desc())
        .all()
    )
    return ClientCommitmentListResponse(
        items=[ClientCommitmentResponse.model_validate(item) for item in items],
        total=len(items),
    )


@router.post(
    "/disruptions/{case_id}/negotiate",
    response_model=ClientCommitmentResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Dispatch a downstream ETA request or pushback offer for a disruption case",
)
def trigger_disruption_negotiation(
    case_id: DatabaseId,
    payload: DisruptionNegotiateRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ClientCommitmentResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        commitment = request_downstream_eta_or_pushback(
            db,
            tenant_id=tenant.id,
            case_id=case_id,
            booking_id=payload.booking_id,
            negotiation_type=payload.negotiation_type,
            proposed_start=payload.proposed_start,
            proposed_end=payload.proposed_end,
            plan_version=payload.plan_version,
            expires_at=payload.expires_at,
            operator_triggered=True,
            actor_user_id=current_user.id,
        )
        db.commit()
        db.refresh(commitment)
        return ClientCommitmentResponse.model_validate(commitment)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.post(
    "/bookings/{booking_id}/lifecycle-corrections",
    response_model=LifecycleCorrectionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record or correct a booking lifecycle timestamp",
)
def post_booking_lifecycle_correction(
    booking_id: DatabaseId,
    payload: LifecycleCorrectionCreateRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> LifecycleCorrectionResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        correction = record_lifecycle_correction(
            db,
            tenant_id=tenant.id,
            booking_id=booking_id,
            field_name=payload.field_name,
            corrected_value=payload.corrected_value,
            reason=payload.reason,
            idempotency_key=payload.idempotency_key,
            effective_at=payload.effective_at,
            actor_user_id=current_user.id,
            expected_version=payload.expected_version,
        )
        db.commit()
        db.refresh(correction)
        return LifecycleCorrectionResponse.model_validate(correction)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.get(
    "/scheduled-actions",
    response_model=ScheduledActionListResponse,
    summary="List durable operator scheduled actions for the active tenant",
)
def get_scheduled_actions(
    status_filter: Optional[str] = Query(None, alias="status"),
    booking_id: Optional[int] = Query(None, ge=1),
    disruption_case_id: Optional[int] = Query(None, ge=1),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ScheduledActionListResponse:
    _assert_user_tenant(current_user, tenant)
    items, total = list_scheduled_actions(
        db,
        tenant_id=tenant.id,
        status=status_filter,
        booking_id=booking_id,
        disruption_case_id=disruption_case_id,
        limit=limit,
        offset=offset,
    )
    return ScheduledActionListResponse(
        items=[ScheduledActionResponse.model_validate(item) for item in items],
        total=total,
    )


@router.post(
    "/scheduled-actions",
    response_model=ScheduledActionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a durable operator scheduled action",
)
def post_scheduled_action(
    payload: ScheduledActionCreateRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ScheduledActionResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        action = create_scheduled_action(
            db,
            tenant_id=tenant.id,
            action_type=payload.action_type,
            due_at=payload.due_at,
            idempotency_key=payload.idempotency_key,
            provider_id=payload.provider_id,
            booking_id=payload.booking_id,
            disruption_case_id=payload.disruption_case_id,
            expires_at=payload.expires_at,
            preconditions=payload.preconditions.model_dump(),
            payload=payload.payload,
            expected_booking_version=payload.expected_booking_version,
            created_by_user_id=current_user.id,
            actor_role=current_user.role,
        )
        db.commit()
        db.refresh(action)
        return ScheduledActionResponse.model_validate(action)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.delete(
    "/scheduled-actions/{action_id}",
    response_model=ScheduledActionResponse,
    summary="Cancel a pending durable operator scheduled action",
)
def delete_scheduled_action(
    action_id: DatabaseId,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ScheduledActionResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        action = cancel_scheduled_action(
            db,
            tenant_id=tenant.id,
            action_id=action_id,
            actor_user_id=current_user.id,
        )
        db.commit()
        db.refresh(action)
        return ScheduledActionResponse.model_validate(action)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.post(
    "/disruptions/{case_id}/commitments/{commitment_id}/respond",
    response_model=ClientCommitmentResponse,
    summary="Record a client negotiation response for a commitment",
)
def respond_to_disruption_commitment(
    case_id: DatabaseId,
    commitment_id: DatabaseId,
    payload: CommitmentRespondRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
):
    _assert_user_tenant(current_user, tenant)
    try:
        result = record_client_negotiation_response(
            db,
            tenant_id=tenant.id,
            case_id=case_id,
            commitment_id=commitment_id,
            outcome=payload.outcome,
            eta_minutes=payload.eta_minutes,
            reported_eta_at=payload.reported_eta_at,
            source_channel=payload.source_channel,
            source_message_id=payload.source_message_id,
            evidence_ref=payload.evidence_ref,
        )
        db.commit()
        db.refresh(result.commitment)
        if result.outcome == "stale_superseded":
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={
                    "detail": result.detail,
                    "outcome": result.outcome,
                    "commitment": ClientCommitmentResponse.model_validate(
                        result.commitment
                    ).model_dump(mode="json"),
                },
            )
        return ClientCommitmentResponse.model_validate(result.commitment)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.post(
    "/bookings/{booking_id}/lifecycle-corrections",
    response_model=LifecycleCorrectionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Record or correct a booking lifecycle timestamp",
)
def post_booking_lifecycle_correction(
    booking_id: DatabaseId,
    payload: LifecycleCorrectionCreateRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> LifecycleCorrectionResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        correction = record_lifecycle_correction(
            db,
            tenant_id=tenant.id,
            booking_id=booking_id,
            field_name=payload.field_name,
            corrected_value=payload.corrected_value,
            reason=payload.reason,
            idempotency_key=payload.idempotency_key,
            effective_at=payload.effective_at,
            actor_user_id=current_user.id,
            expected_version=payload.expected_version,
        )
        db.commit()
        db.refresh(correction)
        return LifecycleCorrectionResponse.model_validate(correction)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.get(
    "/scheduled-actions",
    response_model=ScheduledActionListResponse,
    summary="List durable operator scheduled actions for the active tenant",
)
def get_scheduled_actions(
    status_filter: Optional[str] = Query(None, alias="status"),
    booking_id: Optional[int] = Query(None, ge=1),
    disruption_case_id: Optional[int] = Query(None, ge=1),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ScheduledActionListResponse:
    _assert_user_tenant(current_user, tenant)
    items, total = list_scheduled_actions(
        db,
        tenant_id=tenant.id,
        status=status_filter,
        booking_id=booking_id,
        disruption_case_id=disruption_case_id,
        limit=limit,
        offset=offset,
    )
    return ScheduledActionListResponse(
        items=[ScheduledActionResponse.model_validate(item) for item in items],
        total=total,
    )


@router.post(
    "/scheduled-actions",
    response_model=ScheduledActionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a durable operator scheduled action",
)
def post_scheduled_action(
    payload: ScheduledActionCreateRequest,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ScheduledActionResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        action = create_scheduled_action(
            db,
            tenant_id=tenant.id,
            action_type=payload.action_type,
            due_at=payload.due_at,
            idempotency_key=payload.idempotency_key,
            provider_id=payload.provider_id,
            booking_id=payload.booking_id,
            disruption_case_id=payload.disruption_case_id,
            expires_at=payload.expires_at,
            preconditions=payload.preconditions.model_dump(),
            payload=payload.payload,
            expected_booking_version=payload.expected_booking_version,
            created_by_user_id=current_user.id,
            actor_role=current_user.role,
        )
        db.commit()
        db.refresh(action)
        return ScheduledActionResponse.model_validate(action)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)


@router.delete(
    "/scheduled-actions/{action_id}",
    response_model=ScheduledActionResponse,
    summary="Cancel a pending durable operator scheduled action",
)
def delete_scheduled_action(
    action_id: DatabaseId,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(require_role(["owner", "admin", "manager"])),
) -> ScheduledActionResponse:
    _assert_user_tenant(current_user, tenant)
    try:
        action = cancel_scheduled_action(
            db,
            tenant_id=tenant.id,
            action_id=action_id,
            actor_user_id=current_user.id,
        )
        db.commit()
        db.refresh(action)
        return ScheduledActionResponse.model_validate(action)
    except DisruptionError as exc:
        db.rollback()
        raise _map_disruption_error(exc)
