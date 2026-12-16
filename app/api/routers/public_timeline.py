"""Public timeline and schedule endpoints.

Read-only schedule information for the public booking interface.
Combines provider workday records, special-day overrides and the
scheduling service's availability output.
"""

from datetime import date, datetime, time, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..deps import get_db, DatabaseId, get_public_tenant
from ...models.tenant import Tenant
from ...models import (
    Provider as ProviderModel,
    ProviderSpecialDay,
    ProviderWorkDay,
    Service as ServiceModel,
)
from ...schemas.schedule import ProviderSpecialDayOut, ProviderWorkDayOut
from ...services import scheduling_service
from ...services.scheduling_utils import resolve_tenant_timezone

router = APIRouter(prefix="/api/public/timeline", tags=["public-timeline"])


@router.get("/schedule/{provider_id}")
def get_provider_schedule(
    provider_id: DatabaseId,
    db: Session = Depends(get_db),
    current_tenant: Tenant = Depends(get_public_tenant),
) -> dict:
    """Return a provider's weekly workdays and special-day overrides."""
    provider = (
        db.query(ProviderModel)
        .filter(
            ProviderModel.id == provider_id,
            ProviderModel.tenant_id == current_tenant.id,
        )
        .first()
    )
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")
    workdays = (
        db.query(ProviderWorkDay)
        .filter(
            ProviderWorkDay.tenant_id == current_tenant.id,
            or_(ProviderWorkDay.provider_id == provider_id, ProviderWorkDay.provider_id.is_(None)),
        )
        .order_by(ProviderWorkDay.weekday.asc(), ProviderWorkDay.provider_id.desc())
        .all()
    )
    special_days = (
        db.query(ProviderSpecialDay)
        .filter(
            ProviderSpecialDay.tenant_id == current_tenant.id,
            or_(ProviderSpecialDay.provider_id == provider_id, ProviderSpecialDay.provider_id.is_(None)),
        )
        .order_by(ProviderSpecialDay.date.asc(), ProviderSpecialDay.provider_id.desc())
        .all()
    )
    return {
        "ok": True,
        "data": {
            "providerId": provider_id,
            "workdays": [ProviderWorkDayOut.model_validate(item).model_dump(mode="json") for item in workdays],
            "specialDays": [ProviderSpecialDayOut.model_validate(item).model_dump(mode="json") for item in special_days],
        },
    }


@router.get("/slots")
def get_available_slots(
    service_id: DatabaseId,
    provider_id: Optional[int] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    db: Session = Depends(get_db),
    current_tenant: Tenant = Depends(get_public_tenant),
) -> dict:
    """Return available slots for a service over an optional date range."""
    service = (
        db.query(ServiceModel)
        .filter(
            ServiceModel.id == service_id,
            ServiceModel.tenant_id == current_tenant.id,
        )
        .first()
    )
    if not service:
        raise HTTPException(status_code=404, detail="Service not found")
    provider = None
    if provider_id:
        provider = (
            db.query(ProviderModel)
            .filter(
                ProviderModel.id == provider_id,
                ProviderModel.tenant_id == current_tenant.id,
            )
            .first()
        )
        if not provider:
            raise HTTPException(status_code=404, detail="Provider not found")
    tenant_tz = resolve_tenant_timezone(current_tenant)
    now_utc = datetime.now(timezone.utc)
    start = (
        datetime.combine(date_from, time.min, tzinfo=tenant_tz).astimezone(timezone.utc)
        if date_from
        else now_utc
    )
    end = (
        datetime.combine(date_to, time.max, tzinfo=tenant_tz).astimezone(timezone.utc)
        if date_to
        else (start + timedelta(days=7))
    )
    slots = scheduling_service.compute_availability(
        db,
        service=service,
        provider=provider,
        start_time=start,
        end_time=end,
        enforce_min_notice=True,
    )
    return {"ok": True, "data": slots, "meta": {"count": len(slots)}}


@router.get("/first-available-day")
def get_first_available_day(
    service_id: DatabaseId,
    provider_id: Optional[int] = None,
    db: Session = Depends(get_db),
    current_tenant: Tenant = Depends(get_public_tenant),
) -> dict:
    """Return the first date that has at least one available slot."""
    service = (
        db.query(ServiceModel)
        .filter(
            ServiceModel.id == service_id,
            ServiceModel.tenant_id == current_tenant.id,
        )
        .first()
    )
    if not service:
        raise HTTPException(status_code=404, detail="Service not found")
    provider = None
    if provider_id:
        provider = (
            db.query(ProviderModel)
            .filter(
                ProviderModel.id == provider_id,
                ProviderModel.tenant_id == current_tenant.id,
            )
            .first()
        )
    tenant_tz = resolve_tenant_timezone(current_tenant)
    now_utc = datetime.now(timezone.utc)
    today_local = now_utc.astimezone(tenant_tz).date()
    for day_offset in range(60):
        target_local_date = today_local + timedelta(days=day_offset)
        day_start = max(
            now_utc,
            datetime.combine(target_local_date, time.min, tzinfo=tenant_tz).astimezone(timezone.utc),
        )
        day_end = datetime.combine(target_local_date, time.max, tzinfo=tenant_tz).astimezone(timezone.utc)
        slots = scheduling_service.compute_availability(
            db,
            service=service,
            provider=provider,
            start_time=day_start,
            end_time=day_end,
            enforce_min_notice=True,
        )
        if slots:
            return {"ok": True, "data": {"date": target_local_date.isoformat(), "slots": slots}}
    return {"ok": True, "data": None}
