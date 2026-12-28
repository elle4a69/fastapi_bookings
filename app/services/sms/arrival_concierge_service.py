"""Fail-closed first-person sole-operator Waiting Concierge for Arrival v2 customer chat."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
import os
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy.orm import Session

from ...core.clock import tenant_now
from ...core.config import settings
from ...models.location import Location
from ...models.provider import Provider
from ...models.service import Service
from ...models.tenant import Tenant
from .arrival_service import (
    ScopedArrival,
    _as_utc,
    compute_arrival_state,
    find_in_room_arrival_session,
    list_arrival_messages,
)

logger = logging.getLogger(__name__)

OPENAI_CHAT_COMPLETIONS_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_CONCIERGE_MODEL = "gpt-4o-mini"
CONCIERGE_HISTORY_LIMIT = 12
CONCIERGE_TIMEOUT_SECONDS = 20.0


class ConciergeUnavailableError(RuntimeError):
    """Raised when the Waiting Concierge cannot generate a live LLM reply.

    Callers MUST fail closed rather than substituting template or heuristic prose.
    """


def _resolve_openai_api_key() -> str:
    api_key = (settings.OPENAI_API_KEY or "").strip()
    if not api_key:
        api_key = (os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        raise ConciergeUnavailableError(
            "OpenAI API key is not configured for Waiting Concierge."
        )
    return api_key


def _resolve_concierge_model() -> str:
    configured = (settings.BUSINESS_ASSISTANT_TEXT_MODEL or "").strip()
    if not configured:
        return DEFAULT_CONCIERGE_MODEL
    from ..business_assistant.runtime import BusinessAssistantTextRuntime

    return (
        BusinessAssistantTextRuntime._resolve_chat_model(configured)
        or DEFAULT_CONCIERGE_MODEL
    )


def _resolve_concierge_timing_context(
    db: Session,
    scoped: ScopedArrival,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    tenant_id = scoped.booking.tenant_id
    tenant = (
        db.query(Tenant.name, Tenant.timezone)
        .filter(Tenant.id == tenant_id)
        .first()
    )
    business_name = tenant[0] if tenant and tenant[0] else "my studio"
    tenant_tz = (tenant[1] if tenant and tenant[1] else None) or "Australia/Sydney"
    current_time = _as_utc(now or tenant_now(tenant_id, db))
    start_utc = _as_utc(scoped.booking.start_time)

    try:
        tz = ZoneInfo(tenant_tz)
    except Exception:
        tz = timezone.utc
    local_start = start_utc.astimezone(tz)
    scheduled_local_time = local_start.strftime("%I:%M %p").lstrip("0")

    minutes_early = int(round((start_utc - current_time).total_seconds() / 60.0))
    is_early = minutes_early >= 8

    in_room = find_in_room_arrival_session(
        db,
        tenant_id=tenant_id,
        provider_id=scoped.booking.provider_id,
        exclude_session_id=scoped.session.id,
        now=current_time,
    )
    is_provider_busy = in_room is not None
    if in_room is not None:
        estimated_ready_minutes = max(
            5,
            min(
                30,
                int(math.ceil((_as_utc(in_room[2]) - current_time).total_seconds() / 60.0)),
            ),
        )
    elif is_early:
        estimated_ready_minutes = max(5, min(20, minutes_early))
    else:
        estimated_ready_minutes = 5

    return {
        "business_name": business_name,
        "tenant_tz": tenant_tz,
        "current_time": current_time,
        "scheduled_local_time": scheduled_local_time,
        "minutes_early": minutes_early,
        "is_early": is_early,
        "is_provider_busy": is_provider_busy,
        "estimated_ready_minutes": estimated_ready_minutes,
    }


def _build_concierge_system_prompt(
    db: Session,
    scoped: ScopedArrival,
    *,
    now: Optional[datetime] = None,
    context_hint: Optional[str] = None,
    timing_ctx: Optional[dict[str, Any]] = None,
) -> str:
    tenant_id = scoped.booking.tenant_id
    ctx = timing_ctx or _resolve_concierge_timing_context(db, scoped, now=now)
    service = (
        db.query(Service.name)
        .filter(Service.id == scoped.booking.service_id, Service.tenant_id == tenant_id)
        .first()
    )
    provider = (
        db.query(Provider.name)
        .filter(Provider.id == scoped.booking.provider_id, Provider.tenant_id == tenant_id)
        .first()
    )
    location_name = None
    if scoped.booking.location_id is not None:
        loc = (
            db.query(Location.name)
            .filter(Location.id == scoped.booking.location_id, Location.tenant_id == tenant_id)
            .first()
        )
        location_name = loc[0] if loc else None

    business_name = ctx["business_name"]
    service_name = service[0] if service else "your appointment"
    provider_name = provider[0] if provider else "me"
    arrival_state = compute_arrival_state(
        scoped.session, scoped.booking, now=ctx["current_time"]
    )
    scheduled_local_time = ctx["scheduled_local_time"]
    minutes_early = ctx["minutes_early"]
    estimated_ready_minutes = ctx["estimated_ready_minutes"]

    if context_hint == "post_ack_followup":
        situation_guidance = (
            "You acknowledged their arrival about 2 minutes ago and are still getting ready. "
            "Send one brief, warm, discreet reassurance that you won't be much longer and "
            "will send entry details shortly."
        )
    elif ctx["is_early"]:
        situation_guidance = (
            f"The guest arrived early (about {minutes_early} minutes before their scheduled "
            f"{scheduled_local_time} appointment). Warmly acknowledge that they're early "
            f"(e.g. 'Oh, I wasn't expecting you until {scheduled_local_time}!') and let them "
            f"know you need about {estimated_ready_minutes} minutes to get ready and will "
            "message them right away."
        )
    elif ctx["is_provider_busy"]:
        situation_guidance = (
            f"You are running a little behind for their {scheduled_local_time} appointment. "
            "Warmly apologize with a light, natural personal excuse (e.g. lost track of time, "
            "just freshening up, or 'I don't know where the last half hour went, so sorry!') "
            f"and reassure them you'll send entry details in about {estimated_ready_minutes} "
            "minutes."
        )
    else:
        situation_guidance = (
            "Let the guest know you saw their arrival/message and will send room/entry "
            "details shortly."
        )

    location_clause = f" Location: {location_name}." if location_name else ""
    return (
        f"You are {provider_name} at {business_name}, a sole operator replying directly in first person "
        f"('I', 'me', 'my') to a guest who has arrived for {service_name}.{location_clause} "
        f"Scheduled appointment time: {scheduled_local_time}. "
        f"Current check-in status: {arrival_state}. "
        "ABSOLUTE DISCRETION: NEVER mention, imply, or hint at another client, another appointment, "
        "a previous guest, or 'finishing up with someone'. "
        "Never refer to 'the team', 'our staff', or 'reception' — you work alone. "
        "Keep replies warm, natural, calm, and very brief (1-2 short sentences). "
        f"{situation_guidance} "
        "NEVER invent apartment numbers, room numbers, door codes, buzzer codes, parking instructions, "
        "prices, or medical advice that are not explicitly in the conversation."
    )


def _build_message_history(
    db: Session,
    scoped: ScopedArrival,
    system_prompt: str,
    customer_message: Optional[str] = None,
    *,
    context_hint: Optional[str] = None,
) -> list[dict[str, str]]:
    recent_messages = list_arrival_messages(
        db,
        tenant_id=scoped.booking.tenant_id,
        arrival_session_id=scoped.session.id,
        limit=100,
    )[-CONCIERGE_HISTORY_LIMIT:]

    payload: list[dict[str, str]] = [{"role": "system", "content": system_prompt}]
    for msg in recent_messages:
        role = "user" if msg.sender_type == "customer" else "assistant"
        payload.append({"role": role, "content": msg.body})

    cleaned_customer_msg = (customer_message or "").strip()
    if not cleaned_customer_msg:
        cue = (
            "[2 minutes have passed since arrival acknowledgement; send a brief reassuring follow-up]"
            if context_hint == "post_ack_followup"
            else "[Guest has just checked in as arrived]"
        )
        payload.append({"role": "user", "content": cue})
    elif (
        not recent_messages
        or recent_messages[-1].sender_type != "customer"
        or recent_messages[-1].body != cleaned_customer_msg
    ):
        payload.append({"role": "user", "content": cleaned_customer_msg})
    return payload


def _parse_openai_response(data: Any, fallback_model: str) -> tuple[str, dict[str, Any]]:
    choices = data.get("choices") if isinstance(data, dict) else None
    if not choices or not isinstance(choices, list):
        raise ConciergeUnavailableError("Waiting concierge returned an empty response.")
    message_obj = choices[0].get("message") if isinstance(choices[0], dict) else None
    content = (message_obj.get("content") if isinstance(message_obj, dict) else "") or ""
    reply_text = content.strip()
    if not reply_text:
        raise ConciergeUnavailableError("Waiting concierge returned blank content.")

    metadata: dict[str, Any] = {
        "model": data.get("model", fallback_model),
        "usage": data.get("usage") if isinstance(data.get("usage"), dict) else None,
        "persona": "sole_operator_first_person",
    }
    return reply_text, metadata


async def generate_concierge_reply(
    db: Session,
    *,
    scoped: ScopedArrival,
    customer_message: Optional[str] = None,
    now: Optional[datetime] = None,
    context_hint: Optional[str] = None,
) -> tuple[str, dict[str, Any]]:
    """Generate a live OpenAI first-person sole-operator Waiting Concierge reply or fail closed."""

    api_key = _resolve_openai_api_key()
    model = _resolve_concierge_model()
    effective_hint = context_hint or (
        "arrival_checkin" if not (customer_message or "").strip() else "arrival_chat"
    )
    timing_ctx = _resolve_concierge_timing_context(db, scoped, now=now)
    system_prompt = _build_concierge_system_prompt(
        db,
        scoped,
        now=timing_ctx["current_time"],
        context_hint=effective_hint,
        timing_ctx=timing_ctx,
    )
    messages = _build_message_history(
        db,
        scoped,
        system_prompt,
        customer_message,
        context_hint=effective_hint,
    )

    request_body: dict[str, Any] = {
        "model": model,
        "messages": messages,
    }
    if model.lower().startswith(("gpt-5", "o1", "o3", "o4")):
        request_body["max_completion_tokens"] = 180
    else:
        request_body["max_tokens"] = 180
        request_body["temperature"] = 0.4
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=CONCIERGE_TIMEOUT_SECONDS) as client:
            response = await client.post(
                OPENAI_CHAT_COMPLETIONS_URL,
                json=request_body,
                headers=headers,
            )
            response.raise_for_status()
            data = response.json()
    except Exception as exc:
        if isinstance(exc, httpx.HTTPStatusError):
            logger.warning(
                "arrival_concierge_provider_error arrival_session_id=%s model=%s status_code=%s error_type=%s",
                scoped.session.id,
                model,
                exc.response.status_code,
                type(exc).__name__,
            )
        else:
            logger.warning(
                "arrival_concierge_provider_error arrival_session_id=%s model=%s error_type=%s",
                scoped.session.id,
                model,
                type(exc).__name__,
            )
        raise ConciergeUnavailableError(
            "Waiting concierge model request failed."
        ) from exc

    reply_text, metadata = _parse_openai_response(data, model)
    metadata.update(
        {
            "context_hint": effective_hint,
            "is_early": bool(timing_ctx["is_early"]),
            "is_provider_busy": bool(timing_ctx["is_provider_busy"]),
            "minutes_early": int(timing_ctx["minutes_early"]),
        }
    )
    return reply_text, metadata
