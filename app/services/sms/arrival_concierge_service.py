"""Fail-closed first-person sole-operator Waiting Concierge for Arrival v2 customer chat."""

from __future__ import annotations

import logging
import os
from typing import Any

import httpx
from sqlalchemy.orm import Session

from ...core.config import settings
from ...models.location import Location
from ...models.provider import Provider
from ...models.service import Service
from ...models.tenant import Tenant
from .arrival_service import ScopedArrival, compute_arrival_state, list_arrival_messages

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


def _build_concierge_system_prompt(db: Session, scoped: ScopedArrival) -> str:
    tenant_id = scoped.booking.tenant_id
    tenant = db.query(Tenant.name).filter(Tenant.id == tenant_id).first()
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

    business_name = tenant[0] if tenant else "my studio"
    service_name = service[0] if service else "your appointment"
    provider_name = provider[0] if provider else "me"
    arrival_state = compute_arrival_state(scoped.session, scoped.booking)

    location_clause = f" Location: {location_name}." if location_name else ""
    return (
        f"You are {provider_name} at {business_name}, a sole operator replying directly in first person "
        f"('I', 'me', 'my') to a guest who has arrived for {service_name}.{location_clause} "
        f"Current check-in status: {arrival_state}. "
        "Never refer to 'the team', 'our staff', or 'reception' — you work alone. "
        "Keep replies warm, natural, calm, and very brief (1-2 short sentences). "
        "Let the guest know you saw their message and will send room/entry details shortly. "
        "NEVER invent apartment numbers, room numbers, door codes, buzzer codes, parking instructions, "
        "prices, or medical advice that are not explicitly in the conversation."
    )


def _build_message_history(
    db: Session,
    scoped: ScopedArrival,
    system_prompt: str,
    customer_message: str,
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

    if (
        not recent_messages
        or recent_messages[-1].sender_type != "customer"
        or recent_messages[-1].body != customer_message
    ):
        payload.append({"role": "user", "content": customer_message})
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
    customer_message: str,
) -> tuple[str, dict[str, Any]]:
    """Generate a live OpenAI first-person sole-operator Waiting Concierge reply or fail closed."""

    api_key = _resolve_openai_api_key()
    model = _resolve_concierge_model()
    system_prompt = _build_concierge_system_prompt(db, scoped)
    messages = _build_message_history(db, scoped, system_prompt, customer_message)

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

    return _parse_openai_response(data, model)
