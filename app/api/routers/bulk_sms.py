"""Admin API router for Native Bulk SMS Campaigns and Per-Account SMS Opt-Outs."""

from __future__ import annotations

from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from ..deps import DatabaseId, get_current_admin, get_current_tenant, get_db
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.bulk_sms import (
    BulkSmsCampaignCreate,
    BulkSmsCampaignDetailResponse,
    BulkSmsCampaignResponse,
    SmsOptOutCreate,
    SmsOptOutResponse,
)
from ...services.sms.bulk_campaign_service import (
    BulkSmsConflictError,
    BulkSmsNotFoundError,
    BulkSmsValidationError,
    cancel_campaign,
    clear_opt_out,
    create_campaign,
    create_manual_opt_out,
    get_campaign,
    list_campaigns,
    list_opt_outs,
    pause_campaign,
    retry_failed_campaign,
    start_campaign,
)

router = APIRouter(tags=["bulk-sms"])


@router.get("/campaigns", response_model=List[BulkSmsCampaignResponse])
def list_bulk_campaigns(
    status_filter: Optional[str] = Query(None, alias="status"),
    sms_account_id: Optional[int] = Query(None),
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> List[BulkSmsCampaignResponse]:
    campaigns = list_campaigns(
        db,
        tenant_id=tenant.id,
        status_filter=status_filter,
        sms_account_id=sms_account_id,
    )
    return [BulkSmsCampaignResponse.model_validate(c) for c in campaigns]


@router.post(
    "/campaigns",
    response_model=BulkSmsCampaignDetailResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_bulk_campaign(
    payload: BulkSmsCampaignCreate,
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> BulkSmsCampaignDetailResponse:
    try:
        campaign = create_campaign(
            db=db,
            tenant_id=tenant.id,
            created_by_id=admin.id,
            payload=payload,
        )
    except BulkSmsNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except BulkSmsValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from None
    return BulkSmsCampaignDetailResponse.model_validate(campaign)


@router.get("/campaigns/{campaign_id}", response_model=BulkSmsCampaignDetailResponse)
def get_bulk_campaign_detail(
    campaign_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> BulkSmsCampaignDetailResponse:
    try:
        campaign = get_campaign(db, tenant_id=tenant.id, campaign_id=campaign_id)
    except BulkSmsNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    return BulkSmsCampaignDetailResponse.model_validate(campaign)


@router.post("/campaigns/{campaign_id}/start", response_model=BulkSmsCampaignResponse)
def start_bulk_campaign(
    campaign_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> BulkSmsCampaignResponse:
    try:
        campaign = start_campaign(db, tenant_id=tenant.id, campaign_id=campaign_id)
    except BulkSmsNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except BulkSmsConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return BulkSmsCampaignResponse.model_validate(campaign)


@router.post("/campaigns/{campaign_id}/pause", response_model=BulkSmsCampaignResponse)
def pause_bulk_campaign(
    campaign_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> BulkSmsCampaignResponse:
    try:
        campaign = pause_campaign(db, tenant_id=tenant.id, campaign_id=campaign_id)
    except BulkSmsNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except BulkSmsConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return BulkSmsCampaignResponse.model_validate(campaign)


@router.post("/campaigns/{campaign_id}/cancel", response_model=BulkSmsCampaignResponse)
def cancel_bulk_campaign(
    campaign_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> BulkSmsCampaignResponse:
    try:
        campaign = cancel_campaign(db, tenant_id=tenant.id, campaign_id=campaign_id)
    except BulkSmsNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except BulkSmsConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return BulkSmsCampaignResponse.model_validate(campaign)


@router.post(
    "/campaigns/{campaign_id}/retry-failed", response_model=BulkSmsCampaignResponse
)
def retry_failed_bulk_campaign(
    campaign_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> BulkSmsCampaignResponse:
    try:
        campaign = retry_failed_campaign(
            db, tenant_id=tenant.id, campaign_id=campaign_id
        )
    except BulkSmsNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except BulkSmsConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from None
    return BulkSmsCampaignResponse.model_validate(campaign)


@router.get("/opt-outs", response_model=List[SmsOptOutResponse])
def list_sms_opt_outs(
    sms_account_id: Optional[int] = Query(None),
    only_active: bool = Query(True),
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> List[SmsOptOutResponse]:
    rows = list_opt_outs(
        db,
        tenant_id=tenant.id,
        sms_account_id=sms_account_id,
        only_active=only_active,
    )
    return [SmsOptOutResponse.model_validate(r) for r in rows]


@router.post(
    "/opt-outs",
    response_model=SmsOptOutResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_sms_opt_out(
    payload: SmsOptOutCreate,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> SmsOptOutResponse:
    try:
        row = create_manual_opt_out(
            db=db,
            tenant_id=tenant.id,
            sms_account_id=payload.sms_account_id,
            phone=payload.phone,
        )
    except BulkSmsNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    except BulkSmsValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from None
    return SmsOptOutResponse.model_validate(row)


@router.delete("/opt-outs/{opt_out_id}", response_model=SmsOptOutResponse)
def delete_sms_opt_out(
    opt_out_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> SmsOptOutResponse:
    try:
        row = clear_opt_out(db=db, tenant_id=tenant.id, opt_out_id=opt_out_id)
    except BulkSmsNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from None
    return SmsOptOutResponse.model_validate(row)
