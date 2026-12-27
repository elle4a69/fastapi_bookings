"""Unified Assistant Runtime Service.

Provides a single authoritative execution entry point for multi-turn assistant
interactions across Bootcamp, Assistant Studio Simulation, and Live SMS messaging.
Enforces the 10-tier prompt policy hierarchy, bounded procedural style example
retrieval, curated memory grounding, and server-enforced live tool loop execution
with comprehensive audit persistence.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import os
import re
from typing import Any, Dict, List, Optional, Union

from sqlalchemy.orm import Session

from ...core.config import settings
from ...models.conversation import ChannelType
from ...models.location import Location
from ...models.provider import Provider
from ...models.service import Service
from ...models.sms_bootcamp import SmsBootcampSettings
from ...models.sms_knowledge import SmsPromptProfile
from ...models.tenant import Tenant
from .prompt_policy import AssembledPrompt, MessageStyleExample, PromptPolicyAssembler
from .runtime_context import ClientInfo, LocationInfo, RuntimeContext
from .tools import (
    ALLOWED_TOOL_NAMES,
    AssistantToolEngine,
    get_assistant_tool_definitions,
)

logger = logging.getLogger(__name__)

TOOL_SERVER_BOUND_KEYS: Dict[str, List[str]] = {
    "service_lookup": ["tenant_id"],
    "check_availability": ["tenant_id", "provider_id"],
    "quote_travel": ["tenant_id"],
    "provider_lookup": ["tenant_id"],
    "address_validation": ["tenant_id"],
    "get_current_time": ["tenant_id"],
    "list_booking_services": ["tenant_id", "provider_id"],
    "get_times_today": ["tenant_id", "provider_id"],
    "get_times_tomorrow": ["tenant_id", "provider_id"],
    "get_next_available": ["tenant_id", "provider_id"],
    "check_exact_time": ["tenant_id", "provider_id"],
    "signal_customer_arrival": ["tenant_id", "provider_id", "conversation_id"],
    "propose_booking": ["tenant_id", "provider_id", "conversation_id", "sms_account_id"],
    "send_ai_photos": ["tenant_id", "provider_id", "conversation_id", "sms_account_id"],
}

_AUDIT_REDACTED_KEYS = frozenset(
    {
        "tenant_id",
        "tenant",
        "provider_id",
        "provider",
        "customer_id",
        "conversation_id",
        "client_id",
        "sms_account_id",
        "customer_phone",
        "idempotency_key",
        "client_name",
        "service_address",
        "notes",
        "proposal_token",
    }
)


_TOOL_ERROR_HINTS: Dict[str, str] = {
    "invalid_start_time": "start_time must be full ISO-8601 date and time",
    "service_not_found": "service_id not found or invalid for tenant",
    "invalid_mode": "service_mode not permitted or invalid",
    "too_soon": "requested start_time violates minimum notice or is in past",
    "unavailable": "requested slot overlaps booking, block, or resource conflict",
    "conflict": "requested slot conflicted during booking confirmation",
    "availability_not_checked": "live availability must be checked before proposing",
    "invalid_arguments": "unexpected or missing tool arguments",
    "missing_address": "service_address required for out_call mode",
    "deposit_required": "service requires deposit escalation",
    "management_approval_required": "client requires management approval escalation",
    "client_identity_ambiguous": "client identity requires staff review",
    "not_arrived": "customer message is not a present-tense arrival",
    "needs_review": "requires staff review",
    "expired": "booking proposal expired",
    "disallowed_tool": "tool not in approved allowlist",
    "tool_error": "tool returned error",
}


def _classify_tool_error(result_dict: Dict[str, Any]) -> tuple[str, str]:
    """Return a strictly sanitized, zero-PII ``(error_code, error_hint)`` pair."""
    raw_status = str(result_dict.get("status") or "").strip().lower()
    if raw_status and raw_status not in ("ok", "success", "failed", "error"):
        code = re.sub(r"[^a-z0-9_]+", "_", raw_status).strip("_")[:40] or "tool_error"
        return code, _TOOL_ERROR_HINTS.get(code, code.replace("_", " "))

    esc_reason = str(result_dict.get("escalation_reason") or "").strip().lower()
    if esc_reason:
        code = re.sub(r"[^a-z0-9_]+", "_", esc_reason).strip("_")[:40] or "tool_error"
        return code, _TOOL_ERROR_HINTS.get(code, code.replace("_", " "))

    err_lower = str(result_dict.get("error") or "").strip().lower()
    if any(k in err_lower for k in ("start_time", "iso-8601", "date format", "timestamp")):
        code = "invalid_start_time"
    elif any(k in err_lower for k in ("service id", "invalid service_id")):
        code = "service_not_found"
    elif any(k in err_lower for k in ("service mode", "does not permit")):
        code = "invalid_mode"
    elif any(k in err_lower for k in ("minutes in advance", "lead time")):
        code = "too_soon"
    elif any(k in err_lower for k in ("overlaps", "blocked", "reserved", "resources are not available")):
        code = "unavailable"
    elif "live availability must be checked" in err_lower:
        code = "availability_not_checked"
    elif any(k in err_lower for k in ("unexpected argument", "missing required argument")):
        code = "invalid_arguments"
    elif "service_address is required" in err_lower:
        code = "missing_address"
    elif "not in the approved tool allowlist" in err_lower:
        code = "disallowed_tool"
    else:
        code = "tool_error"
    return code, _TOOL_ERROR_HINTS.get(code, "tool returned error")


def sanitize_tool_audit(
    tool_name: str,
    arguments: Optional[Dict[str, Any]],
    result: Any,
) -> Dict[str, Any]:
    """Create the only tool telemetry representation allowed to leave runtime.

    Tool arguments and result bodies can contain customer addresses, requested
    dates, availability, prices, and provider details.  They are needed in the
    in-memory model exchange, but must never be returned as Studio telemetry or
    persisted in Bootcamp message metadata.  Keep only low-cardinality
    structural facts that support operational auditing.
    """
    from ...core.clock import tenant_now

    result_dict = result if isinstance(result, dict) else {}
    success = bool(result_dict.get("success", True))
    audit_entry: Dict[str, Any] = {
        "tool_name": tool_name if tool_name in ALLOWED_TOOL_NAMES else "unknown",
        "name": tool_name if tool_name in ALLOWED_TOOL_NAMES else "unknown",
        "status": "success" if success else "error",
        "success": success,
        "timestamp": tenant_now().isoformat(),
        "argument_keys": sorted(
            str(key) for key in (arguments or {}).keys()
            if str(key) not in _AUDIT_REDACTED_KEYS
        ),
        "result_keys": sorted(
            str(key) for key in result_dict.keys()
            if str(key) not in _AUDIT_REDACTED_KEYS
        )[:12],
        "server_bound_keys": TOOL_SERVER_BOUND_KEYS.get(tool_name, ["tenant_id"]),
    }
    if not success:
        error_code, error_hint = _classify_tool_error(result_dict)
        audit_entry["error_code"] = error_code
        audit_entry["error_hint"] = error_hint
    return audit_entry


def _render_runtime_template(
    template: Optional[str],
    *,
    tenant_name: str,
    provider_name: str,
    agent_name: str,
    style_profile: Optional[Dict[str, Any]],
) -> Optional[str]:
    """Render only documented Bootcamp configuration placeholders."""
    if not template:
        return template
    traits = ", ".join(
        f"{key.capitalize()}: {value}/5" for key, value in (style_profile or {}).items()
    )
    rendered = str(template)
    for key, value in {
        "agent_name": agent_name,
        "business_name": tenant_name,
        "provider_name": provider_name,
        "traits": traits,
    }.items():
        rendered = rendered.replace(f"{{{key}}}", str(value))
    return rendered


def is_openai_available() -> bool:
    """Determine if OpenAI client is configured and available for calls."""
    if os.getenv("PYTEST_CURRENT_TEST"):
        try:
            import openai
            from unittest.mock import MagicMock, Mock

            # If monkeypatched in pytest with a Mock or custom callable
            if isinstance(openai.OpenAI, (Mock, MagicMock)) or getattr(openai.OpenAI, "_is_mock", False):
                return True
            if type(openai.OpenAI).__name__ == "function":
                return True
        except Exception:
            pass
        return False

    openai_key = settings.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY")
    if not openai_key or openai_key.startswith("mock"):
        return False
    try:
        import openai  # noqa: F401
        return True
    except ImportError:
        return False


class AssistantRuntimeUnavailableError(RuntimeError):
    """Raised when the Assistant LLM provider is unconfigured or unavailable."""


class AssistantRuntimeUpstreamError(RuntimeError):
    """Raised when an upstream LLM call fails during assistant turn execution."""

    def __init__(
        self,
        message: str,
        *,
        executed_tools: Optional[List[Dict[str, Any]]] = None,
        turn_count: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.executed_tools: List[Dict[str, Any]] = list(executed_tools or [])
        self.turn_count: Optional[int] = turn_count


@dataclass
class RuntimeTurnResult:
    """Result of a single assistant execution turn."""

    reply_text: str
    executed_tools: List[Dict[str, Any]] = field(default_factory=list)
    assembled_prompt: Union[AssembledPrompt, Dict[str, Any], str] = ""
    style_examples_used: List[Dict[str, Any]] = field(default_factory=list)
    turn_count: int = 0
    distress_detected: bool = False
    situational_modulation_active: bool = False
    runtime_context: Optional[RuntimeContext] = None

    @property
    def system_prompt(self) -> str:
        if hasattr(self.assembled_prompt, "system_prompt"):
            return self.assembled_prompt.system_prompt
        if isinstance(self.assembled_prompt, dict):
            return self.assembled_prompt.get("system_prompt", "")
        return str(self.assembled_prompt)

    @property
    def sections(self) -> Dict[str, str]:
        if hasattr(self.assembled_prompt, "sections"):
            return self.assembled_prompt.sections
        if isinstance(self.assembled_prompt, dict):
            return self.assembled_prompt.get("sections", {})
        return {}


class AssistantRuntimeService:
    """Unified Conversational Assistant Runtime Service."""

    @classmethod
    def execute_turn(
        cls,
        db: Session,
        runtime_context: RuntimeContext,
        user_message: str,
        settings_data: Optional[Dict[str, Any]] = None,
        model: Optional[str] = None,
        temperature: Optional[float] = None,
        is_simulation: bool = False,
        allow_booking_mutations: bool = False,
        conversation_state: Optional[Dict[str, Any]] = None,
        retrieval_query: Optional[str] = None,
        **kwargs: Any,
    ) -> RuntimeTurnResult:
        """Execute a single assistant turn with multi-turn tool calling and audit tracking.

        Args:
            db: Active SQLAlchemy database session.
            runtime_context: Authoritative RuntimeContext for the session.
            user_message: Incoming user/client text message.
            settings_data: Optional dictionary containing override policies, style profiles, etc.
            model: Optional model name (e.g. 'gpt-4o-mini', 'gpt-4o').
            temperature: Optional sampling temperature.
            is_simulation: True if running within simulation/sandbox mode.
            retrieval_query: Optional unwrapped customer text used for semantic embeddings,
                knowledge retrieval, and style-intent detection (defaults to ``user_message``).

        Returns:
            RuntimeTurnResult containing reply_text, executed_tools audit log,
            assembled prompt, and style examples used.
        """
        settings_dict = dict(settings_data or {})
        tenant_id = runtime_context.tenant_id
        provider_id = runtime_context.provider_id
        effective_retrieval_query = (
            retrieval_query if retrieval_query is not None else user_message
        )

        # 1. Ensure user message is appended to runtime_context turns if not already last
        if user_message:
            history = runtime_context.message_history
            if not history or history[-1].content != user_message or history[-1].role != "user":
                runtime_context.add_turn(role="user", content=user_message, source="client")

        # 2. Retrieve relevant approved style examples (Tier 8)
        from ..knowledge.example_service import detect_style_intent, retrieve_style_examples

        style_examples: List[Any] = []
        if db and tenant_id:
            try:
                style_examples = retrieve_style_examples(
                    db=db,
                    tenant_id=tenant_id,
                    provider_id=provider_id,
                    detected_intent=detect_style_intent(effective_retrieval_query),
                    limit=3,
                )
            except Exception as exc:
                logger.warning("Style example retrieval failed: %s", exc)

        # 3. Retrieve curated memory via knowledge gateway (Tier 7 & Tier 8)
        from ..knowledge.embeddings import (
            EmbeddingUpstreamError,
            embed_text_sync,
            is_embeddings_configured,
        )
        from ..knowledge.gateway import knowledge_gateway
        from ..knowledge.types import RetrievalQuery

        curated_memories: List[Any] = []
        behavioural_rules: List[Any] = []
        retrieved_examples: List[Any] = []
        if db and tenant_id and effective_retrieval_query:
            bind = db.get_bind() if hasattr(db, "get_bind") else getattr(db, "bind", None)
            is_postgres = bind is not None and getattr(bind.dialect, "name", "") == "postgresql"
            query_embedding: Optional[List[float]] = None
            if is_postgres and is_embeddings_configured():
                try:
                    query_embedding = embed_text_sync(effective_retrieval_query)
                except EmbeddingUpstreamError as exc:
                    raise AssistantRuntimeUpstreamError(
                        f"Semantic query embedding failed: {exc}"
                    ) from exc

            try:
                retrieval_res = knowledge_gateway.retrieve(
                    RetrievalQuery(
                        tenant_id=tenant_id,
                        provider_id=provider_id,
                        query=effective_retrieval_query,
                        embedding=query_embedding,
                    ),
                    db=db,
                )
                if retrieval_res:
                    if getattr(retrieval_res, "facts", None):
                        curated_memories.extend(retrieval_res.facts)
                    if getattr(retrieval_res, "behavioural_rules", None):
                        behavioural_rules.extend(retrieval_res.behavioural_rules)
                    if getattr(retrieval_res, "examples", None):
                        retrieved_examples.extend(retrieval_res.examples)
            except Exception as exc:
                logger.warning("Knowledge gateway retrieval in runtime service failed: %s", exc)

        # 4. Resolve Database models and settings for 10-tier policy
        tenant_obj = db.query(Tenant).filter(Tenant.id == tenant_id).first() if (db and tenant_id) else None
        provider_obj = (
            db.query(Provider).filter(Provider.id == provider_id, Provider.tenant_id == tenant_id).first()
            if (db and tenant_id and provider_id)
            else None
        )
        location_obj = (
            db.query(Location).filter(Location.tenant_id == tenant_id, Location.active.is_(True)).first()
            if (db and tenant_id)
            else None
        )

        effective_tenant_policy = (
            settings_dict.get("tenant_policy")
            or (tenant_obj.assistant_policy if tenant_obj and tenant_obj.assistant_policy else None)
            or f"Standard clinic policy for {tenant_obj.name if tenant_obj else 'Booking Services'}."
        )

        bootcamp_settings = None
        if db and tenant_id:
            query = db.query(SmsBootcampSettings).filter(SmsBootcampSettings.tenant_id == tenant_id)
            if provider_id is not None:
                query = query.filter(SmsBootcampSettings.provider_id == provider_id)
            else:
                query = query.filter(SmsBootcampSettings.provider_id.is_(None))
            bootcamp_settings = query.first()
            if not bootcamp_settings and provider_id is not None:
                bootcamp_settings = (
                    db.query(SmsBootcampSettings)
                    .filter(SmsBootcampSettings.tenant_id == tenant_id, SmsBootcampSettings.provider_id.is_(None))
                    .first()
                )

        provider_overlay = settings_dict.get("provider_overlay") or settings_dict.get("system_prompt_template")
        custom_notes = settings_dict.get("training_notes") or settings_dict.get("custom_training_notes")
        learned_facts = settings_dict.get("learned_facts")
        style_profile = settings_dict.get("style_profile") or settings_dict.get("active_style_profile")
        role_description = settings_dict.get("role_description")
        agent_name = settings_dict.get("agent_name") or "Tori"

        # Active SmsPromptProfile takes precedence over SmsBootcampSettings.system_prompt_template
        if not provider_overlay and db and tenant_id:
            raw_account_id = getattr(runtime_context, "channel_account_id", None)
            sms_account_id: Optional[int] = None
            if isinstance(raw_account_id, int):
                sms_account_id = raw_account_id
            elif isinstance(raw_account_id, str) and raw_account_id.strip().isdigit():
                sms_account_id = int(raw_account_id.strip())

            def _lookup_prompt_profile(
                *,
                prov_id: Optional[int],
                acct_id: Optional[int],
            ) -> Optional[SmsPromptProfile]:
                q = db.query(SmsPromptProfile).filter(
                    SmsPromptProfile.tenant_id == tenant_id,
                    SmsPromptProfile.is_active.is_(True),
                )
                if prov_id is not None:
                    q = q.filter(SmsPromptProfile.provider_id == prov_id)
                else:
                    q = q.filter(SmsPromptProfile.provider_id.is_(None))
                if acct_id is not None:
                    q = q.filter(SmsPromptProfile.sms_account_id == acct_id)
                else:
                    q = q.filter(SmsPromptProfile.sms_account_id.is_(None))
                return q.order_by(SmsPromptProfile.updated_at.desc(), SmsPromptProfile.id.desc()).first()

            prompt_prof = None
            if sms_account_id is not None:
                prompt_prof = _lookup_prompt_profile(prov_id=provider_id, acct_id=sms_account_id)
                if not prompt_prof and provider_id is not None:
                    prompt_prof = _lookup_prompt_profile(prov_id=None, acct_id=sms_account_id)
            if not prompt_prof:
                prompt_prof = _lookup_prompt_profile(prov_id=provider_id, acct_id=None)
            if not prompt_prof and provider_id is not None:
                prompt_prof = _lookup_prompt_profile(prov_id=None, acct_id=None)
            if prompt_prof and prompt_prof.system_prompt:
                provider_overlay = prompt_prof.system_prompt

        if bootcamp_settings:
            if not provider_overlay:
                provider_overlay = bootcamp_settings.system_prompt_template
            if not custom_notes:
                custom_notes = bootcamp_settings.training_notes or bootcamp_settings.custom_training_notes
            if not learned_facts:
                learned_facts = getattr(bootcamp_settings, "learned_facts", None)
            if not style_profile:
                style_profile = bootcamp_settings.active_style_profile
            if not role_description:
                role_description = getattr(bootcamp_settings, "role_description", None)
            if not settings_dict.get("agent_name"):
                agent_name = getattr(bootcamp_settings, "agent_name", None) or agent_name
            if not model:
                model = getattr(bootcamp_settings, "model", None)

        provider_overlay = _render_runtime_template(
            provider_overlay,
            tenant_name=tenant_obj.name if tenant_obj else "Booking Services",
            provider_name=provider_obj.name if provider_obj else agent_name,
            agent_name=agent_name,
            style_profile=style_profile,
        )
        if role_description and str(role_description).strip():
            role_block = f"Role and Responsibilities:\n{str(role_description).strip()}"
            provider_overlay = "\n\n".join(part for part in (provider_overlay, role_block) if part)

        if db and tenant_id:
            from datetime import timedelta
            from zoneinfo import ZoneInfo
            from sqlalchemy import or_
            from ...core.clock import tenant_now
            from ...models.addon import AddOn
            from ...models.operational_settings import AiPhotoAsset
            from ...models.schedule import ProviderSpecialDay, ProviderWorkDay
            from ...models.service_provider import ServiceProvider
            from ..sms.bootcamp_service import format_structured_operational_data
            from ..sms.operational_settings_service import get_min_booking_notice_minutes

            if provider_id:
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
            else:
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

            add_ons = (
                db.query(AddOn)
                .filter(AddOn.tenant_id == tenant_id, AddOn.active.is_(True))
                .order_by(AddOn.id.asc())
                .all()
            )

            work_days: List[ProviderWorkDay] = []
            if provider_id is not None:
                work_days = (
                    db.query(ProviderWorkDay)
                    .filter(
                        ProviderWorkDay.tenant_id == tenant_id,
                        ProviderWorkDay.provider_id == provider_id,
                    )
                    .order_by(ProviderWorkDay.weekday.asc(), ProviderWorkDay.start_time.asc())
                    .all()
                )
            if not work_days:
                work_days = (
                    db.query(ProviderWorkDay)
                    .filter(
                        ProviderWorkDay.tenant_id == tenant_id,
                        ProviderWorkDay.provider_id.is_(None),
                    )
                    .order_by(ProviderWorkDay.weekday.asc(), ProviderWorkDay.start_time.asc())
                    .all()
                )

            tz_name = (
                (getattr(tenant_obj, "timezone", None) or "").strip()
                or (
                    getattr(runtime_context.location, "timezone", None)
                    if runtime_context.location
                    else ""
                )
                or "UTC"
            )
            try:
                local_tz = ZoneInfo(tz_name)
            except Exception:
                local_tz = timezone.utc
            today_local = tenant_now(tenant_id, db).astimezone(local_tz).date()
            horizon_end = today_local + timedelta(days=14)
            special_days_q = db.query(ProviderSpecialDay).filter(
                ProviderSpecialDay.tenant_id == tenant_id,
                ProviderSpecialDay.date >= today_local,
                ProviderSpecialDay.date <= horizon_end,
            )
            if provider_id is not None:
                special_days_q = special_days_q.filter(
                    or_(
                        ProviderSpecialDay.provider_id == provider_id,
                        ProviderSpecialDay.provider_id.is_(None),
                    )
                )
            else:
                special_days_q = special_days_q.filter(ProviderSpecialDay.provider_id.is_(None))
            special_days = special_days_q.order_by(
                ProviderSpecialDay.date.asc(), ProviderSpecialDay.id.asc()
            ).all()

            min_booking_notice_minutes = get_min_booking_notice_minutes(db, tenant_id)

            structured_info = format_structured_operational_data(
                provider_obj,
                services,
                [location_obj] if location_obj else None,
                add_ons=add_ons,
                work_days=work_days,
                special_days=special_days,
                min_booking_notice_minutes=min_booking_notice_minutes,
            )
            if structured_info:
                provider_overlay = "\n\n".join(
                    part for part in (provider_overlay, structured_info) if part
                )

            approved_photos_q = db.query(AiPhotoAsset).filter(
                AiPhotoAsset.tenant_id == tenant_id,
                AiPhotoAsset.ok_to_share.is_(True),
            )
            if provider_id is not None:
                approved_photos_q = approved_photos_q.filter(
                    or_(
                        AiPhotoAsset.provider_id == provider_id,
                        AiPhotoAsset.provider_id.is_(None),
                    )
                )
            approved_photos = approved_photos_q.order_by(AiPhotoAsset.id.asc()).all()
            if approved_photos:
                photo_lines = ["Approved Photos Available for `send_ai_photos`:"]
                for photo in approved_photos:
                    label = (photo.label or "").strip() or (photo.filename or f"Photo {photo.id}")
                    photo_lines.append(f"- id={photo.id}: {label}")
                photos_block = "\n".join(photo_lines)
                provider_overlay = "\n\n".join(
                    part for part in (provider_overlay, photos_block) if part
                )

        configured_model = model or settings_dict.get("model") or "gpt-4o-mini"
        effective_temp = temperature if temperature is not None else settings_dict.get("temperature", 0.7)

        # 5. Assemble unified prompt respecting 10-tier precedence hierarchy
        assembler = PromptPolicyAssembler()
        distress_detected = assembler.detect_frustration(runtime_context)
        situational_modulation = (
            runtime_context.get_flag("situational_modulation_active", False) or distress_detected
        )

        effective_conversation_state: Optional[Dict[str, Any]] = (
            dict(conversation_state) if isinstance(conversation_state, dict) else None
        )
        if db is not None and tenant_id:
            from ..sms.operational_settings_service import get_active_daily_agent_note

            active_daily_note = get_active_daily_agent_note(db, tenant_id)
            if active_daily_note:
                if effective_conversation_state is None:
                    effective_conversation_state = {}
                effective_conversation_state["daily_agent_note"] = active_daily_note

        combined_style_examples = list(style_examples) + list(retrieved_examples)

        assembled = assembler.assemble(
            context=runtime_context,
            tenant_policy=effective_tenant_policy,
            provider_overlay=provider_overlay,
            style_profile=style_profile,
            curated_memories=curated_memories,
            style_examples=combined_style_examples,
            conversation_state=effective_conversation_state,
            db=db,
            training_notes=custom_notes,
            learned_facts=learned_facts,
            style_prior=style_profile,
            behavioural_rules=behavioural_rules,
        )

        # 6. Prepare Tool Definitions & Multi-Turn Loop
        runtime_context.set_flag("is_simulation", bool(is_simulation))
        effective_allow_booking_mutations = bool(
            allow_booking_mutations
            and not is_simulation
            and runtime_context.channel_type == "sms"
            and runtime_context.conversation_id is not None
            and runtime_context.provider_id is not None
        )
        tools = get_assistant_tool_definitions(
            allow_booking_mutations=effective_allow_booking_mutations
        )
        tool_engine = AssistantToolEngine(
            allow_booking_mutations=effective_allow_booking_mutations
        )
        executed_tools_audit: List[Dict[str, Any]] = []
        tool_outputs: List[Dict[str, Any]] = []
        failed_tool_calls: set[tuple[str, str]] = set()
        failed_tool_counts: Dict[str, int] = {}
        turn_count = 0
        max_tool_turns = 8
        reply_text = ""

        # Determine whether OpenAI execution is available
        openai_ready = is_openai_available()
        # Also check if caller monkeypatched bootcamp_service._is_openai_available
        if not openai_ready:
            try:
                from ..sms import bootcamp_service
                if hasattr(bootcamp_service, "_is_openai_available") and bootcamp_service._is_openai_available():
                    openai_ready = True
            except Exception:
                pass

        if not openai_ready:
            logger.error("AssistantRuntimeService unavailable: OpenAI is not configured.")
            raise AssistantRuntimeUnavailableError(
                "OPENAI_API_KEY is not configured or OpenAI SDK is unavailable for AssistantRuntimeService."
            )

        try:
            from openai import OpenAI

            openai_key = settings.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY") or ""
            client = OpenAI(api_key=openai_key)

            messages = list(assembled.messages)

            while turn_count < max_tool_turns:
                response = client.chat.completions.create(
                    model=configured_model,
                    messages=messages,
                    tools=tools,
                    tool_choice="auto",
                    temperature=effective_temp,
                    max_tokens=250,
                )
                choice = response.choices[0]
                tool_calls = getattr(choice.message, "tool_calls", None)

                if not (tool_calls and isinstance(tool_calls, (list, tuple))):
                    reply_text = choice.message.content or ""
                    break

                # Append assistant message with tool calls
                assistant_tool_msg: Dict[str, Any] = {
                    "role": "assistant",
                    "content": choice.message.content or "",
                    "tool_calls": [
                        {
                            "id": getattr(tc, "id", f"call_{i}"),
                            "type": "function",
                            "function": {
                                "name": tc.function.name,
                                "arguments": (
                                    tc.function.arguments
                                    if isinstance(tc.function.arguments, str)
                                    else json.dumps(tc.function.arguments)
                                ),
                            },
                        }
                        for i, tc in enumerate(tool_calls)
                    ],
                }
                messages.append(assistant_tool_msg)
                runtime_context.add_turn(
                    role="assistant",
                    content=choice.message.content or "",
                    source="assistant",
                    tool_calls=assistant_tool_msg["tool_calls"],
                )

                for tc in tool_calls:
                    func_name = tc.function.name
                    raw_args = tc.function.arguments
                    if isinstance(raw_args, str):
                        try:
                            parsed_args = json.loads(raw_args)
                        except Exception:
                            parsed_args = {}
                    elif isinstance(raw_args, dict):
                        parsed_args = dict(raw_args)
                    else:
                        parsed_args = {}

                    # Server-enforced tool execution
                    canonical_args_json = json.dumps(parsed_args, sort_keys=True, default=str)
                    call_key = (func_name, canonical_args_json)
                    already_failed = call_key in failed_tool_calls

                    tool_result = tool_engine.execute_tool(
                        tool_name=func_name,
                        arguments=parsed_args,
                        context=runtime_context,
                        db=db,
                    )

                    if isinstance(tool_result, dict) and tool_result.get("success") is False:
                        failed_tool_counts[func_name] = failed_tool_counts.get(func_name, 0) + 1
                        failed_tool_calls.add(call_key)
                        if already_failed or failed_tool_counts[func_name] >= 2:
                            tool_result = dict(tool_result)
                            tool_result["stop_retrying"] = True
                            tool_result["retry_guidance"] = (
                                "This tool has already failed multiple times this turn. "
                                "Stop retrying it and reply directly to the customer using "
                                "the information or suggested_slots you already have."
                            )

                    call_id = getattr(tc, "id", f"call_{turn_count}_{func_name}")
                    res_json = json.dumps(tool_result)

                    executed_tools_audit.append(
                        sanitize_tool_audit(func_name, parsed_args, tool_result)
                    )
                    tool_outputs.append({"name": func_name, "output": tool_result})

                    messages.append({
                        "role": "tool",
                        "tool_call_id": call_id,
                        "content": res_json,
                    })
                    runtime_context.add_turn(
                        role="tool",
                        content=res_json,
                        source="assistant",
                        tool_call_id=call_id,
                    )

                turn_count += 1

            # Re-assemble prompt to update Tier 2 Tool Truth with live executed tools
            if executed_tools_audit:
                assembled = assembler.assemble(
                    context=runtime_context,
                    tenant_policy=effective_tenant_policy,
                    provider_overlay=provider_overlay,
                    style_profile=style_profile,
                    curated_memories=curated_memories,
                    style_examples=combined_style_examples,
                    conversation_state=effective_conversation_state,
                    db=db,
                    training_notes=custom_notes,
                    learned_facts=learned_facts,
                    style_prior=style_profile,
                    behavioural_rules=behavioural_rules,
                )

        except AssistantRuntimeUnavailableError:
            raise
        except Exception as exc:
            logger.exception("AssistantRuntimeService model loop execution error")
            sanitized_tools = [
                {
                    "name": str(t.get("name") or t.get("tool_name") or "unknown"),
                    "success": bool(t.get("success", False)),
                    "status": str(t.get("status") or ("success" if t.get("success") else "error")),
                    **(
                        {
                            "error_code": str(t["error_code"]),
                            "error_hint": str(t["error_hint"]),
                        }
                        if t.get("error_code")
                        else {}
                    ),
                }
                for t in executed_tools_audit
            ]
            raise AssistantRuntimeUpstreamError(
                f"Assistant LLM call failed: {exc}",
                executed_tools=sanitized_tools,
                turn_count=turn_count,
            ) from exc

        if not reply_text:
            booking_action_completed = False
            for item in tool_outputs:
                t_name = item.get("name")
                t_out = item.get("output") if isinstance(item.get("output"), dict) else {}
                if t_name in {"propose_booking", "confirm_booking_proposal", "create_booking"}:
                    if t_out.get("confirmation_sms_enqueued") or (
                        t_out.get("booking_id")
                        and not t_out.get("error")
                        and t_out.get("success", True)
                    ):
                        booking_action_completed = True
                        break
            if not booking_action_completed:
                flags = (
                    getattr(runtime_context, "evaluation_flags", None)
                    or getattr(runtime_context, "flags", None)
                    or {}
                )
                if flags.get("booking_confirmed") or flags.get("confirmation_sms_enqueued"):
                    booking_action_completed = True
            if not booking_action_completed:
                sanitized_tools = [
                    {
                        "name": str(t.get("name") or t.get("tool_name") or "unknown"),
                        "success": bool(t.get("success", False)),
                        "status": str(t.get("status") or ("success" if t.get("success") else "error")),
                        **(
                            {
                                "error_code": str(t["error_code"]),
                                "error_hint": str(t["error_hint"]),
                            }
                            if t.get("error_code")
                            else {}
                        ),
                    }
                    for t in executed_tools_audit
                ]
                raise AssistantRuntimeUpstreamError(
                    "Assistant LLM completed without producing a reply.",
                    executed_tools=sanitized_tools,
                    turn_count=turn_count,
                )

        # Serialize style examples used
        style_examples_used = [
            {
                "id": getattr(ex, "id", None),
                "intent": getattr(ex, "intent", ""),
                "client_message": getattr(ex, "client_message", getattr(ex, "user_query", "")),
                "assistant_reply": getattr(ex, "assistant_reply", getattr(ex, "ideal_response", "")),
                "category": getattr(ex, "category", "procedural"),
            }
            if not isinstance(ex, dict)
            else ex
            for ex in style_examples
        ]

        return RuntimeTurnResult(
            reply_text=reply_text,
            executed_tools=executed_tools_audit,
            assembled_prompt=assembled,
            style_examples_used=style_examples_used,
            turn_count=turn_count,
            distress_detected=distress_detected,
            situational_modulation_active=situational_modulation,
            runtime_context=runtime_context,
        )
