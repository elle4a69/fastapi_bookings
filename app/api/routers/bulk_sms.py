"""Admin API router for Native Bulk SMS Campaigns and Per-Account SMS Opt-Outs."""

from __future__ import annotations

import csv
from datetime import datetime
import io
from typing import Any, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from ..deps import DatabaseId, get_current_admin, get_current_tenant, get_db
from ...models.bulk_sms import SmsOptOut
from ...models.client import Client
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.bulk_sms import (
    BulkAudiencePreviewItem,
    BulkSmsCampaignCreate,
    BulkSmsCampaignDetailResponse,
    BulkSmsCampaignResponse,
    SmsOptOutCreate,
    SmsOptOutResponse,
)
from ...services.sms.transports.base import normalize_sms_destination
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


_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_CSV_FORMULA_STRIPPED_PREFIXES = ("=", "+", "-", "@")
_CSV_EXPORT_MAX_ROWS = 10000


def _escape_csv_cell(value: Any) -> str:
    """Neutralize spreadsheet formula injection including leading-whitespace prefixes."""
    if value is None:
        return ""
    text = str(value)
    if not text:
        return ""
    if text[0] in _CSV_FORMULA_PREFIXES or text.lstrip(" \t\r\n").startswith(
        _CSV_FORMULA_STRIPPED_PREFIXES
    ):
        return f"'{text}"
    return text


@router.get("/audience-preview", response_model=List[BulkAudiencePreviewItem])
def preview_historical_audience(
    sms_account_id: Optional[int] = Query(None),
    date_from: Optional[datetime] = Query(None),
    date_to: Optional[datetime] = Query(None),
    keyword: Optional[str] = Query(None),
    exclude_opted_out: bool = Query(True),
    limit: int = Query(500, ge=1, le=5000),
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> List[BulkAudiencePreviewItem]:
    """Preview deduplicated historical SMS contacts matching account/date/keyword filters."""
    query = (
        db.query(SmsMessage, SmsConversation, Client)
        .join(SmsConversation, SmsMessage.conversation_id == SmsConversation.id)
        .outerjoin(
            Client,
            (Client.id == SmsConversation.client_id)
            & (Client.tenant_id == tenant.id)
            & (Client.deleted_at.is_(None)),
        )
        .filter(
            SmsMessage.tenant_id == tenant.id,
            SmsConversation.tenant_id == tenant.id,
            SmsConversation.deleted_at.is_(None),
        )
    )

    if sms_account_id is not None:
        query = query.filter(SmsConversation.sms_account_id == sms_account_id)
    if date_from is not None:
        query = query.filter(SmsMessage.occurred_at >= date_from)
    if date_to is not None:
        query = query.filter(SmsMessage.occurred_at <= date_to)
    if keyword and keyword.strip():
        query = query.filter(SmsMessage.body.ilike(f"%{keyword.strip()}%"))

    opted_out_set: set[tuple[int, str]] = set()
    if exclude_opted_out:
        opt_rows = (
            db.query(SmsOptOut.sms_account_id, SmsOptOut.phone_e164)
            .filter(
                SmsOptOut.tenant_id == tenant.id,
                SmsOptOut.opted_out.is_(True),
            )
            .all()
        )
        for acc_id, phone in opt_rows:
            if acc_id is None or not phone:
                continue
            norm = normalize_sms_destination(phone) or phone
            opted_out_set.add((int(acc_id), norm))
            opted_out_set.add((int(acc_id), phone))

    # Bound DB scan proportionally so large histories never exhaust memory
    scan_cap = min(limit * 10, 50000)
    rows = (
        query.order_by(SmsMessage.occurred_at.desc(), SmsMessage.id.desc())
        .limit(scan_cap)
        .all()
    )

    seen_phones: set[str] = set()
    results: List[BulkAudiencePreviewItem] = []
    for msg, conv, client in rows:
        raw_addr = (conv.customer_address or "").strip()
        if not raw_addr:
            continue
        norm_phone = normalize_sms_destination(raw_addr) or raw_addr
        if norm_phone in seen_phones:
            continue

        if exclude_opted_out:
            if bool(conv.is_blocked):
                continue
            if conv.sms_account_id is not None and (
                (int(conv.sms_account_id), norm_phone) in opted_out_set
                or (int(conv.sms_account_id), raw_addr) in opted_out_set
            ):
                continue
            if client is not None and (
                bool(getattr(client, "opted_out", False))
                or not bool(getattr(client, "sms_consent", True))
            ):
                continue

        seen_phones.add(norm_phone)
        snippet = (msg.body or "").strip()
        if len(snippet) > 140:
            snippet = snippet[:137] + "..."
        results.append(
            BulkAudiencePreviewItem(
                phone_e164=norm_phone,
                client_id=client.id if client is not None else None,
                name=client.name if client is not None else None,
                last_message_at=msg.occurred_at,
                sample_snippet=snippet or None,
                sms_account_id=conv.sms_account_id,
            )
        )
        if len(results) >= limit:
            break

    return results


@router.get("/messages/export.csv")
def export_messages_csv(
    sms_account_id: Optional[int] = Query(None),
    date_from: Optional[datetime] = Query(None),
    date_to: Optional[datetime] = Query(None),
    keyword: Optional[str] = Query(None),
    direction: Optional[str] = Query(None),
    limit: int = Query(_CSV_EXPORT_MAX_ROWS, ge=1, le=_CSV_EXPORT_MAX_ROWS),
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Export filtered tenant-scoped SMS messages as a formula-safe UTF-8 CSV."""
    query = (
        db.query(SmsMessage, SmsConversation, Client)
        .join(SmsConversation, SmsMessage.conversation_id == SmsConversation.id)
        .outerjoin(
            Client,
            (Client.id == SmsConversation.client_id)
            & (Client.tenant_id == tenant.id)
            & (Client.deleted_at.is_(None)),
        )
        .filter(
            SmsMessage.tenant_id == tenant.id,
            SmsConversation.tenant_id == tenant.id,
            SmsConversation.deleted_at.is_(None),
        )
    )

    if sms_account_id is not None:
        query = query.filter(SmsConversation.sms_account_id == sms_account_id)
    if date_from is not None:
        query = query.filter(SmsMessage.occurred_at >= date_from)
    if date_to is not None:
        query = query.filter(SmsMessage.occurred_at <= date_to)
    if keyword and keyword.strip():
        query = query.filter(SmsMessage.body.ilike(f"%{keyword.strip()}%"))
    if direction and direction.strip():
        query = query.filter(SmsMessage.direction == direction.strip())

    rows = (
        query.order_by(SmsMessage.occurred_at.desc(), SmsMessage.id.desc())
        .limit(limit)
        .all()
    )

    def _csv_stream():
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "occurred_at",
                "direction",
                "customer_address",
                "client_name",
                "status",
                "body",
            ]
        )
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate(0)

        for msg, conv, client in rows:
            occurred_str = msg.occurred_at.isoformat() if msg.occurred_at else ""
            writer.writerow(
                [
                    _escape_csv_cell(occurred_str),
                    _escape_csv_cell(msg.direction or ""),
                    _escape_csv_cell(conv.customer_address or ""),
                    _escape_csv_cell(client.name if client is not None else ""),
                    _escape_csv_cell(msg.status or ""),
                    _escape_csv_cell(msg.body or ""),
                ]
            )
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate(0)

    return StreamingResponse(
        _csv_stream(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": 'attachment; filename="sms_messages_export.csv"',
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )
