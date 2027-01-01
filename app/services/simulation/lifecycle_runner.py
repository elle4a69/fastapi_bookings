"""Continuous LLM-Driven Lifecycle Runner for the Simulation Harness.

Advances sandbox tenants' virtual clocks, spawns ACMA fictional-range AU mobile
clients driven by real OpenAI persona replies (fail-closed — zero synthetic
template fallbacks), injects inbound SMS through the real webhook pipeline,
and executes all real backend lifecycle workers (AI orchestrator, outbox,
reminders, arrival lifecycle, repeated arrival alerts, and appointment
workflow monitor) scoped strictly to the sandbox tenant inside
``virtual_clock_context``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import random
import secrets
from typing import Any, Dict, List, Optional

from sqlalchemy import func, or_
from sqlalchemy.orm import Session
from starlette.requests import Request

from ...core.clock import set_cached_sandbox_clock, virtual_clock_context
from ...core.config import settings
from ...core.state_machine import BookingStatus
from ...db.database import SessionLocal
from ...models import (
    AddOn,
    Booking,
    BookingEvent,
    BookingEventType,
    Service,
    ServiceAddOn,
    ServiceProvider,
    SimulationActor,
    SimulationEvent,
    SimulationSession,
    SmsAccount,
    SmsArrivalSession,
    SmsConversation,
    SmsConversationEvent,
    SmsMessage,
    Tenant,
    User,
)
from ...models.appointment_workflow import AppointmentWorkflowCase
from ...models.simulation import DEFAULT_BEHAVIOR_WEIGHTS
from ..booking.appointment_workflow_service import process_appointment_workflow_tick
from ..sms.ai_orchestrator import process_pending_sms_ai_jobs
from ..sms.arrival_service import (
    _effective_room_end,
    acknowledge_arrival,
    acknowledge_booking_end_warning,
    close_arrival_session,
    create_staff_arrival_message,
    find_in_room_arrival_session,
    process_arrival_lifecycle_tick,
    process_repeated_arrival_alerts,
)
from ..sms.booking_notification_service import process_due_booking_reminders
from ..sms.bootcamp import PERSONAS
from ..sms.bootcamp_service import generate_bootcamp_persona_reply
from ..sms.inbound_service import process_inbound_webhook
from ..sms.outbox_worker import process_pending_sms_outbound_jobs

logger = logging.getLogger(__name__)

TERMINAL_ACTOR_STAGES = frozenset({"completed", "cancelled", "no_show", "abandoned"})
DEFAULT_TICK_LEASE_SECONDS = 120
MAX_WALL_DELTA_SECONDS = 10.0
ARRIVAL_CHECKIN_PHRASES = (
    "Hi, I'm here!",
    "I'm outside now",
    "Hey, I've arrived",
    "I'm parked outside",
)


class SimulationLeaseConflictError(RuntimeError):
    """Raised when another worker or request already holds the simulation tick lease."""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def is_tick_lease_active(
    session: SimulationSession,
    *,
    now_wall: Optional[datetime] = None,
) -> bool:
    """Return True if the session currently has an unexpired DB tick lease."""
    if session.tick_locked_until is None:
        return False
    ref = _as_utc(now_wall or datetime.now(timezone.utc))
    return _as_utc(session.tick_locked_until) > ref


def acquire_simulation_lease(
    db: Session,
    session_id: int,
    *,
    lease_seconds: int = DEFAULT_TICK_LEASE_SECONDS,
    now_wall: Optional[datetime] = None,
) -> Optional[str]:
    """Atomically claim the per-session tick lease via conditional UPDATE.

    Uses ``synchronize_session=False`` so both PostgreSQL and SQLite enforce
    single-owner execution across multiple workers and concurrent API requests.
    Returns the lease token on success, or ``None`` if already leased.
    """
    ref = _as_utc(now_wall or datetime.now(timezone.utc))
    lease_token = f"simlease_{secrets.token_hex(12)}"
    lease_until = ref + timedelta(seconds=lease_seconds)

    updated = (
        db.query(SimulationSession)
        .filter(
            SimulationSession.id == session_id,
            or_(
                SimulationSession.tick_locked_until.is_(None),
                SimulationSession.tick_locked_until <= ref,
            ),
        )
        .update(
            {
                SimulationSession.tick_locked_until: lease_until,
                SimulationSession.tick_lease_token: lease_token,
            },
            synchronize_session=False,
        )
    )
    db.commit()
    if updated == 1:
        return lease_token
    return None


def release_simulation_lease(
    db: Session,
    session_id: int,
    lease_token: str,
) -> None:
    """Release a held simulation tick lease if the token still matches."""
    def _do_release() -> None:
        db.query(SimulationSession).filter(
            SimulationSession.id == session_id,
            SimulationSession.tick_lease_token == lease_token,
        ).update(
            {
                SimulationSession.tick_locked_until: None,
                SimulationSession.tick_lease_token: None,
            },
            synchronize_session=False,
        )
        db.commit()

    try:
        if not db.is_active:
            db.rollback()
        _do_release()
    except Exception:
        db.rollback()
        _do_release()


def record_simulation_event(
    db: Session,
    session: SimulationSession,
    *,
    category: str,
    summary: str,
    level: str = "info",
    actor_id: Optional[int] = None,
    details: Optional[Dict[str, Any]] = None,
    virtual_at: Optional[datetime] = None,
) -> SimulationEvent:
    """Append a structured event row to ``simulation_events``."""
    v_at = _as_utc(virtual_at or session.virtual_now)
    ev = SimulationEvent(
        tenant_id=session.tenant_id,
        session_id=session.id,
        actor_id=actor_id,
        virtual_at=v_at,
        wall_at=datetime.now(timezone.utc),
        level=level,
        category=category,
        summary=str(summary)[:500],
        details_json=details,
    )
    db.add(ev)
    return ev


def _record_error(
    db: Session,
    session: SimulationSession,
    *,
    stage_name: str,
    exc: Exception,
    actor_id: Optional[int] = None,
) -> SimulationEvent:
    """Surface a real runtime error into ``simulation_events`` and session counters."""
    err_msg = f"{stage_name}: {type(exc).__name__}: {exc}"
    logger.warning("Simulation error on tenant_id=%s: %s", session.tenant_id, err_msg)
    session.total_errors = int(session.total_errors or 0) + 1
    session.last_error = err_msg[:2000]
    return record_simulation_event(
        db,
        session,
        level="error",
        category="error",
        summary=err_msg[:500],
        actor_id=actor_id,
        details={"stage": stage_name, "error_type": type(exc).__name__, "message": str(exc)},
    )


def _handle_tick_stage_error(
    db: Session,
    session: SimulationSession,
    *,
    stage_name: str,
    exc: Exception,
    actor_id: Optional[int] = None,
    extra_details: Optional[Dict[str, Any]] = None,
    extra_summary: Optional[str] = None,
) -> bool:
    """Rollback a failed tick stage, record the error, and handle closed-loop incident creation.

    Returns ``True`` when autonomous closed-loop mode handled the failure and
    the current tick must abort immediately (skipping downstream stages and
    auto-checkpointing).
    """
    db.rollback()
    if bool(getattr(session, "autonomous_closed_loop", False)):
        from .repair_service import handle_closed_loop_tick_error

        handle_closed_loop_tick_error(
            db,
            session,
            stage_name=stage_name,
            exc=exc,
            record_error_fn=_record_error,
            actor_id=actor_id,
            extra_details=extra_details,
            extra_summary=extra_summary,
        )
        return True

    _record_error(db, session, stage_name=stage_name, exc=exc, actor_id=actor_id)
    db.commit()
    return False


def _build_synthetic_webhook_request(
    *,
    sender: str,
    to: str,
    message: str,
    received_at: datetime,
    message_id: str,
) -> Request:
    """Construct a real Starlette Request for ``FakeTransportAdapter.parse_inbound``."""
    payload_bytes = json.dumps(
        {
            "sender": sender,
            "to": to,
            "message": message,
            "received_at": _as_utc(received_at).isoformat(),
            "message_id": message_id,
        }
    ).encode("utf-8")

    delivered = False

    async def _receive() -> Dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": payload_bytes, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/webhooks/sms/simulator",
        "raw_path": b"/api/webhooks/sms/simulator",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 0),
        "server": ("localhost", 7080),
    }
    return Request(scope, _receive)


def _allocate_acma_phone(db: Session, session_id: int) -> str:
    """Allocate an unused ACMA fictional AU mobile (+61491570001..+61491570999)."""
    used = {
        row[0]
        for row in db.query(SimulationActor.phone)
        .filter(SimulationActor.session_id == session_id)
        .all()
    }
    session_row = (
        db.query(SimulationSession.tenant_id)
        .filter(SimulationSession.id == session_id)
        .first()
    )
    if session_row and session_row[0] is not None:
        used.update(
            row[0]
            for row in db.query(SmsAccount.sender_address)
            .filter(
                SmsAccount.tenant_id == session_row[0],
                SmsAccount.sender_address.isnot(None),
            )
            .all()
            if row and row[0]
        )
    for n in range(1, 1000):
        candidate = f"+61491570{n:03d}"
        if candidate not in used:
            return candidate
    raise RuntimeError("Exhausted ACMA fictional mobile pool (+61491570001..+61491570999).")


def _pick_behavior_profile(weights: Optional[Dict[str, Any]]) -> str:
    raw = dict(DEFAULT_BEHAVIOR_WEIGHTS)
    if isinstance(weights, dict):
        for k in raw:
            if k in weights and isinstance(weights[k], (int, float)) and weights[k] >= 0:
                raw[k] = int(weights[k])
    keys = list(raw.keys())
    vals = [max(0, int(raw[k])) for k in keys]
    if sum(vals) <= 0:
        return "on_time"
    return random.choices(keys, weights=vals, k=1)[0]


def _persona_by_key(persona_key: str) -> Dict[str, str]:
    for p in PERSONAS:
        if p["id"] == persona_key:
            return p
    return PERSONAS[0]


def _deterministic_rng(seed_material: str) -> random.Random:
    """Build a cross-process deterministic PRNG from ``seed_material``."""
    digest = hashlib.sha256(seed_material.encode("utf-8")).digest()
    return random.Random(int.from_bytes(digest[:8], "big"))


def _format_price(price: Optional[float]) -> Optional[str]:
    if price is None:
        return None
    val = float(price)
    return f"${int(val)}" if val.is_integer() else f"${val:.2f}"


def _format_target_service_summary(target_service: Dict[str, Any]) -> str:
    name = str(target_service.get("name") or "").strip()
    details: List[str] = []
    duration = target_service.get("duration")
    if duration:
        details.append(f"{int(duration)} mins")
    price_str = _format_price(target_service.get("price"))
    if price_str:
        details.append(price_str)
    mode = str(target_service.get("service_mode") or "").strip().lower()
    if mode == "outcall":
        details.append("out-call")
    elif mode == "incall":
        details.append("in-call")
    base = f"{name} ({', '.join(details)})" if details else name
    addon = target_service.get("addon")
    if isinstance(addon, dict) and addon.get("name"):
        addon_bits: List[str] = []
        if addon.get("duration"):
            addon_bits.append(f"+{int(addon['duration'])} mins")
        addon_price = _format_price(addon.get("price"))
        if addon_price:
            addon_bits.append(addon_price)
        addon_desc = (
            f"{addon['name']} ({', '.join(addon_bits)})"
            if addon_bits
            else str(addon["name"])
        )
        return f"{base} with add-on {addon_desc}"
    return base


def _get_tenant_active_services_with_addons(
    db: Session,
    tenant_id: int,
    provider_id: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Return ALL active services (ordered deterministically by ``Service.id``) and their active add-ons."""
    services: List[Service] = []
    if provider_id is not None:
        services = (
            db.query(Service)
            .join(ServiceProvider, ServiceProvider.service_id == Service.id)
            .filter(
                Service.tenant_id == tenant_id,
                Service.active.is_(True),
                Service.deleted_at.is_(None),
                ServiceProvider.provider_id == provider_id,
                ServiceProvider.tenant_id == tenant_id,
            )
            .order_by(Service.id.asc())
            .all()
        )
    if not services:
        services = (
            db.query(Service)
            .filter(
                Service.tenant_id == tenant_id,
                Service.active.is_(True),
                Service.deleted_at.is_(None),
            )
            .order_by(Service.id.asc())
            .all()
        )
    if not services:
        return []

    service_ids = [svc.id for svc in services]
    addon_rows = (
        db.query(ServiceAddOn.service_id, AddOn)
        .join(AddOn, AddOn.id == ServiceAddOn.add_on_id)
        .filter(
            ServiceAddOn.tenant_id == tenant_id,
            ServiceAddOn.service_id.in_(service_ids),
            AddOn.tenant_id == tenant_id,
            AddOn.active.is_(True),
        )
        .order_by(AddOn.id.asc())
        .all()
    )
    addons_by_service: Dict[int, List[Dict[str, Any]]] = {}
    for svc_id, addon in addon_rows:
        addon_name = str(addon.name or "").strip()
        if not addon_name:
            continue
        addons_by_service.setdefault(int(svc_id), []).append(
            {
                "add_on_id": int(addon.id),
                "name": addon_name,
                "duration": int(addon.duration or 0),
                "price": float(addon.price) if addon.price is not None else None,
            }
        )

    catalog: List[Dict[str, Any]] = []
    for svc in services:
        svc_name = str(svc.name or "").strip()
        if not svc_name:
            continue
        catalog.append(
            {
                "service_id": int(svc.id),
                "name": svc_name,
                "duration": int(svc.duration or 0),
                "price": float(svc.price) if svc.price is not None else None,
                "allow_in_call": bool(svc.allow_in_call),
                "allow_out_call": bool(svc.allow_out_call),
                "outcall_price": (
                    float(svc.effective_outcall_price)
                    if svc.effective_outcall_price is not None
                    else None
                ),
                "addons": addons_by_service.get(int(svc.id), []),
            }
        )
    return catalog


def _select_target_service_assignment(
    services: List[Dict[str, Any]],
    *,
    seed_value: Optional[int],
    run_epoch: int,
    actor_index: int,
    session_id: int = 0,
) -> Optional[Dict[str, Any]]:
    """Deterministically assign a balanced target service (plus mode & optional add-on).

    Uses shuffled full-cycle rotation over ``services`` (ordered by ``Service.id``)
    seeded by ``seed_value`` + ``run_epoch`` + cycle index so every ``N`` consecutive
    spawned actors cover all ``N`` active services instead of repeatedly hitting ``services[0]``.
    """
    if not services:
        return None

    base_seed = int(seed_value) if seed_value is not None else int(session_id or 0)
    epoch = int(run_epoch or 1)
    idx = max(0, int(actor_index))
    count = len(services)
    cycle = idx // count
    offset = idx % count

    cycle_order = list(services)
    cycle_rng = _deterministic_rng(f"sim-service-cycle:{base_seed}:{epoch}:{cycle}")
    cycle_rng.shuffle(cycle_order)
    chosen = cycle_order[offset]

    opt_rng = _deterministic_rng(
        f"sim-service-options:{base_seed}:{epoch}:{idx}:{chosen['service_id']}"
    )
    allow_in = bool(chosen.get("allow_in_call", True))
    allow_out = bool(chosen.get("allow_out_call", False))
    if allow_in and allow_out:
        service_mode = "outcall" if opt_rng.random() < 0.30 else "incall"
    elif allow_out and not allow_in:
        service_mode = "outcall"
    else:
        service_mode = "incall"

    effective_price = (
        chosen.get("outcall_price")
        if service_mode == "outcall" and chosen.get("outcall_price") is not None
        else chosen.get("price")
    )

    addons = list(chosen.get("addons") or [])
    chosen_addon: Optional[Dict[str, Any]] = None
    if addons and opt_rng.random() < 0.35:
        picked = opt_rng.choice(addons)
        chosen_addon = {
            "add_on_id": int(picked["add_on_id"]),
            "name": str(picked["name"]),
            "duration": int(picked.get("duration") or 0),
            "price": picked.get("price"),
        }

    return {
        "service_id": int(chosen["service_id"]),
        "name": str(chosen["name"]),
        "duration": int(chosen.get("duration") or 0),
        "price": effective_price,
        "service_mode": service_mode,
        "addon": chosen_addon,
    }


def _service_names_with_target_first(
    services: List[Dict[str, Any]],
    target_service: Optional[Dict[str, Any]],
) -> List[str]:
    names = [str(s["name"]) for s in services if s.get("name")]
    target_name = (
        str(target_service.get("name") or "").strip()
        if isinstance(target_service, dict)
        else ""
    )
    if target_name:
        names = [target_name] + [n for n in names if n != target_name]
    return names


PRE_ARRIVAL_TIMING_CONSTRAINT = (
    "Your appointment is still hours away (well before your arrival window). "
    "Do NOT claim to be '5 minutes away', '10 minutes away', 'almost there', 'stuck in traffic', "
    "or 'outside' yet — only wrap up politely or ask a normal pre-appointment question."
)


def _minutes_until_actor_booking(
    db: Session,
    session: SimulationSession,
    actor: SimulationActor,
    vnow: datetime,
) -> Optional[float]:
    """Return signed minutes from ``vnow`` until the actor's linked booking start_time."""
    if actor.booking_id is None:
        return None
    booking = (
        db.query(Booking.start_time)
        .filter(Booking.id == actor.booking_id, Booking.tenant_id == session.tenant_id)
        .first()
    )
    if booking is None or booking[0] is None:
        return None
    return (_as_utc(booking[0]) - _as_utc(vnow)).total_seconds() / 60.0


def _scenario_for_behavior(
    behavior_profile: str,
    *,
    intent: str = "booking",
    target_service: Optional[Dict[str, Any]] = None,
    minutes_until_booking: Optional[float] = None,
) -> Dict[str, Any]:
    has_target = isinstance(target_service, dict) and bool(target_service.get("name"))
    is_hours_away = minutes_until_booking is not None and minutes_until_booking > 30.0
    if intent == "overrun_delay_reply":
        scenario: Dict[str, Any] = {
            "id": "sim_overrun_delay_reply",
            "title": "Accept Short Provider Delay",
            "objective": (
                "Reply warmly and briefly to the provider's short delay update, letting them know "
                "the slightly later time (or one of the offered times today) works fine for you. "
                "Keep it casual and concise (1 sentence)."
            ),
            "initial_prompt": "No worries at all, that works for me!",
        }
        if has_target:
            scenario["target_service"] = target_service
        return scenario
    if intent == "reschedule":
        svc_phrase = (
            f"your upcoming {target_service['name']} appointment"
            if has_target
            else "your upcoming appointment"
        )
        scenario: Dict[str, Any] = {
            "id": "sim_reschedule",
            "title": "Reschedule Existing Appointment",
            "objective": f"Politely ask to reschedule {svc_phrase} to a slightly later time today.",
            "initial_prompt": "Hi, sorry to be a pain — could I move my appointment a bit later today?",
            "timing_constraint": PRE_ARRIVAL_TIMING_CONSTRAINT,
        }
        if has_target:
            scenario["target_service"] = target_service
        return scenario
    if intent == "late_reply":
        if is_hours_away:
            scenario = {
                "id": "sim_post_booking_pre_arrival",
                "title": "Post-Booking Confirmation Wrap-Up",
                "objective": (
                    "Reply briefly and politely to the booking confirmation or reminder, "
                    "wrapping up or asking a normal pre-appointment question."
                ),
                "initial_prompt": "Thanks so much, see you then!",
                "timing_constraint": PRE_ARRIVAL_TIMING_CONSTRAINT,
            }
        else:
            scenario = {
                "id": "sim_running_late",
                "title": "Running Late Update",
                "objective": "Acknowledge the late check-in message and let the provider know you are stuck in traffic and about 10-15 minutes away.",
                "initial_prompt": "So sorry, stuck in traffic! About 10 mins away.",
            }
        if has_target:
            scenario["target_service"] = target_service
        return scenario
    if behavior_profile == "inquiry_only":
        if has_target:
            summary = _format_target_service_summary(target_service)
            mode_label = (
                "out-call"
                if str(target_service.get("service_mode") or "").lower() == "outcall"
                else "in-call"
            )
            addon = target_service.get("addon")
            addon_clause = (
                f" with {addon['name']}"
                if isinstance(addon, dict) and addon.get("name")
                else ""
            )
            return {
                "id": "sim_inquiry_only",
                "title": "Specific Service & Rates Inquiry",
                "objective": (
                    f"Ask specifically about {summary} — its rates, inclusions, and availability today — "
                    "without committing to a booking. Stay focused on this exact service."
                ),
                "initial_prompt": (
                    f"Hi, could you tell me about {target_service['name']} ({mode_label}){addon_clause} "
                    "and your availability today?"
                ),
                "target_service": target_service,
            }
        return {
            "id": "sim_inquiry_only",
            "title": "General Service & Rates Inquiry",
            "objective": "Ask about services, rates, and general availability without committing to a booking.",
            "initial_prompt": "Hi, what are your rates and availability today?",
        }
    if has_target:
        summary = _format_target_service_summary(target_service)
        mode_label = (
            "out-call"
            if str(target_service.get("service_mode") or "").lower() == "outcall"
            else "in-call"
        )
        addon = target_service.get("addon")
        addon_clause = (
            f" with {addon['name']}"
            if isinstance(addon, dict) and addon.get("name")
            else ""
        )
        return {
            "id": f"sim_booking_{behavior_profile}",
            "title": "Book an Appointment Today",
            "objective": (
                f"Enquire about booking {summary} today. Specifically request {target_service['name']} "
                f"({mode_label}){addon_clause}, agree on a specific time, and confirm clearly with 'yes' "
                "when a booking proposal is offered. Stay consistent with this assigned service throughout the conversation."
            ),
            "initial_prompt": (
                f"Hi! Are you free today for {target_service['name']} ({mode_label}){addon_clause}?"
            ),
            "target_service": target_service,
            "timing_constraint": PRE_ARRIVAL_TIMING_CONSTRAINT,
        }
    return {
        "id": f"sim_booking_{behavior_profile}",
        "title": "Book an Appointment Today",
        "objective": (
            "Enquire about booking a service today, agree on a specific time and service, "
            "and confirm clearly with 'yes' when a booking proposal is offered."
        ),
        "initial_prompt": "Hi! Are you free for a booking today?",
        "timing_constraint": PRE_ARRIVAL_TIMING_CONSTRAINT,
    }


def _get_simulator_account(db: Session, tenant_id: int) -> Optional[SmsAccount]:
    return (
        db.query(SmsAccount)
        .filter(
            SmsAccount.tenant_id == tenant_id,
            SmsAccount.transport_type == "simulator",
            SmsAccount.is_enabled.is_(True),
        )
        .order_by(SmsAccount.id.asc())
        .first()
    )


def _load_conversation_history(db: Session, conversation_id: int) -> List[Dict[str, Any]]:
    msgs = (
        db.query(SmsMessage)
        .filter(SmsMessage.conversation_id == conversation_id)
        .order_by(SmsMessage.id.asc())
        .all()
    )
    history: List[Dict[str, Any]] = []
    for m in msgs:
        role = "persona" if m.direction == "inbound" else "tori"
        history.append({"role": role, "text": m.body or ""})
    return history


def _append_recorded_turn(
    meta: Optional[Dict[str, Any]],
    *,
    turn: int,
    intent: str,
    text: str,
) -> Dict[str, Any]:
    """Return a fresh metadata dict with the recorded synthetic customer turn appended."""
    updated = dict(meta or {})
    turns = list(updated.get("recorded_turns") or [])
    turns.append({"turn": int(turn), "intent": str(intent), "text": str(text)})
    updated["recorded_turns"] = turns
    return updated


def _lookup_replayed_turn(
    session: SimulationSession,
    phone: str,
    *,
    turn: int,
    intent: Optional[str] = None,
) -> Optional[tuple[Dict[str, Any], Dict[str, Any]]]:
    """Look up a previously recorded customer turn for ``phone`` when replay is enabled."""
    if not getattr(session, "replay_recorded_turns", False):
        return None
    script = getattr(session, "replay_script_json", None)
    if not isinstance(script, dict):
        return None
    entry = script.get(phone)
    if not isinstance(entry, dict):
        return None
    turns = entry.get("recorded_turns")
    if not isinstance(turns, list):
        return None

    # Prefer exact (turn, intent) match first, then fallback to exact turn match
    fallback_match: Optional[Dict[str, Any]] = None
    for item in turns:
        if not isinstance(item, dict):
            continue
        if int(item.get("turn") or 0) != int(turn):
            continue
        if not item.get("text"):
            continue
        if intent is not None and item.get("intent") == intent:
            return entry, item
        if fallback_match is None:
            fallback_match = item
    if fallback_match is not None:
        return entry, fallback_match
    return None


async def _spawn_actor_if_due(
    db: Session,
    session: SimulationSession,
    account: SmsAccount,
    vnow: datetime,
) -> None:
    active_count = (
        db.query(SimulationActor)
        .filter(
            SimulationActor.session_id == session.id,
            SimulationActor.stage.notin_(list(TERMINAL_ACTOR_STAGES)),
        )
        .count()
    )
    if active_count >= int(session.max_concurrent_clients or 8):
        return
    if session.next_spawn_at is not None and vnow < _as_utc(session.next_spawn_at):
        return

    phone = _allocate_acma_phone(db, session.id)
    replayed = False
    target_service: Optional[Dict[str, Any]] = None
    replayed_hit = _lookup_replayed_turn(session, phone, turn=1, intent="spawn")
    if replayed_hit is not None:
        script_entry, turn_entry = replayed_hit
        persona = _persona_by_key(str(script_entry.get("persona_key") or PERSONAS[0]["id"]))
        behavior = str(
            script_entry.get("behavior_profile")
            or _pick_behavior_profile(session.behavior_weights_json)
        )
        raw_target = script_entry.get("target_service")
        if isinstance(raw_target, dict) and raw_target.get("name"):
            target_service = raw_target
        opening_text = str(turn_entry["text"])
        replayed = True
    else:
        persona = random.choice(PERSONAS)
        behavior = _pick_behavior_profile(session.behavior_weights_json)

        # Pre-fetch ALL active services & add-ons on the main thread so `db` is never shared across threads
        active_services = _get_tenant_active_services_with_addons(
            db, session.tenant_id, account.provider_id
        )
        target_service = _select_target_service_assignment(
            active_services,
            seed_value=session.seed_value,
            run_epoch=int(session.run_epoch or 1),
            actor_index=int(session.total_clients_spawned or 0),
            session_id=int(session.id or 0),
        )
        scenario = _scenario_for_behavior(behavior, target_service=target_service)
        service_names = _service_names_with_target_first(active_services, target_service)

        # Generate opening SMS via real OpenAI persona generator (fail-closed!)
        opening_text = await asyncio.to_thread(
            generate_bootcamp_persona_reply,
            persona,
            [],
            scenario.get("initial_prompt"),
            scenario,
            db=None,
            tenant_id=session.tenant_id,
            provider_id=account.provider_id,
            service_names=service_names,
        )

    msg_id = f"sim-in-{session.run_epoch}-{secrets.token_hex(6)}"
    req = _build_synthetic_webhook_request(
        sender=phone,
        to=account.sender_address or "+61491570000",
        message=opening_text,
        received_at=vnow,
        message_id=msg_id,
    )
    webhook_res = await process_inbound_webhook(db, "simulator", account.public_id, req)

    conv_id = webhook_res.get("conversation_id") if isinstance(webhook_res, dict) else None
    if conv_id is None:
        conv = (
            db.query(SmsConversation)
            .filter(
                SmsConversation.tenant_id == session.tenant_id,
                SmsConversation.sms_account_id == account.id,
                SmsConversation.customer_address.in_([phone, phone.lstrip("+")]),
            )
            .order_by(SmsConversation.id.desc())
            .first()
        )
        conv_id = conv.id if conv else None

    actor_base_meta: Dict[str, Any] = {"spawned_at": vnow.isoformat()}
    if target_service is not None:
        actor_base_meta["target_service"] = target_service

    actor = SimulationActor(
        tenant_id=session.tenant_id,
        session_id=session.id,
        persona_key=persona["id"],
        display_name=persona["name"],
        phone=phone,
        behavior_profile=behavior,
        stage="inquiring",
        conversation_id=conv_id,
        next_action_at=None,
        turn_count=1,
        max_turns=10,
        metadata_json=_append_recorded_turn(
            actor_base_meta,
            turn=1,
            intent="spawn",
            text=opening_text,
        ),
    )
    db.add(actor)
    db.flush()

    session.total_clients_spawned = int(session.total_clients_spawned or 0) + 1
    session.next_spawn_at = vnow + timedelta(
        minutes=int(session.spawn_interval_sim_minutes or 45)
    )
    event_details: Dict[str, Any] = {
        "persona_key": actor.persona_key,
        "behavior_profile": behavior,
        "replayed": replayed,
    }
    if target_service is not None:
        event_details["target_service"] = target_service
    record_simulation_event(
        db,
        session,
        category="inbound_sms",
        summary=f"Spawned {actor.display_name} ({behavior}) via {phone}",
        actor_id=actor.id,
        details=event_details,
        virtual_at=vnow,
    )
    db.commit()


def _detect_new_booking_for_actor(
    db: Session,
    session: SimulationSession,
    actor: SimulationActor,
    vnow: datetime,
) -> None:
    if actor.booking_id is not None or actor.conversation_id is None:
        return
    conv = (
        db.query(SmsConversation)
        .filter(SmsConversation.id == actor.conversation_id)
        .first()
    )
    if conv is None or conv.client_id is None:
        return

    booking = (
        db.query(Booking)
        .filter(
            Booking.tenant_id == session.tenant_id,
            Booking.client_id == conv.client_id,
            Booking.status.in_([BookingStatus.CONFIRMED, "confirmed"]),
        )
        .order_by(Booking.id.desc())
        .first()
    )
    if booking is None:
        return

    meta = dict(actor.metadata_json or {})
    prev_booking_id = meta.get("prev_booking_id")
    prev_start_time = meta.get("prev_start_time")
    start_utc = _as_utc(booking.start_time)

    if prev_booking_id is not None:
        same_booking = int(booking.id) == int(prev_booking_id)
        same_start = prev_start_time is not None and start_utc.isoformat() == str(prev_start_time)
        if same_booking and same_start:
            # Booking has not been rescheduled yet
            return
        meta.pop("prev_booking_id", None)
        meta.pop("prev_start_time", None)
        meta["rescheduled"] = True

    meta["synced_booking_start_time"] = start_utc.isoformat()
    actor.metadata_json = meta

    actor.booking_id = booking.id
    actor.stage = "booking_confirmed"

    if actor.behavior_profile == "early":
        actor.next_action_at = start_utc - timedelta(minutes=random.randint(10, 20))
    elif actor.behavior_profile == "on_time":
        actor.next_action_at = start_utc - timedelta(minutes=random.randint(0, 5))
    elif actor.behavior_profile == "late":
        actor.next_action_at = start_utc + timedelta(minutes=12)
    elif actor.behavior_profile == "very_late":
        actor.next_action_at = start_utc + timedelta(minutes=30)
    elif actor.behavior_profile == "reschedule" and meta.get("rescheduled"):
        actor.next_action_at = start_utc - timedelta(minutes=random.randint(0, 5))
    elif actor.behavior_profile in {"cancel", "reschedule"}:
        actor.next_action_at = start_utc - timedelta(minutes=45)
    else:
        actor.next_action_at = None

    session.total_bookings_created = int(session.total_bookings_created or 0) + 1
    record_simulation_event(
        db,
        session,
        category="booking",
        summary=f"{actor.display_name} confirmed Booking #{booking.id} ({actor.behavior_profile})",
        actor_id=actor.id,
        details={
            "booking_id": booking.id,
            "start_time": start_utc.isoformat(),
            "next_action_at": actor.next_action_at.isoformat() if actor.next_action_at else None,
        },
        virtual_at=vnow,
    )
    db.commit()


async def _handle_conversational_reply(
    db: Session,
    session: SimulationSession,
    account: SmsAccount,
    actor: SimulationActor,
    vnow: datetime,
    *,
    intent: str = "booking",
) -> None:
    if actor.conversation_id is None:
        return

    latest_outbound = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == actor.conversation_id,
            SmsMessage.direction == "outbound",
            SmsMessage.id > int(actor.last_processed_outbound_msg_id or 0),
        )
        .order_by(SmsMessage.id.desc())
        .first()
    )
    if latest_outbound is None:
        return

    meta = dict(actor.metadata_json or {})
    scheduled_iso = meta.get("pending_reply_at")
    if not scheduled_iso:
        delay_mins = random.randint(1, 3)
        meta["pending_reply_at"] = (vnow + timedelta(minutes=delay_mins)).isoformat()
        actor.metadata_json = meta
        db.commit()
        return

    scheduled_at = _as_utc(datetime.fromisoformat(scheduled_iso))
    if vnow < scheduled_at:
        return

    if actor.turn_count >= int(actor.max_turns or 10):
        actor.stage = "abandoned"
        actor.last_processed_outbound_msg_id = latest_outbound.id
        meta.pop("pending_reply_at", None)
        actor.metadata_json = meta
        record_simulation_event(
            db,
            session,
            category="inbound_sms",
            summary=f"{actor.display_name} reached max turns ({actor.max_turns}) — abandoned",
            actor_id=actor.id,
            virtual_at=vnow,
        )
        db.commit()
        return

    next_turn = int(actor.turn_count or 0) + 1
    replayed = False
    replayed_hit = _lookup_replayed_turn(session, actor.phone, turn=next_turn, intent=intent)
    if replayed_hit is not None:
        _, turn_entry = replayed_hit
        reply_text = str(turn_entry["text"])
        replayed = True
    else:
        persona = _persona_by_key(actor.persona_key)
        history = _load_conversation_history(db, actor.conversation_id)
        target_service = (
            meta.get("target_service")
            if isinstance(meta.get("target_service"), dict)
            else None
        )
        minutes_until = _minutes_until_actor_booking(db, session, actor, vnow)
        scenario = _scenario_for_behavior(
            actor.behavior_profile,
            intent=intent,
            target_service=target_service,
            minutes_until_booking=minutes_until,
        )
        active_services = _get_tenant_active_services_with_addons(
            db, session.tenant_id, account.provider_id
        )
        service_names = _service_names_with_target_first(active_services, target_service)

        reply_text = await asyncio.to_thread(
            generate_bootcamp_persona_reply,
            persona,
            history,
            None,
            scenario,
            db=None,
            tenant_id=session.tenant_id,
            provider_id=account.provider_id,
            service_names=service_names,
        )

    msg_id = f"sim-in-{session.run_epoch}-{secrets.token_hex(6)}"
    req = _build_synthetic_webhook_request(
        sender=actor.phone,
        to=account.sender_address or "+61491570000",
        message=reply_text,
        received_at=vnow,
        message_id=msg_id,
    )
    await process_inbound_webhook(db, "simulator", account.public_id, req)

    actor.last_processed_outbound_msg_id = latest_outbound.id
    actor.turn_count = next_turn
    meta.pop("pending_reply_at", None)
    actor.metadata_json = _append_recorded_turn(
        meta,
        turn=actor.turn_count,
        intent=intent,
        text=reply_text,
    )
    record_simulation_event(
        db,
        session,
        category="inbound_sms",
        summary=f"{actor.display_name} replied (turn {actor.turn_count})",
        actor_id=actor.id,
        details={
            "outbound_msg_id": latest_outbound.id,
            "turn_count": actor.turn_count,
            "replayed": replayed,
        },
        virtual_at=vnow,
    )
    db.commit()


async def _perform_actor_arrival_checkin(
    db: Session,
    session: SimulationSession,
    account: SmsAccount,
    actor: SimulationActor,
    vnow: datetime,
) -> None:
    if actor.booking_id is None:
        return

    phrase = random.choice(ARRIVAL_CHECKIN_PHRASES)
    msg_id = f"sim-in-{session.run_epoch}-{secrets.token_hex(6)}"
    req = _build_synthetic_webhook_request(
        sender=actor.phone,
        to=account.sender_address or "+61491570000",
        message=phrase,
        received_at=vnow,
        message_id=msg_id,
    )
    await process_inbound_webhook(db, "simulator", account.public_id, req)

    arrival_session = (
        db.query(SmsArrivalSession)
        .filter(SmsArrivalSession.booking_id == actor.booking_id)
        .order_by(SmsArrivalSession.id.desc())
        .first()
    )
    if arrival_session is None or arrival_session.arrived_at is None:
        raise RuntimeError(
            f"Inbound SMS arrival webhook failed to check in actor #{actor.id} "
            f"for Booking #{actor.booking_id}."
        )

    actor.arrival_session_id = arrival_session.id
    actor.stage = "arrived"
    actor.next_action_at = None
    session.total_arrivals_completed = int(session.total_arrivals_completed or 0) + 1
    record_simulation_event(
        db,
        session,
        category="arrival",
        summary=f"{actor.display_name} checked in for Booking #{actor.booking_id} via inbound SMS",
        actor_id=actor.id,
        details={
            "booking_id": actor.booking_id,
            "arrival_session_id": actor.arrival_session_id,
            "source": "inbound_sms_webhook",
        },
        virtual_at=vnow,
    )
    db.commit()


def _run_simulated_provider_actions(
    db: Session,
    session: SimulationSession,
    vnow: datetime,
) -> None:
    """Simulated Provider Auto-Pilot driving real Arrivals v2 staff actions on sandbox tenants."""
    tenant_row = (
        db.query(Tenant.is_sandbox)
        .filter(Tenant.id == session.tenant_id)
        .first()
    )
    if tenant_row is None or not bool(tenant_row[0]):
        raise PermissionError(
            f"Refusing to run Simulated Provider Auto-Pilot on non-sandbox tenant {session.tenant_id}."
        )

    open_arrivals = (
        db.query(SmsArrivalSession, Booking)
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .filter(
            Booking.tenant_id == session.tenant_id,
            SmsArrivalSession.arrived_at.isnot(None),
            SmsArrivalSession.closed_at.is_(None),
            SmsArrivalSession.status.notin_(["closed", "expired"]),
        )
        .order_by(SmsArrivalSession.arrived_at.asc())
        .all()
    )
    if not open_arrivals:
        return

    staff_user = (
        db.query(User)
        .filter(User.tenant_id == session.tenant_id, User.is_active.is_(True))
        .order_by(User.id.asc())
        .first()
    )
    if staff_user is None:
        raise RuntimeError(
            f"No active staff User found for sandbox tenant {session.tenant_id} "
            "to drive Simulated Provider Auto-Pilot."
        )
    actor_user_id = staff_user.id

    for sess, booking in open_arrivals:
        # Transition 1 — Acknowledge (arrived -> acknowledged)
        if (
            sess.acknowledged_at is None
            and sess.room_details_sent_at is None
            and vnow >= _as_utc(sess.arrived_at) + timedelta(minutes=1)
        ):
            acknowledge_arrival(
                db,
                tenant_id=session.tenant_id,
                arrival_id=sess.id,
                actor_user_id=actor_user_id,
                now=vnow,
            )
            record_simulation_event(
                db,
                session,
                category="arrival",
                summary=f"Auto-Pilot acknowledged arrival #{sess.id} (Booking #{booking.id})",
                details={
                    "arrival_session_id": sess.id,
                    "booking_id": booking.id,
                    "action": "acknowledge_arrival",
                },
                virtual_at=vnow,
            )
            db.commit()
            continue

        # Transitions 2 & 3 — Room Occupied delay update OR Room Free send room details
        if sess.acknowledged_at is not None and sess.room_details_sent_at is None:
            in_room = find_in_room_arrival_session(
                db,
                tenant_id=session.tenant_id,
                provider_id=booking.provider_id,
                exclude_session_id=sess.id,
                now=vnow,
            )
            if in_room is not None:
                if (
                    sess.provider_manual_reply_at is None
                    and vnow >= _as_utc(sess.acknowledged_at) + timedelta(minutes=1)
                ):
                    create_staff_arrival_message(
                        db,
                        tenant_id=session.tenant_id,
                        arrival_id=sess.id,
                        actor_user_id=actor_user_id,
                        quick_reply_slot=0,
                        now=vnow,
                    )
                    record_simulation_event(
                        db,
                        session,
                        category="arrival",
                        summary=(
                            f"Auto-Pilot sent delay update (slot 0) for arrival #{sess.id} "
                            "(room occupied)"
                        ),
                        details={
                            "arrival_session_id": sess.id,
                            "booking_id": booking.id,
                            "action": "delay_update",
                            "quick_reply_slot": 0,
                        },
                        virtual_at=vnow,
                    )
                    db.commit()
                continue

            if (
                vnow >= _as_utc(sess.acknowledged_at) + timedelta(minutes=2)
                and vnow >= _as_utc(booking.start_time) - timedelta(minutes=5)
            ):
                create_staff_arrival_message(
                    db,
                    tenant_id=session.tenant_id,
                    arrival_id=sess.id,
                    actor_user_id=actor_user_id,
                    quick_reply_slot=3,
                    is_room_details=True,
                    now=vnow,
                )
                record_simulation_event(
                    db,
                    session,
                    category="arrival",
                    summary=f"Auto-Pilot sent room details (slot 3) for arrival #{sess.id}",
                    details={
                        "arrival_session_id": sess.id,
                        "booking_id": booking.id,
                        "action": "send_room_details",
                        "quick_reply_slot": 3,
                    },
                    virtual_at=vnow,
                )
                db.commit()
                continue

        # Transition 4 — Booking-End Warning Ack & Session Close
        if sess.booking_end_alarm_active and sess.booking_end_alarm_acked_at is None:
            acknowledge_booking_end_warning(
                db,
                tenant_id=session.tenant_id,
                arrival_id=sess.id,
                actor_user_id=actor_user_id,
                now=vnow,
            )
            db.commit()

        if sess.room_details_sent_at is not None and vnow >= _effective_room_end(db, sess, booking):
            close_arrival_session(
                db,
                tenant_id=session.tenant_id,
                arrival_id=sess.id,
                actor_user_id=actor_user_id,
                now=vnow,
            )
            record_simulation_event(
                db,
                session,
                category="arrival",
                summary=f"Auto-Pilot closed arrival #{sess.id} (Booking #{booking.id} finished)",
                details={
                    "arrival_session_id": sess.id,
                    "booking_id": booking.id,
                    "action": "close_arrival_session",
                },
                virtual_at=vnow,
            )
            db.commit()


def _perform_actor_cancellation(
    db: Session,
    session: SimulationSession,
    actor: SimulationActor,
    vnow: datetime,
) -> None:
    if actor.booking_id is None:
        return
    booking = (
        db.query(Booking)
        .filter(Booking.id == actor.booking_id, Booking.tenant_id == session.tenant_id)
        .first()
    )
    if booking is not None:
        booking.status = BookingStatus.CANCELLED
        db.add(
            BookingEvent(
                booking_id=booking.id,
                type=BookingEventType.CANCELLED,
                data=json.dumps({"source": "simulation_harness", "reason": "synthetic_client_cancel"}),
            )
        )
    arrival_session = (
        db.query(SmsArrivalSession)
        .filter(SmsArrivalSession.booking_id == actor.booking_id)
        .order_by(SmsArrivalSession.id.desc())
        .first()
    )
    if arrival_session is not None and arrival_session.closed_at is None:
        close_arrival_session(
            db,
            tenant_id=session.tenant_id,
            arrival_id=arrival_session.id,
            now=vnow,
        )
    actor.stage = "cancelled"
    actor.next_action_at = None
    record_simulation_event(
        db,
        session,
        category="booking",
        summary=f"{actor.display_name} cancelled Booking #{actor.booking_id}",
        actor_id=actor.id,
        details={"booking_id": actor.booking_id},
        virtual_at=vnow,
    )
    db.commit()


def _has_active_overrun_delay_case(
    db: Session,
    *,
    tenant_id: int,
    booking_id: Optional[int],
) -> bool:
    """Return True if ``booking_id`` has an active ``provider_overrun_delay`` case awaiting a reply."""
    if booking_id is None:
        return False
    case = (
        db.query(AppointmentWorkflowCase)
        .filter(
            AppointmentWorkflowCase.tenant_id == tenant_id,
            AppointmentWorkflowCase.booking_id == booking_id,
            AppointmentWorkflowCase.state.in_(["awaiting_client_reply", "negotiating"]),
            AppointmentWorkflowCase.resolved_at.is_(None),
        )
        .first()
    )
    if case is None:
        return False
    return (case.context_json or {}).get("workflow_kind") == "provider_overrun_delay"


def _sync_actor_next_action_for_reschedule(
    db: Session,
    session: SimulationSession,
    actor: SimulationActor,
    vnow: datetime,
) -> None:
    """Shift ``actor.next_action_at`` by the same delta when a linked booking is rescheduled."""
    if actor.booking_id is None:
        return
    booking = (
        db.query(Booking)
        .filter(Booking.id == actor.booking_id, Booking.tenant_id == session.tenant_id)
        .first()
    )
    if booking is None or booking.start_time is None:
        return

    current_start = _as_utc(booking.start_time)
    meta = dict(actor.metadata_json or {})
    synced_iso = meta.get("synced_booking_start_time")
    if not synced_iso:
        meta["synced_booking_start_time"] = current_start.isoformat()
        actor.metadata_json = meta
        db.commit()
        return

    try:
        prev_start = _as_utc(datetime.fromisoformat(str(synced_iso)))
    except ValueError:
        meta["synced_booking_start_time"] = current_start.isoformat()
        actor.metadata_json = meta
        db.commit()
        return

    if current_start == prev_start:
        return

    delta = current_start - prev_start
    if actor.next_action_at is not None:
        actor.next_action_at = _as_utc(actor.next_action_at) + delta
    meta["synced_booking_start_time"] = current_start.isoformat()
    actor.metadata_json = meta
    record_simulation_event(
        db,
        session,
        category="booking",
        summary=(
            f"Synced {actor.display_name} next_action_at by "
            f"{int(delta.total_seconds() // 60):+d}m after booking shift"
        ),
        actor_id=actor.id,
        details={
            "booking_id": booking.id,
            "new_start_time": current_start.isoformat(),
            "next_action_at": actor.next_action_at.isoformat() if actor.next_action_at else None,
        },
        virtual_at=vnow,
    )
    db.commit()


async def _progress_actors(
    db: Session,
    session: SimulationSession,
    account: SmsAccount,
    vnow: datetime,
) -> bool:
    actors = (
        db.query(SimulationActor)
        .filter(
            SimulationActor.session_id == session.id,
            SimulationActor.stage.notin_(list(TERMINAL_ACTOR_STAGES)),
        )
        .order_by(SimulationActor.id.asc())
        .all()
    )

    for actor in actors:
        try:
            if actor.stage == "inquiring":
                _detect_new_booking_for_actor(db, session, actor, vnow)
                if actor.stage == "inquiring" and actor.conversation_id is not None:
                    conv = (
                        db.query(SmsConversation)
                        .filter(
                            SmsConversation.id == actor.conversation_id,
                            SmsConversation.tenant_id == session.tenant_id,
                        )
                        .first()
                    )
                    if conv is not None and conv.state == "needs-review":
                        actor.stage = "abandoned"
                        actor.next_action_at = None
                        record_simulation_event(
                            db,
                            session,
                            level="warn",
                            category="inbound_sms",
                            summary=(
                                f"{actor.display_name} conversation #{conv.id} escalated to "
                                "needs-review — abandoned to free concurrency slot"
                            ),
                            actor_id=actor.id,
                            details={
                                "conversation_id": conv.id,
                                "conversation_state": conv.state,
                                "reason": "needs_review_escalation",
                            },
                            virtual_at=vnow,
                        )
                        db.commit()
                        continue
                if actor.stage == "inquiring":
                    await _handle_conversational_reply(db, session, account, actor, vnow)
                continue

            if actor.stage in {"booking_confirmed", "reminded", "en_route"}:
                _sync_actor_next_action_for_reschedule(db, session, actor, vnow)

                if _has_active_overrun_delay_case(
                    db, tenant_id=session.tenant_id, booking_id=actor.booking_id
                ):
                    await _handle_conversational_reply(
                        db, session, account, actor, vnow, intent="overrun_delay_reply"
                    )
                elif actor.behavior_profile in {"late", "very_late"}:
                    await _handle_conversational_reply(
                        db, session, account, actor, vnow, intent="late_reply"
                    )

                if actor.next_action_at is not None and vnow >= _as_utc(actor.next_action_at):
                    if actor.behavior_profile in {"early", "on_time", "late"}:
                        await _perform_actor_arrival_checkin(db, session, account, actor, vnow)
                    elif actor.behavior_profile == "very_late":
                        actor.stage = "no_show"
                        actor.next_action_at = None
                        record_simulation_event(
                            db,
                            session,
                            category="late_monitor",
                            summary=f"{actor.display_name} marked no_show (very_late)",
                            actor_id=actor.id,
                            details={"booking_id": actor.booking_id},
                            virtual_at=vnow,
                        )
                        db.commit()
                    elif actor.behavior_profile == "cancel":
                        _perform_actor_cancellation(db, session, actor, vnow)
                    elif actor.behavior_profile == "reschedule" and (actor.metadata_json or {}).get("rescheduled"):
                        await _perform_actor_arrival_checkin(db, session, account, actor, vnow)
                    elif actor.behavior_profile == "reschedule":
                        next_turn = int(actor.turn_count or 0) + 1
                        replayed = False
                        replayed_hit = _lookup_replayed_turn(
                            session,
                            actor.phone,
                            turn=next_turn,
                            intent="reschedule",
                        )
                        if replayed_hit is not None:
                            _, turn_entry = replayed_hit
                            resched_msg = str(turn_entry["text"])
                            replayed = True
                        else:
                            persona = _persona_by_key(actor.persona_key)
                            history = (
                                _load_conversation_history(db, actor.conversation_id)
                                if actor.conversation_id
                                else []
                            )
                            actor_meta = (
                                actor.metadata_json
                                if isinstance(actor.metadata_json, dict)
                                else {}
                            )
                            target_service = (
                                actor_meta.get("target_service")
                                if isinstance(actor_meta.get("target_service"), dict)
                                else None
                            )
                            minutes_until = _minutes_until_actor_booking(db, session, actor, vnow)
                            scenario = _scenario_for_behavior(
                                "reschedule",
                                intent="reschedule",
                                target_service=target_service,
                                minutes_until_booking=minutes_until,
                            )
                            active_services = _get_tenant_active_services_with_addons(
                                db, session.tenant_id, account.provider_id
                            )
                            service_names = _service_names_with_target_first(
                                active_services, target_service
                            )
                            resched_msg = await asyncio.to_thread(
                                generate_bootcamp_persona_reply,
                                persona,
                                history,
                                None,
                                scenario,
                                db=None,
                                tenant_id=session.tenant_id,
                                provider_id=account.provider_id,
                                service_names=service_names,
                            )
                        req = _build_synthetic_webhook_request(
                            sender=actor.phone,
                            to=account.sender_address or "+61491570000",
                            message=resched_msg,
                            received_at=vnow,
                            message_id=f"sim-in-{session.run_epoch}-{secrets.token_hex(6)}",
                        )
                        await process_inbound_webhook(db, "simulator", account.public_id, req)
                        prev_booking_id = actor.booking_id
                        prev_start_iso: Optional[str] = None
                        if prev_booking_id is not None:
                            prev_booking = (
                                db.query(Booking)
                                .filter(
                                    Booking.id == prev_booking_id,
                                    Booking.tenant_id == session.tenant_id,
                                )
                                .first()
                            )
                            if prev_booking is not None and prev_booking.start_time is not None:
                                prev_start_iso = _as_utc(prev_booking.start_time).isoformat()
                        actor.turn_count = next_turn
                        updated_meta = _append_recorded_turn(
                            actor.metadata_json,
                            turn=actor.turn_count,
                            intent="reschedule",
                            text=resched_msg,
                        )
                        if prev_booking_id is not None:
                            updated_meta["prev_booking_id"] = prev_booking_id
                        if prev_start_iso is not None:
                            updated_meta["prev_start_time"] = prev_start_iso
                        actor.metadata_json = updated_meta
                        actor.booking_id = None
                        actor.stage = "inquiring"
                        actor.next_action_at = None
                        record_simulation_event(
                            db,
                            session,
                            category="inbound_sms",
                            summary=f"{actor.display_name} requested reschedule for Booking #{prev_booking_id}",
                            actor_id=actor.id,
                            details={
                                "booking_id": prev_booking_id,
                                "turn_count": actor.turn_count,
                                "replayed": replayed,
                            },
                            virtual_at=vnow,
                        )
                        db.commit()
                continue

            if actor.stage == "arrived" and actor.booking_id is not None:
                if _has_active_overrun_delay_case(
                    db, tenant_id=session.tenant_id, booking_id=actor.booking_id
                ):
                    await _handle_conversational_reply(
                        db, session, account, actor, vnow, intent="overrun_delay_reply"
                    )
                booking = (
                    db.query(Booking)
                    .filter(Booking.id == actor.booking_id, Booking.tenant_id == session.tenant_id)
                    .first()
                )
                should_complete = False
                if (
                    bool(getattr(session, "simulate_provider_actions", True))
                    and actor.arrival_session_id is not None
                ):
                    arrival_sess = (
                        db.query(SmsArrivalSession)
                        .filter(SmsArrivalSession.id == actor.arrival_session_id)
                        .first()
                    )
                    if arrival_sess is not None and arrival_sess.closed_at is not None:
                        should_complete = True
                    elif booking is not None and vnow >= _as_utc(booking.end_time) + timedelta(minutes=30):
                        should_complete = True
                elif booking is not None and vnow >= _as_utc(booking.end_time):
                    should_complete = True

                if should_complete:
                    actor.stage = "completed"
                    record_simulation_event(
                        db,
                        session,
                        category="arrival",
                        summary=f"{actor.display_name} completed Booking #{actor.booking_id}",
                        actor_id=actor.id,
                        virtual_at=vnow,
                    )
                    db.commit()
        except Exception as exc:
            if _handle_tick_stage_error(
                db,
                session,
                stage_name="actor_progression",
                exc=exc,
                actor_id=actor.id,
            ):
                return True

    return False


async def run_single_simulation_tick(
    db: Session,
    session: SimulationSession,
) -> None:
    """Execute one complete virtual-clock simulation tick for ``session``."""
    tid = session.tenant_id
    vnow = _as_utc(session.virtual_now)
    set_cached_sandbox_clock(tid, vnow)

    with virtual_clock_context(vnow, tid):
        account = _get_simulator_account(db, tid)
        if account is None:
            _record_error(
                db,
                session,
                stage_name="simulator_account",
                exc=RuntimeError("No enabled simulator SmsAccount configured on sandbox tenant."),
            )
            db.commit()
            return

        # 1. Spawn synthetic client if due
        try:
            await _spawn_actor_if_due(db, session, account, vnow)
        except Exception as exc:
            if _handle_tick_stage_error(db, session, stage_name="spawn_actor", exc=exc):
                return

        # 2. Drive real backend lifecycle ticks scoped strictly to sandbox tenant
        for stage_name, runner in (
            (
                "sms_ai_jobs",
                lambda: process_pending_sms_ai_jobs(db, tenant_id=tid, exclude_sandbox=False, now=vnow),
            ),
            (
                "sms_outbound_jobs",
                lambda: process_pending_sms_outbound_jobs(
                    db, tenant_id=tid, exclude_sandbox=False, run_subticks=False, now=vnow
                ),
            ),
            (
                "booking_reminders",
                lambda: process_due_booking_reminders(
                    db, tenant_id=tid, exclude_sandbox=False, now=vnow
                ),
            ),
            (
                "arrival_lifecycle",
                lambda: process_arrival_lifecycle_tick(
                    db, tenant_id=tid, exclude_sandbox=False, now=vnow
                ),
            ),
            (
                "arrival_alerts",
                lambda: process_repeated_arrival_alerts(
                    db, tenant_id=tid, exclude_sandbox=False, now=vnow
                ),
            ),
            (
                "appointment_workflow",
                lambda: process_appointment_workflow_tick(
                    db, tenant_id=tid, exclude_sandbox=False, now=vnow
                ),
            ),
        ):
            prev_max_fail_event_id: Optional[int] = None
            if stage_name == "sms_ai_jobs":
                prev_max_fail_event_id = (
                    db.query(func.max(SmsConversationEvent.id))
                    .filter(
                        SmsConversationEvent.tenant_id == tid,
                        SmsConversationEvent.type == "ai_orchestration_failed",
                    )
                    .scalar()
                    or 0
                )
            try:
                res = runner()
                if asyncio.iscoroutine(res):
                    await res
                db.commit()
            except Exception as exc:
                if _handle_tick_stage_error(db, session, stage_name=stage_name, exc=exc):
                    return
                continue

            if stage_name == "sms_ai_jobs":
                new_fail_events = (
                    db.query(SmsConversationEvent)
                    .filter(
                        SmsConversationEvent.tenant_id == tid,
                        SmsConversationEvent.type == "ai_orchestration_failed",
                        SmsConversationEvent.id > (prev_max_fail_event_id or 0),
                    )
                    .order_by(SmsConversationEvent.id.asc())
                    .all()
                )
                if new_fail_events:
                    reasons = sorted(
                        {
                            str((ev.meta or {}).get("reason") or "unknown").strip().lower()
                            for ev in new_fail_events
                        }
                    )
                    reason_str = ",".join(reasons) or "unknown"
                    sanitized_failures: List[Dict[str, Any]] = []
                    summary_parts: List[str] = []
                    for ev in new_fail_events[:5]:
                        meta = ev.meta if isinstance(ev.meta, dict) else {}
                        raw_tools = meta.get("executed_tools")
                        safe_tools: List[Dict[str, Any]] = []
                        if isinstance(raw_tools, list):
                            for tool_item in raw_tools[:20]:
                                if not isinstance(tool_item, dict):
                                    continue
                                safe_entry: Dict[str, Any] = {
                                    "name": str(tool_item.get("name") or tool_item.get("tool_name") or "unknown")[:64],
                                    "success": bool(tool_item.get("success", False)),
                                    "status": str(
                                        tool_item.get("status")
                                        or ("success" if tool_item.get("success") else "error")
                                    )[:32],
                                }
                                if tool_item.get("error_code"):
                                    safe_entry["error_code"] = str(tool_item["error_code"])[:64]
                                if tool_item.get("error_hint"):
                                    safe_entry["error_hint"] = str(tool_item["error_hint"])[:120]
                                safe_tools.append(safe_entry)
                        turn_cnt = meta.get("turn_count")
                        sanitized_failures.append(
                            {
                                "event_id": ev.id,
                                "conversation_id": ev.conversation_id,
                                "reason": str(meta.get("reason") or "unknown").strip().lower(),
                                "turn_count": int(turn_cnt) if isinstance(turn_cnt, int) else None,
                                "executed_tools": safe_tools,
                            }
                        )
                        tool_brief = ",".join(
                            (
                                f"{t['name']}:{t['status']}({t['error_code']})"
                                if t.get("error_code")
                                else f"{t['name']}:{t['status']}"
                            )
                            for t in safe_tools[:8]
                        )
                        part = f"conv#{ev.conversation_id} turn_count={turn_cnt}"
                        if tool_brief:
                            part += f" tools=[{tool_brief}]"
                        summary_parts.append(part)

                    extra_details: Dict[str, Any] = {
                        "ai_orchestration_failures": sanitized_failures,
                        "turn_count": sanitized_failures[0]["turn_count"] if sanitized_failures else None,
                        "executed_tools": sanitized_failures[0]["executed_tools"] if sanitized_failures else [],
                    }
                    extra_summary = "; ".join(summary_parts)[:300]
                    # Keep exc message normalized on reason_str so error_fingerprint stays stable.
                    fail_exc = RuntimeError(f"ai_orchestration_failed ({reason_str})")
                    if _handle_tick_stage_error(
                        db,
                        session,
                        stage_name="sms_ai_jobs",
                        exc=fail_exc,
                        extra_details=extra_details,
                        extra_summary=extra_summary,
                    ):
                        return

        # 2b. Simulated Provider Auto-Pilot (sandbox-only, toggleable)
        if bool(getattr(session, "simulate_provider_actions", True)):
            try:
                _run_simulated_provider_actions(db, session, vnow)
                db.commit()
            except Exception as exc:
                if _handle_tick_stage_error(db, session, stage_name="provider_autopilot", exc=exc):
                    return

        # 3. Synthetic client reactions & lifecycle progression
        aborted_for_incident = await _progress_actors(db, session, account, vnow)
        if aborted_for_incident:
            return

        # 4. Automatic point-in-time checkpoint (runs inside already-held tick lease)
        try:
            from .checkpoint_service import maybe_create_auto_checkpoint

            maybe_create_auto_checkpoint(db, session)
        except Exception as exc:
            db.rollback()
            _record_error(db, session, stage_name="auto_checkpoint", exc=exc)
            db.commit()


async def step_simulation(
    db: Session,
    session: SimulationSession,
    minutes: int,
) -> SimulationSession:
    """Deterministically advance ``session.virtual_now`` by ``minutes`` in <=5m slices.

    Acquires the atomic DB tick lease before advancing so concurrent steps or
    background loops cannot collide.
    """
    lease_token = acquire_simulation_lease(db, session.id)
    if lease_token is None:
        raise SimulationLeaseConflictError(
            "Simulation tick lease is currently active; try again once the current tick finishes."
        )

    try:
        remaining = int(minutes)
        slice_size = 5
        while remaining > 0:
            delta = min(slice_size, remaining)
            db.refresh(session)
            session.virtual_now = _as_utc(session.virtual_now) + timedelta(minutes=delta)
            session.total_ticks = int(session.total_ticks or 0) + 1
            set_cached_sandbox_clock(session.tenant_id, session.virtual_now)
            db.commit()

            await run_single_simulation_tick(db, session)

            db.refresh(session)
            session.last_tick_at = datetime.now(timezone.utc)
            db.commit()
            remaining -= delta

        record_simulation_event(
            db,
            session,
            category="clock",
            summary=f"Stepped virtual clock forward by +{minutes}m",
            details={"minutes": minutes, "virtual_now": _as_utc(session.virtual_now).isoformat()},
        )
        db.commit()
        db.refresh(session)
        return session
    finally:
        release_simulation_lease(db, session.id, lease_token)


async def _poll_running_sessions_once() -> None:
    """Single poll iteration across all running sandbox sessions."""
    db = SessionLocal()
    try:
        running_sessions = (
            db.query(SimulationSession)
            .join(Tenant, Tenant.id == SimulationSession.tenant_id)
            .filter(
                Tenant.is_sandbox.is_(True),
                SimulationSession.status == "running",
            )
            .all()
        )
        session_ids = [s.id for s in running_sessions]
    finally:
        db.close()

    for session_id in session_ids:
        tick_db = SessionLocal()
        lease_token: Optional[str] = None
        try:
            lease_token = acquire_simulation_lease(tick_db, session_id)
            if lease_token is None:
                continue

            session = (
                tick_db.query(SimulationSession)
                .filter(SimulationSession.id == session_id)
                .first()
            )
            if session is None or session.status != "running":
                continue

            now_wall = datetime.now(timezone.utc)
            from .repair_service import enforce_closed_loop_limits

            if enforce_closed_loop_limits(tick_db, session, now_wall=now_wall) is not None:
                continue
            if session.last_tick_at is not None:
                wall_delta = max(
                    0.0, (now_wall - _as_utc(session.last_tick_at)).total_seconds()
                )
                wall_delta = min(wall_delta, MAX_WALL_DELTA_SECONDS)
            else:
                wall_delta = float(settings.SIMULATION_RUNNER_POLL_SECONDS)

            sim_step_seconds = min(
                wall_delta * float(session.speed_multiplier or 15.0),
                float(settings.SIMULATION_MAX_STEP_SIM_SECONDS),
            )
            session.virtual_now = _as_utc(session.virtual_now) + timedelta(
                seconds=sim_step_seconds
            )
            session.total_ticks = int(session.total_ticks or 0) + 1
            set_cached_sandbox_clock(session.tenant_id, session.virtual_now)
            tick_db.commit()

            await run_single_simulation_tick(tick_db, session)

            # Update last_tick_at AFTER LLM calls so OpenAI latency never inflates next wall_delta
            tick_db.refresh(session)
            session.last_tick_at = datetime.now(timezone.utc)
            tick_db.commit()
        except Exception:
            logger.exception("Unhandled error in simulation runner for session_id=%s", session_id)
            tick_db.rollback()
        finally:
            if lease_token is not None:
                try:
                    release_simulation_lease(tick_db, session_id, lease_token)
                except Exception:
                    logger.exception("Failed releasing simulation lease for session_id=%s", session_id)
            tick_db.close()


async def start_simulation_runner_loop(
    *,
    poll_seconds: Optional[float] = None,
    stop_event: Optional[asyncio.Event] = None,
) -> None:
    """Background asyncio loop driving all running sandbox simulation sessions."""
    interval = float(poll_seconds or settings.SIMULATION_RUNNER_POLL_SECONDS)
    logger.info("Lifecycle simulation runner loop started (poll=%.2fs)", interval)
    while stop_event is None or not stop_event.is_set():
        try:
            await _poll_running_sessions_once()
        except Exception:
            logger.exception("Simulation runner poll cycle failed")

        if stop_event is not None:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
                break
            except asyncio.TimeoutError:
                continue
        else:
            await asyncio.sleep(interval)
    logger.info("Lifecycle simulation runner loop stopped")
