"""Server-Enforced Live Tool Framework for the Assistant Platform.

Provides strictly scoped, read-only tools for live availability calculation,
travel quoting, service lookup, provider lookup, and address validation.
Guarantees that LLM tool calls cannot specify, spoof, or override tenant or
provider scoping boundaries.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
import inspect
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from .runtime_context import RuntimeContext, ToolExecution

logger = logging.getLogger(__name__)

# Permitted read-only live tools
ALLOWED_READ_ONLY_TOOL_NAMES = {
    "check_availability",
    "quote_travel",
    "service_lookup",
    "provider_lookup",
    "address_validation",
    "get_current_time",
    "list_booking_services",
    "get_times_today",
    "get_times_tomorrow",
    "get_next_available",
    "check_exact_time",
}

# Permitted server-gated live SMS mutation tools
MUTATING_TOOL_NAMES = {
    "propose_booking",
    "signal_customer_arrival",
    "send_ai_photos",
}

AVAILABILITY_EVIDENCE_TOOL_NAMES = frozenset(
    {
        "check_availability",
        "get_times_today",
        "get_times_tomorrow",
        "get_next_available",
        "check_exact_time",
    }
)

ALLOWED_TOOL_NAMES = ALLOWED_READ_ONLY_TOOL_NAMES | MUTATING_TOOL_NAMES

FORBIDDEN_SCOPING_KEYS = (
    "tenant_id",
    "tenant",
    "provider_id",
    "provider",
    "conversation_id",
    "client_id",
    "sms_account_id",
    "customer_phone",
    "idempotency_key",
)


# ===========================================================================
# Tool Implementations (Server-Enforced Scoping)
# ===========================================================================

_SERVICE_MODE_ALIASES: Dict[str, str] = {
    "in_call": "in_call",
    "incall": "in_call",
    "in-call": "in_call",
    "in call": "in_call",
    "out_call": "out_call",
    "outcall": "out_call",
    "out-call": "out_call",
    "out call": "out_call",
}

_ISO_SINGLE_DIGIT_RE = re.compile(
    r"^(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})(?P<sep>[T ])(?P<h>\d{1,2}):(?P<min>\d{2})(?::(?P<s>\d{2})(?P<frac>\.\d+)?)?\s*(?P<tz>Z|z|[+-]\d{2}:?\d{2})?$"
)
_LOCAL_12H_RE = re.compile(
    r"^(?P<y>\d{4})-(?P<m>\d{1,2})-(?P<d>\d{1,2})[T ]+(?P<h>\d{1,2})(?::(?P<min>\d{2}))?(?::(?P<s>\d{2}))?\s*(?P<ampm>am|pm)$",
    re.IGNORECASE,
)


def _normalize_service_mode(service_mode: Optional[str]) -> str:
    """Normalize common LLM spacing/hyphen variants ('incall', 'in-call') to canonical mode."""
    raw = str(service_mode or "in_call").strip().lower()
    if not raw:
        return "in_call"
    return _SERVICE_MODE_ALIASES.get(raw, raw)


def _parse_local_datetime_input(start_time: Any, tz: ZoneInfo) -> datetime:
    """Parse an unambiguous date+time string into ``tz``; fail closed on date-less or invalid input."""
    raw = str(start_time or "").strip()
    if not raw:
        raise ValueError(
            "start_time is required. Pass full 24-hour ISO-8601 date and time with timezone offset "
            "(e.g., '2026-12-28T14:30:00+11:00')."
        )

    # 1. Explicit YYYY-MM-DD H[:MM[:SS]] AM/PM (unambiguous date + 12h clock in tenant tz)
    m12 = _LOCAL_12H_RE.match(raw)
    if m12:
        year = int(m12.group("y"))
        month = int(m12.group("m"))
        day = int(m12.group("d"))
        hour = int(m12.group("h"))
        minute = int(m12.group("min") or 0)
        second = int(m12.group("s") or 0)
        ampm = m12.group("ampm").lower()
        if hour < 1 or hour > 12:
            raise ValueError(f"Invalid 12-hour clock value in start_time '{raw}'.")
        if ampm == "pm" and hour != 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        return datetime(year, month, day, hour, minute, second, tzinfo=tz)

    # 2. ISO-8601 with optional single-digit month/day/hour or space before offset
    m_iso = _ISO_SINGLE_DIGIT_RE.match(raw)
    if m_iso:
        tz_part = m_iso.group("tz") or ""
        if tz_part.lower() == "z":
            tz_part = "+00:00"
        elif tz_part and len(tz_part) == 5 and ":" not in tz_part:
            tz_part = f"{tz_part[:3]}:{tz_part[3:]}"
        sec_part = f":{m_iso.group('s')}" if m_iso.group("s") is not None else ":00"
        frac_part = m_iso.group("frac") or ""
        normalized = (
            f"{int(m_iso.group('y')):04d}-{int(m_iso.group('m')):02d}-{int(m_iso.group('d')):02d}"
            f"T{int(m_iso.group('h')):02d}:{m_iso.group('min')}{sec_part}{frac_part}{tz_part}"
        )
    else:
        normalized = raw[:-1] + "+00:00" if raw[-1:] in ("Z", "z") else raw

    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(
            f"Invalid start_time format '{raw}': {exc}. "
            "Pass full 24-hour ISO-8601 date and time with timezone offset "
            "(e.g., '2026-12-28T14:30:00+11:00')."
        ) from exc

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=tz)
    return parsed.astimezone(tz)


def check_availability_tool(
    context: RuntimeContext,
    service_id: int,
    start_date: str,
    end_date: str,
    service_mode: str = "in_call",
    destination_address: Optional[str] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Check availability slots using the authoritative 5-segment availability engine.

    Enforces tenant_id and provider_id from context server-side.
    """
    if db is None:
        return {"error": "Database session required for availability checking.", "success": False}

    from ...models.service import Service
    from ...models.provider import Provider
    from ..booking.availability_service import get_available_slots

    service_mode = _normalize_service_mode(service_mode)
    # 1. Authoritative Tenant Scoping for Service
    service = (
        db.query(Service)
        .filter(
            Service.id == service_id,
            Service.tenant_id == context.tenant_id,
            Service.active.is_(True),
            Service.deleted_at.is_(None),
        )
        .first()
    )
    if not service:
        return _service_not_found_payload(db, context.tenant_id, service_id)

    # 2. Authoritative Provider Selection
    provider_id = context.provider_id
    if provider_id is not None:
        prov = (
            db.query(Provider)
            .filter(
                Provider.id == provider_id,
                Provider.tenant_id == context.tenant_id,
                Provider.active.is_(True),
                Provider.deleted_at.is_(None),
            )
            .first()
        )
        if not prov:
            return {
                "error": f"Provider id {provider_id} not found or unauthorized for tenant {context.tenant_id}.",
                "success": False,
            }
    else:
        # Pick default active provider for tenant
        prov = (
            db.query(Provider)
            .filter(
                Provider.tenant_id == context.tenant_id,
                Provider.active.is_(True),
                Provider.deleted_at.is_(None),
            )
            .first()
        )
        if not prov:
            return {"error": "No active providers configured for this tenant.", "success": False}
        provider_id = prov.id

    # 3. Date range parsing & clamping (max 7 days per call)
    try:
        dt_start = date.fromisoformat(start_date)
        dt_end = date.fromisoformat(end_date)
    except Exception as e:
        return {"error": f"Invalid date format (must be YYYY-MM-DD): {e}", "success": False}

    if dt_end < dt_start:
        return {"error": "end_date must be greater than or equal to start_date", "success": False}

    max_end = dt_start + timedelta(days=7)
    if dt_end > max_end:
        dt_end = max_end

    results = []
    curr = dt_start
    while curr <= dt_end:
        try:
            slots = get_available_slots(
                db=db,
                service_duration=service.duration,
                provider_id=provider_id,
                date=curr,
                service_id=service.id,
                service_mode=service_mode,
                service_address=destination_address,
                enforce_min_notice=True,
            )
            formatted_slots = [
                {
                    "start": s["start"].isoformat() if isinstance(s.get("start"), datetime) else str(s.get("start")),
                    "end": s["end"].isoformat() if isinstance(s.get("end"), datetime) else str(s.get("end")),
                }
                for s in slots
            ]
            results.append({"date": curr.isoformat(), "slots": formatted_slots})
        except Exception as exc:
            logger.error("Availability calculation error for %s: %s", curr, exc)
            results.append({"date": curr.isoformat(), "slots": [], "error": str(exc)})
        curr += timedelta(days=1)

    return {
        "success": True,
        "service": {"id": service.id, "name": service.name, "duration": service.duration},
        "provider": {"id": prov.id, "name": prov.name},
        "service_mode": service_mode,
        "availability": results,
    }


async def quote_travel_tool_async(
    context: RuntimeContext,
    origin_location_id: int,
    destination_address: str,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Quote commercial travel fee using travel_service with server-enforced tenant scoping."""
    if db is None:
        return {"error": "Database session required for travel quotation.", "success": False}

    from ...models.tenant import Tenant
    from ...models.provider import Provider
    from ...models.location import Location
    from ..routing.travel_service import TravelCalculationService

    # 1. Authoritative Tenant & Location Scoping
    tenant = db.query(Tenant).filter(Tenant.id == context.tenant_id).first()
    if not tenant:
        return {"error": f"Tenant {context.tenant_id} not found.", "success": False}

    location = (
        db.query(Location)
        .filter(
            Location.id == origin_location_id,
            Location.tenant_id == context.tenant_id,
        )
        .first()
    )
    if not location:
        return {
            "error": f"Origin location {origin_location_id} not found or unauthorized for tenant {context.tenant_id}.",
            "success": False,
        }

    # 2. Authoritative Provider Scoping
    provider = None
    if context.provider_id:
        provider = (
            db.query(Provider)
            .filter(
                Provider.id == context.provider_id,
                Provider.tenant_id == context.tenant_id,
            )
            .first()
        )
    if not provider:
        provider = (
            db.query(Provider)
            .filter(
                Provider.tenant_id == context.tenant_id,
                Provider.allow_out_call.is_(True),
            )
            .first()
        )
    if not provider:
        return {"error": "No out-call provider available for this tenant.", "success": False}

    service_calc = TravelCalculationService()
    try:
        quote = await service_calc.calculate_chargeable_travel(
            tenant=tenant,
            provider=provider,
            client_destination=destination_address,
        )
        return {
            "success": True,
            "distance_km": quote.distance_km,
            "travel_fee": quote.travel_fee,
            "base_surcharge": quote.base_surcharge,
            "distance_fee": quote.distance_fee,
            "within_radius": quote.within_radius,
            "max_radius_km": quote.max_radius_km,
            "reason": quote.reason,
            "disclaimer": quote.disclaimer,
            "origin_address": quote.origin_address,
            "destination_address": quote.destination_address,
        }
    except Exception as exc:
        logger.error("Travel quote calculation error: %s", exc)
        return {"error": f"Failed to calculate travel: {exc}", "success": False}
    finally:
        await service_calc.close()


def quote_travel_tool(
    context: RuntimeContext,
    origin_location_id: int,
    destination_address: str,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Synchronous entrypoint for quote_travel_tool."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        # Running inside an active event loop (e.g. pytest-asyncio or async webserver)
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(
                asyncio.run,
                quote_travel_tool_async(context, origin_location_id, destination_address, db=db),
            )
            return future.result()
    else:
        return asyncio.run(
            quote_travel_tool_async(context, origin_location_id, destination_address, db=db)
        )


def service_lookup_tool(
    context: RuntimeContext,
    service_id_or_slug: Union[int, str],
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Query active services belonging strictly to the tenant in context."""
    if db is None:
        return {"error": "Database session required for service lookup.", "success": False}

    from ...models.addon import AddOn
    from ...models.service import Service

    query = db.query(Service).filter(
        Service.tenant_id == context.tenant_id,
        Service.active.is_(True),
        Service.deleted_at.is_(None),
    )
    addon_query = db.query(AddOn).filter(
        AddOn.tenant_id == context.tenant_id,
        AddOn.active.is_(True),
    )

    query_str = str(service_id_or_slug).strip()
    if query_str.isdigit():
        query = query.filter(Service.id == int(query_str))
        addon_query = addon_query.filter(AddOn.id == int(query_str))
    else:
        query = query.filter(Service.name.ilike(f"%{query_str}%"))
        addon_query = addon_query.filter(AddOn.name.ilike(f"%{query_str}%"))

    services = query.all()
    results = [
        {
            "id": s.id,
            "name": s.name,
            "description": s.description,
            "duration": s.duration,
            "price": float(s.price) if s.price is not None else None,
            "allow_in_call": getattr(s, "allow_in_call", True),
            "allow_out_call": getattr(s, "allow_out_call", False),
            "deposit_amount": float(s.deposit_amount) if getattr(s, "deposit_amount", None) is not None else 0.0,
        }
        for s in services
    ]
    add_on_results = [
        {
            "id": a.id,
            "name": a.name,
            "description": a.description,
            "duration": a.duration,
            "price": float(a.price) if a.price is not None else None,
        }
        for a in addon_query.order_by(AddOn.id.asc()).all()
    ]

    return {
        "success": True,
        "count": len(results),
        "services": results,
        "add_ons": add_on_results,
        "add_on_count": len(add_on_results),
    }


def provider_lookup_tool(
    context: RuntimeContext,
    provider_id_or_slug: Union[int, str],
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Query active providers belonging strictly to the tenant in context."""
    if db is None:
        return {"error": "Database session required for provider lookup.", "success": False}

    from ...models.provider import Provider

    query = db.query(Provider).filter(
        Provider.tenant_id == context.tenant_id,
        Provider.active.is_(True),
        Provider.deleted_at.is_(None),
    )

    query_str = str(provider_id_or_slug).strip()
    if query_str.isdigit():
        query = query.filter(Provider.id == int(query_str))
    else:
        query = query.filter(Provider.name.ilike(f"%{query_str}%"))

    providers = query.all()
    results = [
        {
            "id": p.id,
            "name": p.name,
            "description": getattr(p, "description", None),
            "allow_out_call": getattr(p, "allow_out_call", True),
            "out_call_radius_km": float(getattr(p, "out_call_radius_km", 25.0) or 25.0),
        }
        for p in providers
    ]

    return {
        "success": True,
        "count": len(results),
        "providers": results,
    }


def address_validation_tool(
    context: RuntimeContext,
    query: str,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Validate address, suburb, or postcode."""
    from ..routing.geocoding import lookup_au_postcode, KNOWN_CENTROIDS, _RUNTIME_REGISTRY

    query_clean = (query or "").strip()
    if not query_clean:
        return {"valid": False, "query": query, "error": "Query cannot be empty."}

    # 1. Test registry check
    lower_q = query_clean.lower()
    if lower_q in _RUNTIME_REGISTRY:
        coords = _RUNTIME_REGISTRY[lower_q]
        return {
            "valid": True,
            "query": query,
            "formatted_address": query_clean,
            "latitude": coords[0],
            "longitude": coords[1],
            "method": "test_registry",
        }

    # 2. Known centroids
    if lower_q in KNOWN_CENTROIDS:
        coords = KNOWN_CENTROIDS[lower_q]
        return {
            "valid": True,
            "query": query,
            "formatted_address": query_clean.title(),
            "latitude": coords[0],
            "longitude": coords[1],
            "method": "known_centroid",
        }

    # 3. AU postcodes database fast-path
    postcode_match = None
    suburb_arg = None
    if query_clean.isdigit() and len(query_clean) == 4:
        postcode_match = lookup_au_postcode(postcode=query_clean)
    else:
        # Try suburb
        postcode_match = lookup_au_postcode(suburb=query_clean)

    if postcode_match:
        return {
            "valid": True,
            "query": query,
            "suburb": postcode_match["suburb"],
            "postcode": postcode_match["postcode"],
            "state": postcode_match["state"],
            "latitude": postcode_match["latitude"],
            "longitude": postcode_match["longitude"],
            "formatted_address": f"{postcode_match['suburb']} {postcode_match['state']} {postcode_match['postcode']}",
            "method": "au_postcodes_db",
        }

    # If unrecognized
    return {
        "valid": False,
        "query": query,
        "error": f"Address or suburb '{query}' could not be resolved.",
    }


def _resolve_tenant_tz(db: Session, tenant_id: int) -> Tuple[ZoneInfo, str]:
    from ...models.tenant import Tenant

    row = db.query(Tenant.timezone).filter(Tenant.id == tenant_id).first()
    tz_name = (row[0] if row and row[0] else None) or "Australia/Sydney"
    try:
        return ZoneInfo(tz_name), tz_name
    except ZoneInfoNotFoundError:
        return ZoneInfo("Australia/Sydney"), "Australia/Sydney"


def _list_tenant_active_services(db: Session, tenant_id: int) -> List[Dict[str, Any]]:
    from ...models.service import Service

    rows = (
        db.query(Service)
        .filter(
            Service.tenant_id == tenant_id,
            Service.active.is_(True),
            Service.deleted_at.is_(None),
        )
        .order_by(Service.id.asc())
        .all()
    )
    return [{"service_id": s.id, "name": s.name} for s in rows]


def _service_not_found_payload(
    db: Session,
    tenant_id: int,
    service_id: Any,
) -> Dict[str, Any]:
    hint = "Use one of these valid service_ids or call list_booking_services()."
    return {
        "error": f"Service id {service_id} not found or unauthorized for tenant {tenant_id}.",
        "available_services": _list_tenant_active_services(db, tenant_id),
        "hint": hint,
        "success": False,
    }


def _resolve_scoped_service_and_provider(
    db: Session,
    context: RuntimeContext,
    service_id: Union[int, str],
) -> Tuple[Optional[Any], Optional[Any], Optional[Union[str, Dict[str, Any]]]]:
    from ...models.provider import Provider
    from ...models.service import Service

    try:
        sid = int(str(service_id).strip())
    except (TypeError, ValueError):
        return None, None, {
            "error": f"Invalid service_id: {service_id}",
            "available_services": _list_tenant_active_services(db, context.tenant_id),
            "hint": "Use one of these valid service_ids or call list_booking_services().",
            "success": False,
        }

    service = (
        db.query(Service)
        .filter(
            Service.id == sid,
            Service.tenant_id == context.tenant_id,
            Service.active.is_(True),
            Service.deleted_at.is_(None),
        )
        .first()
    )
    if not service:
        return None, None, _service_not_found_payload(db, context.tenant_id, sid)

    provider_id = context.provider_id
    if provider_id is not None:
        prov = (
            db.query(Provider)
            .filter(
                Provider.id == provider_id,
                Provider.tenant_id == context.tenant_id,
                Provider.active.is_(True),
                Provider.deleted_at.is_(None),
            )
            .first()
        )
        if not prov:
            return None, None, f"Provider id {provider_id} not found or unauthorized for tenant {context.tenant_id}."
    else:
        prov = (
            db.query(Provider)
            .filter(
                Provider.tenant_id == context.tenant_id,
                Provider.active.is_(True),
                Provider.deleted_at.is_(None),
            )
            .order_by(Provider.id.asc())
            .first()
        )
        if not prov:
            return None, None, "No active providers configured for this tenant."

    return service, prov, None


def _format_local_slot(slot: Dict[str, Any], service: Any, tz: ZoneInfo) -> Dict[str, Any]:
    raw_start = slot.get("start")
    raw_end = slot.get("end")
    if isinstance(raw_start, datetime):
        start_local = (raw_start if raw_start.tzinfo else raw_start.replace(tzinfo=timezone.utc)).astimezone(tz)
        start_iso = start_local.isoformat()
    else:
        start_iso = str(raw_start)
    if isinstance(raw_end, datetime):
        end_local = (raw_end if raw_end.tzinfo else raw_end.replace(tzinfo=timezone.utc)).astimezone(tz)
        end_iso = end_local.isoformat()
    else:
        end_iso = str(raw_end)
    return {
        "service_id": str(service.id),
        "service_name": service.name,
        "start_time": start_iso,
        "end_time": end_iso,
    }


def _slots_for_local_date(
    db: Session,
    service: Any,
    prov: Any,
    local_date: date,
    tz: ZoneInfo,
    service_mode: str = "in_call",
    destination_address: Optional[str] = None,
) -> List[Dict[str, Any]]:
    from ..booking.availability_service import get_available_slots

    raw_slots = get_available_slots(
        db=db,
        service_duration=service.duration,
        provider_id=prov.id,
        date=local_date,
        service_id=service.id,
        service_mode=service_mode,
        service_address=destination_address,
        enforce_min_notice=True,
    )
    return [_format_local_slot(s, service, tz) for s in raw_slots]


def get_current_time_tool(
    context: RuntimeContext,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Return current local business date, time, weekday, and timezone for the tenant."""
    from ...core.clock import tenant_now

    if db is None:
        tz, tz_name = ZoneInfo("Australia/Sydney"), "Australia/Sydney"
    else:
        tz, tz_name = _resolve_tenant_tz(db, context.tenant_id)
    now_local = tenant_now(context.tenant_id, db).astimezone(tz)
    return {
        "success": True,
        "status": "ok",
        "timezone": tz_name,
        "current_time": now_local.isoformat(),
        "local_date": now_local.date().isoformat(),
        "weekday": now_local.strftime("%A"),
    }


def list_booking_services_tool(
    context: RuntimeContext,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """List active customer-visible services for the tenant (and provider if bound)."""
    if db is None:
        return {"error": "Database session required for listing services.", "success": False}

    from ...models.addon import AddOn
    from ...models.service import Service
    from ...models.service_provider import ServiceProvider

    if context.provider_id is not None:
        services = (
            db.query(Service)
            .join(ServiceProvider, ServiceProvider.service_id == Service.id)
            .filter(
                Service.tenant_id == context.tenant_id,
                Service.active.is_(True),
                Service.deleted_at.is_(None),
                ServiceProvider.provider_id == context.provider_id,
                ServiceProvider.tenant_id == context.tenant_id,
            )
            .order_by(Service.id.asc())
            .all()
        )
    else:
        services = (
            db.query(Service)
            .filter(
                Service.tenant_id == context.tenant_id,
                Service.active.is_(True),
                Service.deleted_at.is_(None),
            )
            .order_by(Service.id.asc())
            .all()
        )

    add_ons = (
        db.query(AddOn)
        .filter(
            AddOn.tenant_id == context.tenant_id,
            AddOn.active.is_(True),
        )
        .order_by(AddOn.id.asc())
        .all()
    )

    items = [
        {
            "id": str(s.id),
            "name": s.name,
            "description": s.description,
            "duration_minutes": s.duration,
            "price": float(s.price) if s.price is not None else None,
            "allow_in_call": getattr(s, "allow_in_call", True),
            "allow_out_call": getattr(s, "allow_out_call", False),
            "deposit_amount": float(s.deposit_amount) if getattr(s, "deposit_amount", None) is not None else 0.0,
        }
        for s in services
    ]
    add_on_items = [
        {
            "id": str(a.id),
            "name": a.name,
            "description": a.description,
            "duration_minutes": a.duration,
            "price": float(a.price) if a.price is not None else None,
        }
        for a in add_ons
    ]
    return {
        "success": True,
        "status": "ok",
        "services": items,
        "count": len(items),
        "add_ons": add_on_items,
        "add_on_count": len(add_on_items),
    }


def get_times_today_tool(
    context: RuntimeContext,
    service_id: Union[int, str],
    service_mode: str = "in_call",
    limit: int = 8,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Return remaining open appointment slots today in tenant local time."""
    if db is None:
        return {"error": "Database session required for availability checking.", "success": False}
    service, prov, err = _resolve_scoped_service_and_provider(db, context, service_id)
    if err or not service or not prov:
        if isinstance(err, dict):
            return err
        return {"error": err or "Service or provider unavailable.", "success": False}
    from ...core.clock import tenant_now

    service_mode = _normalize_service_mode(service_mode)
    tz, tz_name = _resolve_tenant_tz(db, context.tenant_id)
    now_local = tenant_now(context.tenant_id, db).astimezone(tz)
    slots = _slots_for_local_date(db, service, prov, now_local.date(), tz, service_mode=service_mode)
    future_slots = [
        s for s in slots
        if datetime.fromisoformat(s["start_time"]) >= now_local
    ][: max(1, min(int(limit or 8), 24))]
    return {
        "success": True,
        "status": "ok",
        "timezone": tz_name,
        "service_id": str(service.id),
        "date": now_local.date().isoformat(),
        "slots": future_slots,
        "count": len(future_slots),
    }


def get_times_tomorrow_tool(
    context: RuntimeContext,
    service_id: Union[int, str],
    service_mode: str = "in_call",
    limit: int = 8,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Return open appointment slots tomorrow in tenant local time."""
    if db is None:
        return {"error": "Database session required for availability checking.", "success": False}
    service, prov, err = _resolve_scoped_service_and_provider(db, context, service_id)
    if err or not service or not prov:
        if isinstance(err, dict):
            return err
        return {"error": err or "Service or provider unavailable.", "success": False}
    from ...core.clock import tenant_now

    service_mode = _normalize_service_mode(service_mode)
    tz, tz_name = _resolve_tenant_tz(db, context.tenant_id)
    tomorrow = (tenant_now(context.tenant_id, db).astimezone(tz) + timedelta(days=1)).date()
    slots = _slots_for_local_date(db, service, prov, tomorrow, tz, service_mode=service_mode)[
        : max(1, min(int(limit or 8), 24))
    ]
    return {
        "success": True,
        "status": "ok",
        "timezone": tz_name,
        "service_id": str(service.id),
        "date": tomorrow.isoformat(),
        "slots": slots,
        "count": len(slots),
    }


def get_next_available_tool(
    context: RuntimeContext,
    service_id: Union[int, str],
    after: Optional[str] = None,
    service_mode: str = "in_call",
    horizon_days: int = 14,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Return the next open appointment slot for a service after an optional ISO timestamp."""
    if db is None:
        return {"error": "Database session required for availability checking.", "success": False}
    service, prov, err = _resolve_scoped_service_and_provider(db, context, service_id)
    if err or not service or not prov:
        if isinstance(err, dict):
            return err
        return {"error": err or "Service or provider unavailable.", "success": False}
    from ...core.clock import tenant_now

    service_mode = _normalize_service_mode(service_mode)
    tz, tz_name = _resolve_tenant_tz(db, context.tenant_id)
    now_local = tenant_now(context.tenant_id, db).astimezone(tz)

    search_after = now_local
    if after:
        try:
            parsed = _parse_local_datetime_input(after, tz)
            search_after = max(parsed, now_local)
        except ValueError as exc:
            return {"error": f"Invalid 'after' timestamp: {exc}", "success": False}

    max_days = max(1, min(int(horizon_days or 14), 60))
    next_slot = None
    for offset in range(max_days):
        candidate_date = search_after.date() + timedelta(days=offset)
        day_slots = _slots_for_local_date(db, service, prov, candidate_date, tz, service_mode=service_mode)
        for s in day_slots:
            if datetime.fromisoformat(s["start_time"]) >= search_after:
                next_slot = s
                break
        if next_slot is not None:
            break

    return {
        "success": True,
        "status": "ok",
        "timezone": tz_name,
        "service_id": str(service.id),
        "next_available": next_slot,
    }


def check_exact_time_tool(
    context: RuntimeContext,
    service_id: Union[int, str],
    start_time: str,
    service_mode: str = "in_call",
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Authoritatively evaluate one requested local start time and return nearest alternatives."""
    if db is None:
        return {"error": "Database session required for availability checking.", "success": False}
    service, prov, err = _resolve_scoped_service_and_provider(db, context, service_id)
    if err or not service or not prov:
        if isinstance(err, dict):
            return err
        return {"error": err or "Service or provider unavailable.", "success": False}
    service_mode = _normalize_service_mode(service_mode)
    tz, tz_name = _resolve_tenant_tz(db, context.tenant_id)

    try:
        requested = _parse_local_datetime_input(start_time, tz)
    except ValueError as exc:
        return {"error": str(exc), "status": "invalid_start_time", "success": False}

    day_slots = _slots_for_local_date(db, service, prov, requested.date(), tz, service_mode=service_mode)
    req_min = requested.replace(second=0, microsecond=0)
    exact_slot = None
    nearest_before = None
    nearest_after = None

    for s in day_slots:
        st = datetime.fromisoformat(s["start_time"]).replace(second=0, microsecond=0)
        if st == req_min:
            exact_slot = s
        elif st < req_min:
            nearest_before = s
        elif st > req_min and nearest_after is None:
            nearest_after = s

    # If no same-day after alternative, look up to 7 days ahead
    if nearest_after is None:
        for offset in range(1, 8):
            ahead_slots = _slots_for_local_date(
                db, service, prov, requested.date() + timedelta(days=offset), tz, service_mode=service_mode
            )
            if ahead_slots:
                nearest_after = ahead_slots[0]
                break

    return {
        "success": True,
        "status": "ok",
        "timezone": tz_name,
        "service_id": str(service.id),
        "requested_slot": requested.isoformat(),
        "available": exact_slot is not None,
        "exact_slot": exact_slot,
        "nearest_before": nearest_before,
        "nearest_after": nearest_after,
    }


_IN_TRANSIT_ARRIVAL_RE = re.compile(
    r"\b(?:running late|stuck in traffic|minutes late|mins late|on my way|be there in|eta|delayed|traffic)\b",
    re.IGNORECASE,
)
_PHYSICAL_PRESENCE_ARRIVAL_RE = re.compile(
    r"(?:i'm here|\bim here\b|\bhere now\b|\boutside\b|\bat the door\b|\bin the lobby\b|\barrived\b|\bbuzz me in\b)",
    re.IGNORECASE,
)


def _latest_user_message_text(context: RuntimeContext) -> str:
    """Return the latest customer/user message text from runtime_context.message_history."""
    for turn in reversed(getattr(context, "message_history", None) or []):
        if getattr(turn, "role", None) == "user" or getattr(turn, "source", None) == "client":
            return str(getattr(turn, "content", "") or "")
    return ""


def signal_customer_arrival_tool(
    context: RuntimeContext, note: Optional[str] = None, db: Optional[Session] = None,
) -> Dict[str, Any]:
    """An assistant's inference does not bind an SMS to a booking."""
    if db is None:
        return {"error":"Database session required.","success":False}
    if context.get_flag("is_simulation", False) or context.channel_type != "sms" or context.conversation_id is None:
        return {"error":"Arrival signaling is only permitted for live SMS conversations.","success":False}
    latest_user_text = _latest_user_message_text(context)
    if latest_user_text:
        from ..sms.arrival_service import is_future_signoff_non_arrival_phrase

        if is_future_signoff_non_arrival_phrase(latest_user_text):
            return {
                "success": False,
                "status": "not_arrived",
                "error": (
                    "Customer sent a future-tense or polite sign-off message, not a present-tense arrival. "
                    "Reply warmly and normally without signaling arrival."
                ),
            }
        if (
            _IN_TRANSIT_ARRIVAL_RE.search(latest_user_text)
            and not _PHYSICAL_PRESENCE_ARRIVAL_RE.search(latest_user_text)
        ):
            return {
                "success": False,
                "status": "not_arrived",
                "error": (
                    "Customer is running late / in transit, not yet physically arrived. "
                    "Reply warmly and normally without signaling arrival."
                ),
            }
    from ...models.sms_conversation import SmsConversation
    try:
        conv_id=int(context.conversation_id)
    except (TypeError,ValueError):
        return {"error":"Invalid conversation.","success":False}
    conversation=db.query(SmsConversation).filter(SmsConversation.id==conv_id,
        SmsConversation.tenant_id==context.tenant_id).first()
    if (conversation is None or conversation.provider_id != context.provider_id or
            (context.channel_account_id is not None and
             str(context.channel_account_id) != str(conversation.sms_account_id))):
        return {"error":"The conversation could not be verified.","success":False}
    from ...core.state_machine import BookingStatus
    from ...models.booking import Booking

    has_confirmed_booking = False
    if conversation.client_id is not None:
        has_confirmed_booking = (
            db.query(Booking.id)
            .filter(
                Booking.tenant_id == context.tenant_id,
                Booking.client_id == conversation.client_id,
                Booking.provider_id == context.provider_id,
                Booking.status == BookingStatus.CONFIRMED,
            )
            .first()
            is not None
        )
    if not has_confirmed_booking:
        return {
            "success": False,
            "status": "no_booking_yet",
            "error": (
                "This customer does not have a confirmed booking yet. "
                "Do not signal arrival; continue helping them book an appointment."
            ),
        }
    return {'success':False,'status':'needs_review',
            'error':'Staff must select the appointment before recording arrival.'}


_BOOKING_CONFLICT_STATUSES = frozenset({"unavailable", "conflict"})
_BOOKING_SUGGEST_SLOTS_STATUSES = frozenset({"unavailable", "conflict", "too_soon"})
_BOOKING_CONFLICT_GUIDANCE = (
    "That time is no longer available. Do not retry the same time; "
    "offer one of suggested_slots to the customer."
)
_BOOKING_TOO_SOON_GUIDANCE = (
    "That time is too soon or in the past. Do not retry it; "
    "offer one of suggested_slots to the customer."
)


def _fetch_nearby_open_slots(
    db: Session,
    context: RuntimeContext,
    *,
    service_id: Union[int, str],
    start_time: str,
    service_mode: str = "in_call",
    service_address: Optional[str] = None,
    limit: int = 5,
) -> List[Dict[str, Any]]:
    """Fetch up to ``limit`` nearby open slots in tenant local timezone around ``start_time``."""
    service, prov, err = _resolve_scoped_service_and_provider(db, context, service_id)
    if err or not service or not prov:
        return []

    from ...core.clock import tenant_now

    tz, _tz_name = _resolve_tenant_tz(db, context.tenant_id)
    now_local = tenant_now(context.tenant_id, db).astimezone(tz)

    raw = str(start_time or "").strip()
    try:
        norm = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        requested = datetime.fromisoformat(norm)
        if requested.tzinfo is None:
            requested = requested.replace(tzinfo=tz)
        else:
            requested = requested.astimezone(tz)
    except ValueError:
        requested = now_local

    day_slots = _slots_for_local_date(
        db,
        service,
        prov,
        requested.date(),
        tz,
        service_mode=service_mode,
        destination_address=service_address,
    )
    future_day_slots = [
        s for s in day_slots if datetime.fromisoformat(s["start_time"]) >= now_local
    ]
    future_day_slots.sort(
        key=lambda s: abs((datetime.fromisoformat(s["start_time"]) - requested).total_seconds())
    )
    suggested = future_day_slots[:limit]

    if len(suggested) < limit:
        for offset in range(1, 4):
            ahead_date = requested.date() + timedelta(days=offset)
            ahead_slots = _slots_for_local_date(
                db,
                service,
                prov,
                ahead_date,
                tz,
                service_mode=service_mode,
                destination_address=service_address,
            )
            for s in ahead_slots:
                if datetime.fromisoformat(s["start_time"]) >= now_local:
                    suggested.append(s)
                    if len(suggested) >= limit:
                        break
            if len(suggested) >= limit:
                break

    return suggested


def propose_booking_tool(
    context: RuntimeContext,
    service_id: int,
    start_time: str,
    service_mode: str = "in_call",
    client_name: Optional[str] = None,
    service_address: Optional[str] = None,
    notes: Optional[str] = None,
    location_id: Optional[int] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Conversational SMS booking tool (server-enforced scoping).

    In draft/two-stage mode: creates a short-lived SmsBookingProposal awaiting explicit
    customer confirmation on a subsequent turn.
    In autopilot mode (when context flag ``auto_confirm_in_autopilot`` is True):
    requires live availability tool evidence in the current turn, then proposes and
    immediately confirms the booking atomically (still failing closed on deposits,
    management approval, or slot conflicts).
    """
    if db is None:
        return {"error": "Database session required for booking proposals.", "success": False}

    if context.get_flag("is_simulation", False):
        return {
            "error": "Booking proposals are disabled in simulation mode.",
            "success": False,
        }

    if context.channel_type != "sms":
        return {
            "error": "propose_booking is only permitted for live SMS conversations.",
            "success": False,
        }

    if context.provider_id is None or context.conversation_id is None:
        return {
            "error": "Server-bound provider_id and conversation_id are required for booking proposals.",
            "success": False,
        }

    try:
        conversation_id_int = int(context.conversation_id)
    except (TypeError, ValueError):
        return {
            "error": "conversation_id must be a valid integer SMS conversation ID.",
            "success": False,
        }

    sms_account_id_int: Optional[int] = None
    if context.channel_account_id is not None:
        try:
            sms_account_id_int = int(context.channel_account_id)
        except (TypeError, ValueError):
            sms_account_id_int = None

    turn_ref = context.get_flag("turn_ref")
    if not turn_ref or not str(turn_ref).strip():
        return {
            "error": "Server-bound turn_ref is required for booking proposals.",
            "success": False,
        }

    auto_confirm = bool(context.get_flag("auto_confirm_in_autopilot", False))
    if auto_confirm:
        has_live_availability = any(
            exec_rec.success and exec_rec.tool_name in AVAILABILITY_EVIDENCE_TOOL_NAMES
            for exec_rec in (context.tool_executions or [])
        )
        if not has_live_availability:
            return {
                "success": False,
                "error": (
                    "Live availability must be checked with an availability tool "
                    "(e.g. check_exact_time, get_times_today, check_availability) before booking."
                ),
            }

    try:
        service_id_int = int(str(service_id).strip())
    except (TypeError, ValueError):
        return {
            "error": f"Invalid service_id: {service_id}",
            "status": "service_not_found",
            "available_services": _list_tenant_active_services(db, context.tenant_id),
            "hint": "Use one of these valid service_ids or call list_booking_services().",
            "success": False,
        }

    normalized_mode = _normalize_service_mode(service_mode)

    from ..booking.conversational_booking_service import (
        confirm_sms_booking_proposal,
        propose_sms_booking,
    )

    proposal_result = propose_sms_booking(
        db=db,
        tenant_id=context.tenant_id,
        provider_id=context.provider_id,
        conversation_id=conversation_id_int,
        service_id=service_id_int,
        start_time_iso=str(start_time),
        created_turn_ref=str(turn_ref),
        service_mode=normalized_mode,
        client_name=client_name,
        service_address=service_address,
        notes=notes,
        location_id=int(location_id) if location_id is not None else None,
        sms_account_id=sms_account_id_int,
    )

    if auto_confirm and proposal_result.get("success") and proposal_result.get("proposal_id"):
        confirm_result = confirm_sms_booking_proposal(
            db=db,
            tenant_id=context.tenant_id,
            provider_id=context.provider_id,
            conversation_id=conversation_id_int,
            proposal_id=int(proposal_result["proposal_id"]),
            current_turn_ref=str(turn_ref),
            require_cross_turn=False,
        )
        if confirm_result.get("success"):
            return {
                "success": True,
                "status": "confirmed",
                "auto_confirmed": True,
                "proposal_id": proposal_result["proposal_id"],
                "booking_id": confirm_result.get("booking_id"),
                "service_name": proposal_result.get("service_name"),
                "provider_name": proposal_result.get("provider_name"),
                "start_time_local": proposal_result.get("start_time_local"),
                "service_mode": proposal_result.get("service_mode"),
                "confirmation_sms_enqueued": bool(
                    confirm_result.get("confirmation_sms_enqueued", False)
                ),
            }
        # Propagate escalation or conflict cleanly
        conflict_payload: Dict[str, Any] = {
            "success": False,
            "status": confirm_result.get("status", "failed"),
            "requires_escalation": bool(confirm_result.get("requires_escalation", False)),
            "escalation_reason": confirm_result.get("escalation_reason"),
            "error": confirm_result.get("error", "Booking confirmation failed."),
        }
        if str(confirm_result.get("status") or "").lower() in _BOOKING_SUGGEST_SLOTS_STATUSES:
            conflict_payload["suggested_slots"] = _fetch_nearby_open_slots(
                db,
                context,
                service_id=service_id_int,
                start_time=start_time,
                service_mode=normalized_mode,
                service_address=service_address,
            )
            conflict_payload["guidance"] = (
                _BOOKING_TOO_SOON_GUIDANCE
                if str(confirm_result.get("status") or "").lower() == "too_soon"
                else _BOOKING_CONFLICT_GUIDANCE
            )
        return conflict_payload

    if (
        not proposal_result.get("success")
        and str(proposal_result.get("status") or "").lower() in _BOOKING_SUGGEST_SLOTS_STATUSES
    ):
        status_lower = str(proposal_result.get("status") or "").lower()
        enriched = dict(proposal_result)
        enriched["suggested_slots"] = _fetch_nearby_open_slots(
            db,
            context,
            service_id=service_id_int,
            start_time=start_time,
            service_mode=normalized_mode,
            service_address=service_address,
        )
        enriched["guidance"] = (
            _BOOKING_TOO_SOON_GUIDANCE
            if status_lower == "too_soon"
            else _BOOKING_CONFLICT_GUIDANCE
        )
        return enriched

    return proposal_result


# ===========================================================================
# Tool Execution Engine with Scoping Guardrails
# ===========================================================================

def send_ai_photos_tool(
    context: RuntimeContext,
    photo_ids: Optional[List[int]] = None,
    max_photos: int = 1,
    caption: Optional[str] = None,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Send approved (ok_to_share=True) AI Photo Gallery images as MMS on the active SMS conversation."""
    if db is None:
        return {"error": "Database session required for sending photos.", "success": False}
    if context.get_flag("is_simulation", False):
        return {"error": "Photo sending is disabled in simulation mode.", "success": False}
    if context.channel_type != "sms" or context.conversation_id is None:
        return {
            "error": "send_ai_photos is only permitted for live SMS conversations.",
            "success": False,
        }

    from sqlalchemy import or_
    from ...models.operational_settings import AiPhotoAsset, TenantOperationalSettings
    from ...models.sms_account import SmsAccount
    from ...models.sms_conversation import SmsConversation
    from ..sms.operations_service import resolve_mms_media_path
    from ..sms.outbound_service import enqueue_outbound_message_transactional

    try:
        conv_id = int(context.conversation_id)
    except (TypeError, ValueError):
        return {"error": "Invalid conversation_id.", "success": False}

    conv = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.id == conv_id,
            SmsConversation.tenant_id == context.tenant_id,
        )
        .first()
    )
    if conv is None:
        return {"error": "SMS conversation not found in active tenant.", "success": False}

    sms_account = (
        db.query(SmsAccount)
        .filter(
            SmsAccount.id == conv.sms_account_id,
            SmsAccount.tenant_id == context.tenant_id,
        )
        .first()
        if conv.sms_account_id
        else None
    )

    try:
        limit_n = max(1, min(3, int(max_photos or 1)))
    except (TypeError, ValueError):
        limit_n = 1

    query = db.query(AiPhotoAsset).filter(
        AiPhotoAsset.tenant_id == context.tenant_id,
        AiPhotoAsset.ok_to_share.is_(True),
    )
    if context.provider_id is not None:
        query = query.filter(
            or_(
                AiPhotoAsset.provider_id == context.provider_id,
                AiPhotoAsset.provider_id.is_(None),
            )
        )
    if photo_ids:
        clean_ids: List[int] = []
        for raw_id in photo_ids:
            try:
                clean_ids.append(int(raw_id))
            except (TypeError, ValueError):
                continue
        if clean_ids:
            query = query.filter(AiPhotoAsset.id.in_(clean_ids))

    candidates = (
        query.order_by(AiPhotoAsset.created_at.desc(), AiPhotoAsset.id.desc())
        .limit(limit_n)
        .all()
    )
    if not candidates:
        return {
            "success": False,
            "error": "No shareable photos are approved in the gallery.",
        }

    selected: List[AiPhotoAsset] = []
    attachments: List[Dict[str, str]] = []
    for asset in candidates:
        try:
            resolved = resolve_mms_media_path(asset.file_path)
            if not resolved.is_file():
                continue
        except ValueError:
            continue
        selected.append(asset)
        attachments.append(
            {
                "media_rel_path": asset.file_path,
                "content_type": asset.content_type,
                "filename": asset.filename,
            }
        )

    if not attachments:
        return {
            "success": False,
            "error": "No valid shareable photo files are available.",
        }

    op_cfg = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == context.tenant_id)
        .first()
    )
    training_mode = bool(op_cfg and op_cfg.training_mode_enabled)
    is_autopilot = (
        sms_account is not None
        and getattr(sms_account, "ai_mode", "draft") == "autopilot"
        and not training_mode
        and bool(sms_account.is_enabled)
        and not bool(getattr(conv, "is_blocked", False))
    )
    outbound_status = "queued" if is_autopilot else "draft"

    # Use a distinct customer_turn_ref (or None) so the AI's text reply for this turn is NOT deduplicated.
    base_turn_ref = context.get_flag("customer_turn_ref", None)
    photo_turn_ref = f"{base_turn_ref}:photos" if base_turn_ref else None

    clean_caption = str(caption or "").strip()[:500]
    try:
        msg = enqueue_outbound_message_transactional(
            db,
            account=sms_account,
            conversation=conv,
            body=clean_caption,
            author_type="ai",
            status=outbound_status,
            customer_turn_ref=photo_turn_ref,
            ai_metadata={
                "attachments": attachments,
                "source_tool": "send_ai_photos",
                "photo_ids": [p.id for p in selected],
            },
        )
    except ValueError as exc:
        return {"success": False, "error": str(exc)}

    return {
        "success": True,
        "sent_count": len(selected),
        "photo_ids": [p.id for p in selected],
        "message_id": msg.id,
        "status": msg.status,
    }


class AssistantToolEngine:
    """Execution engine that executes tool calls with server-enforced scoping."""

    def __init__(self, allow_booking_mutations: bool = False) -> None:
        self._allow_booking_mutations = bool(allow_booking_mutations)
        self._handlers: Dict[str, Callable[..., Any]] = {
            "check_availability": check_availability_tool,
            "quote_travel": quote_travel_tool,
            "service_lookup": service_lookup_tool,
            "provider_lookup": provider_lookup_tool,
            "address_validation": address_validation_tool,
            "get_current_time": get_current_time_tool,
            "list_booking_services": list_booking_services_tool,
            "get_times_today": get_times_today_tool,
            "get_times_tomorrow": get_times_tomorrow_tool,
            "get_next_available": get_next_available_tool,
            "check_exact_time": check_exact_time_tool,
        }
        if self._allow_booking_mutations:
            self._handlers["propose_booking"] = propose_booking_tool
            self._handlers["signal_customer_arrival"] = signal_customer_arrival_tool
            self._handlers["send_ai_photos"] = send_ai_photos_tool

    def execute_tool(
        self,
        tool_name: Any,
        arguments: Any = None,
        context: Optional[RuntimeContext] = None,
        db: Optional[Session] = None,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """Execute a tool with server-enforced tenant and provider isolation.

        Supports both instance and classmethod calls, and both (tool_name, args, context, db)
        and (db, tool_name, args, context) argument patterns.
        """
        if not isinstance(self, AssistantToolEngine):
            # Called as AssistantToolEngine.execute_tool(...) without instantiation
            engine = AssistantToolEngine()
            # If first arg is a db session: (db, tool_name, args, context)
            if hasattr(self, "query") or hasattr(self, "execute"):
                return engine._execute_tool_internal(
                    tool_name=str(tool_name),
                    arguments=arguments if isinstance(arguments, dict) else {},
                    context=context,
                    db=self,
                )
            else:
                return engine._execute_tool_internal(
                    tool_name=str(self),
                    arguments=tool_name if isinstance(tool_name, dict) else {},
                    context=arguments,
                    db=context if hasattr(context, "query") else db,
                )

        # Instance call: check if first arg was db
        if hasattr(tool_name, "query") or hasattr(tool_name, "execute"):
            return self._execute_tool_internal(
                tool_name=str(arguments),
                arguments=context if isinstance(context, dict) else {},
                context=db,
                db=tool_name,
            )

        return self._execute_tool_internal(
            tool_name=str(tool_name),
            arguments=arguments if isinstance(arguments, dict) else {},
            context=context,
            db=db,
        )

    def _execute_tool_internal(
        self,
        tool_name: str,
        arguments: Dict[str, Any],
        context: Optional[RuntimeContext],
        db: Optional[Session] = None,
    ) -> Dict[str, Any]:
        if context is None:
            return {"error": "RuntimeContext is required for tool execution.", "success": False}
        # 1. Allowlist verification
        if tool_name not in ALLOWED_TOOL_NAMES or tool_name not in self._handlers:
            err = f"Tool '{tool_name}' is not in the approved tool allowlist."
            logger.warning("Disallowed tool execution attempt: %s", tool_name)
            context.add_tool_execution(
                tool_name=tool_name,
                arguments=arguments,
                result={"error": err},
                success=False,
                error=err,
            )
            return {"error": err, "success": False}

        # 2. Strict Parameter Sanitization: Strip client/model-supplied scoping IDs
        clean_args = dict(arguments)
        stripped_params = []
        for forbidden_key in FORBIDDEN_SCOPING_KEYS:
            if forbidden_key in clean_args:
                stripped_params.append(forbidden_key)
                clean_args.pop(forbidden_key, None)

        if stripped_params:
            logger.warning(
                "Model attempted to specify forbidden scoping parameters %s. Server-enforced values will be used.",
                stripped_params,
            )
            context.set_flag("attempted_scoping_override", True)

        # 3. Validate arguments against handler signature (excluding server-injected context/db)
        handler = self._handlers[tool_name]
        sig = inspect.signature(handler)
        server_injected = {"context", "db"}
        has_var_keyword = any(
            param.kind == inspect.Parameter.VAR_KEYWORD
            for param in sig.parameters.values()
        )
        accepted_params = [
            name
            for name, param in sig.parameters.items()
            if name not in server_injected
            and param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
        ]
        required_params = [
            name
            for name, param in sig.parameters.items()
            if name not in server_injected
            and param.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            and param.default is inspect.Parameter.empty
        ]
        accepted_set = set(accepted_params)
        unexpected_args = sorted(
            k
            for k in clean_args.keys()
            if k in server_injected or (not has_var_keyword and k not in accepted_set)
        )
        missing_args = [name for name in required_params if name not in clean_args]

        if unexpected_args or missing_args:
            parts: List[str] = []
            if unexpected_args:
                parts.append(
                    f"Unexpected argument(s) for '{tool_name}': {', '.join(unexpected_args)}."
                )
            if missing_args:
                parts.append(
                    f"Missing required argument(s) for '{tool_name}': {', '.join(missing_args)}."
                )
            if tool_name == "check_availability" and "start_time" in unexpected_args:
                parts.append(
                    "Pass start_date and end_date (YYYY-MM-DD) to check_availability, "
                    "or call check_exact_time to check a specific start_time."
                )
            err_msg = " ".join(parts)
            logger.warning(
                "Invalid arguments for tool %s: unexpected=%s missing=%s",
                tool_name,
                unexpected_args,
                missing_args,
            )
            error_result: Dict[str, Any] = {
                "success": False,
                "error": err_msg,
                "accepted_parameters": accepted_params,
                "required_parameters": required_params,
            }
            context.add_tool_execution(
                tool_name=tool_name,
                arguments=clean_args,
                result=error_result,
                success=False,
                error=err_msg,
            )
            return error_result

        # 4. Dispatch to handler with authoritative context and db session
        try:
            result = handler(context=context, db=db, **clean_args)
            success = result.get("success", True) if isinstance(result, dict) else True
            err_msg = result.get("error") if isinstance(result, dict) else None

            context.add_tool_execution(
                tool_name=tool_name,
                arguments=clean_args,
                result=result,
                success=success,
                error=err_msg,
            )
            return result
        except Exception as exc:
            logger.exception("Error executing tool %s: %s", tool_name, exc)
            err_str = f"Execution error in {tool_name}: {exc}"
            context.add_tool_execution(
                tool_name=tool_name,
                arguments=clean_args,
                result={"error": err_str},
                success=False,
                error=err_str,
            )
            return {"error": err_str, "success": False}


# ===========================================================================
# OpenAI-Compatible Tool Definitions (No tenant_id or provider_id parameters)
# ===========================================================================

ASSISTANT_TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "check_availability",
            "description": "Check real-time appointment availability slots for a service between start_date and end_date. Pass start_date and end_date (YYYY-MM-DD); for a specific start_time, use check_exact_time.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {
                        "type": "integer",
                        "description": "The ID of the service to check.",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Start date in YYYY-MM-DD format.",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date in YYYY-MM-DD format (maximum 7 days from start_date).",
                    },
                    "service_mode": {
                        "type": "string",
                        "enum": ["in_call", "out_call"],
                        "default": "in_call",
                        "description": "In-clinic (in_call) or mobile travel (out_call).",
                    },
                    "destination_address": {
                        "type": "string",
                        "description": "Client destination street address (required for out_call mode).",
                    },
                },
                "required": ["service_id", "start_date", "end_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "quote_travel",
            "description": "Calculate commercial travel fee and road distance for mobile/out-call services.",
            "parameters": {
                "type": "object",
                "properties": {
                    "origin_location_id": {
                        "type": "integer",
                        "description": "Base operating location ID.",
                    },
                    "destination_address": {
                        "type": "string",
                        "description": "Client street address or suburb.",
                    },
                },
                "required": ["origin_location_id", "destination_address"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "service_lookup",
            "description": "Look up active services, prices, and durations offered by this business.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id_or_slug": {
                        "type": "string",
                        "description": "Service ID (e.g. '12') or search term (e.g. 'haircut', 'facial').",
                    },
                },
                "required": ["service_id_or_slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "provider_lookup",
            "description": "Look up active providers, bios, specialties, and travel parameters.",
            "parameters": {
                "type": "object",
                "properties": {
                    "provider_id_or_slug": {
                        "type": "string",
                        "description": "Provider ID or provider name.",
                    },
                },
                "required": ["provider_id_or_slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "address_validation",
            "description": "Validate an address, suburb, or postcode and resolve coordinates.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Address string, Australian suburb name, or 4-digit postcode.",
                    },
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_current_time",
            "description": "Return the current local business date, time, weekday, and timezone.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_booking_services",
            "description": "List all active customer-visible services available to book, with exact service IDs, durations, and prices.",
            "parameters": {
                "type": "object",
                "properties": {},
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_times_today",
            "description": "Return open appointment start and end times remaining today for one exact service ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {
                        "type": "string",
                        "description": "The exact service ID to check.",
                    },
                    "service_mode": {
                        "type": "string",
                        "enum": ["in_call", "out_call"],
                        "default": "in_call",
                    },
                },
                "required": ["service_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_times_tomorrow",
            "description": "Return open appointment start and end times tomorrow for one exact service ID.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {
                        "type": "string",
                        "description": "The exact service ID to check.",
                    },
                    "service_mode": {
                        "type": "string",
                        "enum": ["in_call", "out_call"],
                        "default": "in_call",
                    },
                },
                "required": ["service_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_next_available",
            "description": "Return the next available appointment slot for one exact service ID, optionally after an ISO-8601 timestamp.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {
                        "type": "string",
                        "description": "The exact service ID to check.",
                    },
                    "after": {
                        "type": ["string", "null"],
                        "description": "Optional ISO-8601 timestamp to search after.",
                    },
                    "service_mode": {
                        "type": "string",
                        "enum": ["in_call", "out_call"],
                        "default": "in_call",
                    },
                },
                "required": ["service_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_exact_time",
            "description": "Authoritatively check one exact requested local appointment start time for a service, returning exact availability and nearest alternatives.",
            "parameters": {
                "type": "object",
                "properties": {
                    "service_id": {
                        "type": "string",
                        "description": "The exact service ID to check.",
                    },
                    "start_time": {
                        "type": "string",
                        "description": (
                            "Requested start time. Use 24-hour ISO-8601 time with timezone offset "
                            "(e.g., 1:30 PM = 13:30:00+11:00, 11:20 PM = 23:20:00+11:00 — never 01:30 for 1:30 PM)."
                        ),
                    },
                    "service_mode": {
                        "type": "string",
                        "enum": ["in_call", "out_call"],
                        "default": "in_call",
                    },
                },
                "required": ["service_id", "start_time"],
            },
        },
    },
]


SIGNAL_CUSTOMER_ARRIVAL_TOOL_DEFINITION: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "signal_customer_arrival",
        "description": (
            "Request staff review ONLY when the customer explicitly states they are physically present right now "
            "(e.g., outside, at the door, in the lobby, or arrived) and the SMS cannot be bound to a specific appointment. "
            "NEVER call this for customers who are running late, stuck in traffic, on their way, giving an ETA update, or rescheduling."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "note": {
                    "type": "string",
                    "description": "Optional brief arrival note (e.g. waiting outside).",
                },
            },
            "required": [],
        },
    },
}


PROPOSE_BOOKING_TOOL_DEFINITION: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "propose_booking",
        "description": (
            "Create a booking for a live-verified available appointment slot. "
            "In autopilot mode, immediately confirms the booking after verifying live availability "
            "(unless deposit or management approval requires staff review). "
            "In draft mode, records a Stage 1 proposal awaiting customer confirmation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "service_id": {
                    "type": "integer",
                    "description": "The ID of the service to propose.",
                },
                "start_time": {
                    "type": "string",
                    "description": (
                        "Proposed appointment start time. Use 24-hour ISO-8601 time with timezone offset "
                        "(e.g., 1:30 PM = 13:30:00+11:00, 11:20 PM = 23:20:00+11:00 — never 01:30 for 1:30 PM)."
                    ),
                },
                "service_mode": {
                    "type": "string",
                    "enum": ["in_call", "out_call"],
                    "default": "in_call",
                    "description": "In-clinic (in_call) or mobile travel (out_call).",
                },
                "client_name": {
                    "type": "string",
                    "description": "Optional customer name for the booking.",
                },
                "service_address": {
                    "type": "string",
                    "description": "Customer street address (required for out_call mode).",
                },
                "notes": {
                    "type": "string",
                    "description": "Optional special requests or booking notes.",
                },
                "location_id": {
                    "type": "integer",
                    "description": "Optional clinic location ID for in_call appointments.",
                },
            },
            "required": ["service_id", "start_time"],
        },
    },
}


SEND_AI_PHOTOS_TOOL_DEFINITION: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "send_ai_photos",
        "description": (
            "Send one or more approved (ok_to_share=True) gallery photos to the customer via MMS "
            "on this live SMS conversation."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "photo_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "Optional specific gallery photo IDs to send.",
                },
                "max_photos": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 3,
                    "default": 1,
                    "description": "Maximum number of approved photos to send (1 to 3).",
                },
                "caption": {
                    "type": "string",
                    "description": "Optional short caption to accompany the MMS photos.",
                },
            },
            "required": [],
        },
    },
}


def get_assistant_tool_definitions(allow_booking_mutations: bool = False) -> List[Dict[str, Any]]:
    """Return OpenAI-compatible function calling schemas for the assistant tools."""
    defs = list(ASSISTANT_TOOL_DEFINITIONS)
    if allow_booking_mutations:
        defs.append(PROPOSE_BOOKING_TOOL_DEFINITION)
        defs.append(SIGNAL_CUSTOMER_ARRIVAL_TOOL_DEFINITION)
        defs.append(SEND_AI_PHOTOS_TOOL_DEFINITION)
    return defs
