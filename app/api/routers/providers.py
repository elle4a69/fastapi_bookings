from datetime import datetime, timezone, timedelta, date as date_type
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..deps import (
    get_current_admin,
    get_current_owner,
    get_current_user,
    get_db,
    get_current_tenant,
    MAX_DATABASE_ID,
)
from ...core.pagination import paginate_query, pagination_params
from ...models.provider import Provider as ProviderModel
from ...models.tenant import Tenant
from ...models.booking import Booking
from ...models.user import User
from ...core.state_machine import BookingStatus
from ...core.capability_validator import (
    validate_provider_capability_against_tenant,
    validate_service_capability_against_provider,
    CapabilityHierarchyError,
)
from ...schemas.provider import (
    ProviderCreate,
    ProviderListResponse,
    ProviderResponse,
    ProviderUpdate,
)
from ...services.platform_billing.entitlement_guard import EntitlementGuardService


router = APIRouter()


@router.get("/providers", response_model=ProviderListResponse, tags=["providers"])
def list_providers(
    params: dict = Depends(pagination_params),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin),
) -> dict:
    """Return a paginated list of providers."""
    query = db.query(ProviderModel).filter(ProviderModel.tenant_id == tenant.id, ProviderModel.deleted_at.is_(None))
    items, meta = paginate_query(query, params["page"], params["page_size"])
    return {"ok": True, "data": items, "meta": meta}


from ...models.schedule import ProviderWorkDay, ProviderSpecialDay
from ...services.scheduling_utils import parse_active_slots_bounds, parse_slot_time_24h


def sync_workdays_from_schedule(db: Session, tenant_id: int, provider_id: int, weekly_schedule: dict):
    """Sync ProviderWorkDay rows from the weekly_schedule JSON.

    Only days where recurring=True are promoted as repeating weekly templates.
    Days with recurring=False are treated as one-off overrides — their ProviderWorkDay
    is set to is_working=False so the booking engine falls through to ProviderSpecialDay
    lookups for those dates instead.
    """
    if not isinstance(weekly_schedule, dict):
        return
    day_map = {
        "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
        "friday": 4, "saturday": 5, "sunday": 6
    }
    for day_name, weekday_num in day_map.items():
        day_info = weekly_schedule.get(day_name)
        if not isinstance(day_info, dict):
            continue

        is_recurring = day_info.get("recurring", True)
        is_working = day_info.get("is_working", False)

        # A non-recurring day must NOT appear as a repeating ProviderWorkDay template.
        # Setting is_working=False ensures the engine skips the weekly rule and will
        # instead match a ProviderSpecialDay for the specific date when present.
        effective_is_working = bool(is_working and is_recurring)

        active_slots = day_info.get("active_slots")
        parsed_start, parsed_end = (
            parse_active_slots_bounds(active_slots)
            if isinstance(active_slots, list) and active_slots
            else (None, None)
        )
        if parsed_start is None and day_info.get("start_time"):
            parsed_start = parse_slot_time_24h(str(day_info.get("start_time")))
        if parsed_end is None and day_info.get("end_time"):
            parsed_end = parse_slot_time_24h(str(day_info.get("end_time")))

        workday = db.query(ProviderWorkDay).filter(
            ProviderWorkDay.tenant_id == tenant_id,
            ProviderWorkDay.provider_id == provider_id,
            ProviderWorkDay.weekday == weekday_num,
            ProviderWorkDay.location_id.is_(None),
        ).first()

        if not workday:
            workday = ProviderWorkDay(
                tenant_id=tenant_id,
                provider_id=provider_id,
                location_id=None,
                weekday=weekday_num,
                start_time=parsed_start or "09:00",
                end_time=parsed_end or "17:00",
                is_working=effective_is_working,
            )
            db.add(workday)
        else:
            workday.is_working = effective_is_working
            if parsed_start is not None:
                workday.start_time = parsed_start
            if parsed_end is not None:
                workday.end_time = parsed_end

@router.post("/providers", response_model=ProviderResponse, tags=["providers"])
def create_provider(
    provider_in: ProviderCreate,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_owner),
) -> dict:
    """Create a new provider."""
    # Enforce providers.max quota check
    EntitlementGuardService.check_quota(
        db=db,
        tenant_id=tenant.id,
        quota_key="providers.max",
        requested_quantity=1,
        raise_exception=True,
    )

    try:
        validate_provider_capability_against_tenant(tenant, provider_in)
    except CapabilityHierarchyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    provider_dict = provider_in.model_dump()
    provider_dict["tenant_id"] = tenant.id
    provider = ProviderModel(**provider_dict)
    db.add(provider)
    db.commit()
    db.refresh(provider)

    if provider.weekly_schedule:
        sync_workdays_from_schedule(db, tenant.id, provider.id, provider.weekly_schedule)
        db.commit()

    return {"ok": True, "data": provider}


@router.get("/providers/{provider_id}", response_model=ProviderResponse, tags=["providers"])
def get_provider(
    provider_id: str,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin),
) -> dict:
    """Retrieve a single provider by ID."""
    try:
        numeric_id = int(provider_id.replace("prov-", ""))
        if numeric_id < 1 or numeric_id > MAX_DATABASE_ID:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")

    provider = db.query(ProviderModel).filter(
        ProviderModel.id == numeric_id,
        ProviderModel.tenant_id == tenant.id,
        ProviderModel.deleted_at.is_(None)
    ).first()
    if not provider:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    return {"ok": True, "data": provider}


@router.put("/providers/{provider_id}", response_model=ProviderResponse, tags=["providers"])
def update_provider(
    provider_id: str,
    provider_in: ProviderUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin),
) -> dict:
    """Update an existing provider."""
    try:
        numeric_id = int(provider_id.replace("prov-", ""))
        if numeric_id < 1 or numeric_id > MAX_DATABASE_ID:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    except ValueError:
        numeric_id = None

    provider = None
    if numeric_id is not None:
        provider = db.query(ProviderModel).filter(
            ProviderModel.id == numeric_id,
            ProviderModel.tenant_id == tenant.id,
            ProviderModel.deleted_at.is_(None)
        ).first()

    if not provider:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")

    proposed_in_call = provider_in.allow_in_call if provider_in.allow_in_call is not None else provider.allow_in_call
    proposed_out_call = provider_in.allow_out_call if provider_in.allow_out_call is not None else provider.allow_out_call
    dummy_proposed = {"allow_in_call": proposed_in_call, "allow_out_call": proposed_out_call}
    try:
        validate_provider_capability_against_tenant(tenant, dummy_proposed)
    except CapabilityHierarchyError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    for field, value in provider_in.model_dump(exclude_unset=True, exclude={"service_ids"}).items():
        setattr(provider, field, value)

    if provider_in.service_ids is not None:
        from ...models.service_provider import ServiceProvider
        from ...models.service import Service
        # Validate that no assigned service has broader capability than this provider
        for svc_id in provider_in.service_ids:
            svc = db.query(Service).filter(Service.id == svc_id, Service.tenant_id == tenant.id).first()
            if svc:
                try:
                    validate_service_capability_against_provider(provider, svc)
                except CapabilityHierarchyError as exc:
                    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

        provider.services = []
        db.flush()
        provider.services = [ServiceProvider(tenant_id=tenant.id, service_id=svc_id) for svc_id in provider_in.service_ids]

    if provider.weekly_schedule:
        sync_workdays_from_schedule(db, tenant.id, provider.id, provider.weekly_schedule)

    db.commit()
    db.refresh(provider)
    return {"ok": True, "data": provider}


from datetime import date as date_type
from pydantic import BaseModel


class SpecialDayPayload(BaseModel):
    date: str           # ISO date string e.g. "2025-08-12"
    is_working: bool
    active_slots: list[str] = []  # 12h slot strings e.g. ["9:00 AM", "9:30 AM"]
    reason: str | None = None


import json

@router.get("/providers/{provider_id}/special-days", tags=["providers"])
def get_provider_special_days(
    provider_id: str,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin),
) -> dict:
    """Retrieve all special-day overrides for a specific provider."""
    try:
        numeric_id = int(provider_id.replace("prov-", ""))
        if numeric_id < 1 or numeric_id > MAX_DATABASE_ID:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")

    special_days = db.query(ProviderSpecialDay).filter(
        ProviderSpecialDay.tenant_id == tenant.id,
        ProviderSpecialDay.provider_id == numeric_id,
    ).all()

    result = []
    for sd in special_days:
        active_slots = []
        if sd.reason and sd.reason.startswith("SLOTS:"):
            try:
                active_slots = json.loads(sd.reason[6:])
            except Exception:
                active_slots = []

        result.append({
            "id": sd.id,
            "date": sd.date.isoformat(),
            "is_working": sd.is_working,
            "start_time": sd.start_time,
            "end_time": sd.end_time,
            "active_slots": active_slots,
            "reason": sd.reason,
        })

    return {"ok": True, "data": result}


@router.post("/providers/{provider_id}/special-days", tags=["providers"])
def upsert_provider_special_day(
    provider_id: str,
    payload: SpecialDayPayload,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin),
) -> dict:
    """Create or update a one-off ProviderSpecialDay for a specific calendar date."""
    try:
        numeric_id = int(provider_id.replace("prov-", ""))
        if numeric_id < 1 or numeric_id > MAX_DATABASE_ID:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")

    provider = db.query(ProviderModel).filter(
        ProviderModel.id == numeric_id,
        ProviderModel.tenant_id == tenant.id,
        ProviderModel.deleted_at.is_(None)
    ).first()
    if not provider:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")

    target_date = date_type.fromisoformat(payload.date)

    start_time_str = None
    end_time_str = None
    if payload.is_working and payload.active_slots:
        def to_24h(slot: str) -> str:
            import re
            m = re.match(r"(\d+):(\d+)\s*(AM|PM)", slot, re.IGNORECASE)
            if not m:
                return slot
            h, mn, period = int(m.group(1)), m.group(2), m.group(3).upper()
            if period == "PM" and h != 12:
                h += 12
            if period == "AM" and h == 12:
                h = 0
            return f"{h:02d}:{mn}"

        sorted_slots = sorted(payload.active_slots, key=to_24h)
        start_time_str = to_24h(sorted_slots[0])
        last = to_24h(sorted_slots[-1])
        lh, lm = map(int, last.split(":"))
        lm += 30
        if lm >= 60:
            lh += 1
            lm -= 60
        end_time_str = f"{lh:02d}:{lm:02d}"

    encoded_reason = f"SLOTS:{json.dumps(payload.active_slots)}" if payload.active_slots else (payload.reason or "Special Day Override")

    existing = db.query(ProviderSpecialDay).filter(
        ProviderSpecialDay.tenant_id == tenant.id,
        ProviderSpecialDay.provider_id == numeric_id,
        ProviderSpecialDay.date == target_date,
    ).first()

    if existing:
        existing.is_working = payload.is_working
        existing.start_time = start_time_str
        existing.end_time = end_time_str
        existing.reason = encoded_reason
    else:
        db.add(ProviderSpecialDay(
            tenant_id=tenant.id,
            provider_id=numeric_id,
            date=target_date,
            is_working=payload.is_working,
            start_time=start_time_str,
            end_time=end_time_str,
            reason=encoded_reason,
        ))

    db.commit()
    return {"ok": True, "message": f"Special day saved for {payload.date}"}


@router.delete("/providers/{provider_id}/special-days/{date_str}", tags=["providers"])
def delete_provider_special_day(
    provider_id: str,
    date_str: str,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_admin),
) -> dict:
    """Delete a special-day override for a specific provider and date."""
    try:
        numeric_id = int(provider_id.replace("prov-", ""))
        if numeric_id < 1 or numeric_id > MAX_DATABASE_ID:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    except ValueError:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")

    try:
        target_date = date_type.fromisoformat(date_str)
    except (ValueError, TypeError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid date format, expected YYYY-MM-DD")
    existing = db.query(ProviderSpecialDay).filter(
        ProviderSpecialDay.tenant_id == tenant.id,
        ProviderSpecialDay.provider_id == numeric_id,
        ProviderSpecialDay.date == target_date,
    ).first()

    if existing:
        db.delete(existing)
        db.commit()

    return {"ok": True, "message": f"Special day removed for {date_str}"}



@router.delete("/providers/{provider_id}", response_model=ProviderResponse, tags=["providers"])
def delete_provider(
    provider_id: str,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
    current_user = Depends(get_current_owner),
) -> dict:
    """Delete a provider."""
    try:
        numeric_id = int(provider_id.replace("prov-", ""))
        if numeric_id < 1 or numeric_id > MAX_DATABASE_ID:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
    except ValueError:
        numeric_id = None

    if numeric_id is not None:
        provider = db.query(ProviderModel).filter(
             ProviderModel.id == numeric_id,
             ProviderModel.tenant_id == tenant.id,
             ProviderModel.deleted_at.is_(None)
         ).first()
        if provider:
            provider.deleted_at = datetime.now(timezone.utc)
            db.commit()
            return {"ok": True, "data": provider}
    
    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")


# --- Provider Self-Service Portal Endpoints ---

class ProviderScheduleUpdate(BaseModel):
    weekly_schedule: Optional[dict] = None
    workdays: Optional[list[dict]] = None
    breaks: Optional[list[dict]] = None
    exceptions: Optional[list[dict]] = None


@router.get("/provider/me", tags=["provider-portal"])
def get_provider_me(
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Return the logged-in provider's profile, assigned services, work days, and upcoming stats."""
    provider_id = current_user.provider_id
    if not provider_id:
        if current_user.role in {"owner", "admin", "manager"}:
            provider = db.query(ProviderModel).filter(
                ProviderModel.tenant_id == tenant.id,
                ProviderModel.deleted_at.is_(None)
            ).first()
        else:
            provider = None
        if not provider:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No provider linked to this user account")
    else:
        provider = db.query(ProviderModel).filter(
            ProviderModel.id == provider_id,
            ProviderModel.tenant_id == tenant.id,
            ProviderModel.deleted_at.is_(None)
        ).first()
        if not provider:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Linked provider record not found")

    # Assigned services
    assigned_services = []
    for sp in provider.services:
        if sp.service and not sp.service.deleted_at:
            assigned_services.append({
                "id": sp.service.id,
                "name": sp.service.name,
                "duration": sp.service.duration,
                "price": float(sp.service.price) if sp.service.price is not None else 0.0,
                "description": sp.service.description,
            })

    # Work days
    workdays = db.query(ProviderWorkDay).filter(
        ProviderWorkDay.tenant_id == tenant.id,
        ProviderWorkDay.provider_id == provider.id
    ).order_by(ProviderWorkDay.weekday.asc()).all()

    workday_list = [
        {
            "id": w.id,
            "weekday": w.weekday,
            "start_time": w.start_time,
            "end_time": w.end_time,
            "is_working": w.is_working,
        }
        for w in workdays
    ]

    # Stats
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    today_end = today_start + timedelta(days=1)

    def _normalize_utc(dt: Optional[datetime]) -> Optional[datetime]:
        if dt is None:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    all_bookings = db.query(Booking).filter(
        Booking.tenant_id == tenant.id,
        Booking.provider_id == provider.id
    ).all()

    upcoming_count = sum(
        1 for b in all_bookings
        if b.start_time and _normalize_utc(b.start_time) >= now and b.status not in {BookingStatus.CANCELLED, BookingStatus.COMPLETED}
    )
    today_count = sum(
        1 for b in all_bookings
        if b.start_time and today_start <= _normalize_utc(b.start_time) < today_end and b.status != BookingStatus.CANCELLED
    )
    completed_count = sum(1 for b in all_bookings if b.status == BookingStatus.COMPLETED)

    return {
        "ok": True,
        "data": {
            "provider": {
                "id": provider.id,
                "name": provider.name,
                "email": provider.email,
                "phone": provider.phone,
                "color": provider.color,
                "description": provider.description,
                "image": provider.thumbnail or provider.image,
                "in_call_address": provider.in_call_address,
                "out_call_radius_km": provider.out_call_radius_km,
                "turnaround_buffer_mins": provider.turnaround_buffer_mins,
                "weekly_schedule": provider.weekly_schedule,
            },
            "services": assigned_services,
            "work_days": workday_list,
            "upcoming_stats": {
                "total_bookings": len(all_bookings),
                "upcoming_bookings": upcoming_count,
                "today_bookings": today_count,
                "completed_bookings": completed_count,
            }
        }
    }


@router.get("/provider/me/bookings", tags=["provider-portal"])
def get_provider_me_bookings(
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    status_filter: Optional[str] = None,
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Returns bookings assigned exclusively to the current provider."""
    provider_id = current_user.provider_id
    if not provider_id:
        if current_user.role in {"owner", "admin", "manager"}:
            first_p = db.query(ProviderModel).filter(ProviderModel.tenant_id == tenant.id, ProviderModel.deleted_at.is_(None)).first()
            provider_id = first_p.id if first_p else None
        if not provider_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Provider user is not linked to a provider record")

    query = db.query(Booking).filter(
        Booking.tenant_id == tenant.id,
        Booking.provider_id == provider_id
    )
    if status_filter:
        query = query.filter(Booking.status == status_filter)
    if date_from:
        query = query.filter(Booking.start_time >= date_from)
    if date_to:
        query = query.filter(Booking.start_time <= date_to)

    bookings = query.order_by(Booking.start_time.asc()).all()

    data = []
    for b in bookings:
        data.append({
            "id": b.id,
            "start_time": b.start_time.isoformat() if b.start_time else None,
            "end_time": b.end_time.isoformat() if b.end_time else None,
            "status": b.status,
            "service": {
                "id": b.service.id,
                "name": b.service.name,
                "duration": b.service.duration,
                "price": float(b.service.price) if b.service and b.service.price is not None else 0.0,
            } if b.service else None,
            "client": {
                "id": b.client.id,
                "name": b.client_name or "name not recorded",
                "phone": b.client.phone,
                "email": b.client.email,
                "address": f"{b.client.address_line1 or ''} {b.client.city or ''}".strip() if b.client else None,
            } if b.client else None,
            "location": {
                "id": b.location.id,
                "name": b.location.name,
                "address": b.location.address,
            } if b.location else None,
        })
    return {"ok": True, "data": data}


@router.get("/provider/me/schedule", tags=["provider-portal"])
def get_provider_me_schedule(
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Returns current provider's working hours and exceptions."""
    provider_id = current_user.provider_id
    if not provider_id:
        if current_user.role in {"owner", "admin", "manager"}:
            first_p = db.query(ProviderModel).filter(ProviderModel.tenant_id == tenant.id, ProviderModel.deleted_at.is_(None)).first()
            provider_id = first_p.id if first_p else None
        if not provider_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Provider user is not linked to a provider record")

    provider = db.query(ProviderModel).filter(
        ProviderModel.id == provider_id,
        ProviderModel.tenant_id == tenant.id
    ).first()
    if not provider:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")

    workdays = db.query(ProviderWorkDay).filter(
        ProviderWorkDay.tenant_id == tenant.id,
        ProviderWorkDay.provider_id == provider_id
    ).order_by(ProviderWorkDay.weekday.asc()).all()

    special_days = db.query(ProviderSpecialDay).filter(
        ProviderSpecialDay.tenant_id == tenant.id,
        ProviderSpecialDay.provider_id == provider_id
    ).order_by(ProviderSpecialDay.date.asc()).all()

    return {
        "ok": True,
        "data": {
            "provider_id": provider.id,
            "provider_name": provider.name,
            "weekly_schedule": provider.weekly_schedule or {},
            "workdays": [
                {
                    "id": w.id,
                    "weekday": w.weekday,
                    "start_time": w.start_time,
                    "end_time": w.end_time,
                    "is_working": w.is_working,
                }
                for w in workdays
            ],
            "exceptions": [
                {
                    "id": sd.id,
                    "date": sd.date.isoformat(),
                    "is_working": sd.is_working,
                    "start_time": sd.start_time,
                    "end_time": sd.end_time,
                }
                for sd in special_days
            ],
        }
    }


@router.put("/provider/me/schedule", tags=["provider-portal"])
def update_provider_me_schedule(
    payload: ProviderScheduleUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Allows provider to update their own working hours and break times."""
    provider_id = current_user.provider_id
    if not provider_id:
        if current_user.role in {"owner", "admin", "manager"}:
            first_p = db.query(ProviderModel).filter(ProviderModel.tenant_id == tenant.id, ProviderModel.deleted_at.is_(None)).first()
            provider_id = first_p.id if first_p else None
        if not provider_id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Provider user is not linked to a provider record")

    provider = db.query(ProviderModel).filter(
        ProviderModel.id == provider_id,
        ProviderModel.tenant_id == tenant.id
    ).first()
    if not provider:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")

    if payload.weekly_schedule is not None:
        provider.weekly_schedule = payload.weekly_schedule
        sync_workdays_from_schedule(db, tenant.id, provider.id, payload.weekly_schedule)

    if payload.workdays is not None:
        for wd_data in payload.workdays:
            weekday = wd_data.get("weekday")
            if weekday is not None:
                wd = db.query(ProviderWorkDay).filter(
                    ProviderWorkDay.tenant_id == tenant.id,
                    ProviderWorkDay.provider_id == provider_id,
                    ProviderWorkDay.weekday == weekday
                ).first()
                if not wd:
                    wd = ProviderWorkDay(tenant_id=tenant.id, provider_id=provider_id, weekday=weekday)
                    db.add(wd)
                if "start_time" in wd_data:
                    wd.start_time = wd_data["start_time"]
                if "end_time" in wd_data:
                    wd.end_time = wd_data["end_time"]
                if "is_working" in wd_data:
                    wd.is_working = wd_data["is_working"]

    db.commit()
    db.refresh(provider)

    return {
        "ok": True,
        "message": "Provider schedule updated successfully",
        "data": {
            "provider_id": provider.id,
            "weekly_schedule": provider.weekly_schedule or {},
        }
    }