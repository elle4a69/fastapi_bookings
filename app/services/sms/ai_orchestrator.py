import os
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ...models.sms_account import SmsAccount
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.sms_outbox import SmsAiJob, SmsConversationEvent
from ...models.sms_knowledge import SmsKnowledgeEntry, SmsPromptProfile
from ...models.provider import Provider
from ...models.service import Service
from ...models.sms_bootcamp import SmsBootcampSettings
from .prompt_builder import UnifiedPromptBuilder
from .outbound_service import enqueue_outbound_message_transactional
from ..booking.conversational_booking_service import (
    _ensure_utc,
    confirm_sms_booking_proposal,
    format_confirmed_booking_sms,
    get_active_sms_proposal,
    is_explicit_booking_confirmation,
    is_explicit_booking_rejection,
    reject_sms_booking_proposal,
)

logger = logging.getLogger(__name__)

async def process_pending_sms_ai_jobs(db: Session) -> None:
    """Fetch and process enqueued AI jobs after their debounce delay."""
    now = datetime.now(timezone.utc)
    query = db.query(SmsAiJob).filter(
        SmsAiJob.status == "PENDING",
        (SmsAiJob.run_at.is_(None)) | (SmsAiJob.run_at <= now)
    ).order_by(SmsAiJob.id.asc()).limit(50)

    is_pg = (db.get_bind().dialect.name == "postgresql") if db.get_bind() else False
    if is_pg:
        query = query.with_for_update(skip_locked=True)

    jobs = query.all()
    
    for job in jobs:
        try:
            conversation = db.query(SmsConversation).filter(SmsConversation.id == job.conversation_id).first()
            if (
                not conversation
                or conversation.state != "auto-reply"
                or not getattr(conversation, "ai_enabled", True)
                or getattr(conversation, "is_blocked", False)
            ):
                job.status = "PROCESSED"
                job.run_at = datetime.now(timezone.utc)
                db.commit()
                continue

            account = None
            ai_mode = "autopilot"
            if conversation.sms_account_id is None:
                job.status = "PROCESSED"
                job.run_at = datetime.now(timezone.utc)
                db.commit()
                continue

            account = db.query(SmsAccount).filter(
                SmsAccount.id == conversation.sms_account_id,
                SmsAccount.tenant_id == conversation.tenant_id,
                SmsAccount.provider_id == conversation.provider_id,
                SmsAccount.is_enabled.is_(True),
            ).first()
            if not account or not account.ai_enabled or account.ai_mode not in {"draft", "autopilot"}:
                job.status = "PROCESSED"
                job.run_at = datetime.now(timezone.utc)
                db.commit()
                continue
            ai_mode = account.ai_mode

            # Run orchestrator logic; commit PROCESSED only after orchestration succeeds
            succeeded = await run_ai_orchestration(
                db, account, conversation, job.customer_turn_ref, ai_mode=ai_mode
            )
            job.status = "PROCESSED" if succeeded else "FAILED"
            job.run_at = datetime.now(timezone.utc)
            db.commit()

        except Exception:
            logger.exception("SMS AI job processing failed for job %s.", job.id)
            db.rollback()
            try:
                job.status = "FAILED"
                job.run_at = datetime.now(timezone.utc)
                db.commit()
            except Exception:
                logger.exception("Failed to persist FAILED status for SMS AI job %s.", job.id)
                db.rollback()

async def run_ai_orchestration(
    db: Session,
    account: Optional[SmsAccount],
    conversation: SmsConversation,
    turn_ref: str,
    ai_mode: str = "autopilot",
    use_tool_runtime: bool = False,
) -> bool:
    """Core AI processing turn. Handles Stage 2 deterministic confirmation before LLM,
    routes to OpenAI/AssistantRuntimeService, and fails closed on errors."""
    # 1. Fetch conversation history for this turn
    history_query = db.query(SmsMessage).filter(
        SmsMessage.conversation_id == conversation.id,
        SmsMessage.tenant_id == conversation.tenant_id,
        SmsMessage.provider_id == conversation.provider_id,
        SmsMessage.direction == "inbound",
    )
    if conversation.sms_account_id is not None:
        history_query = history_query.filter(SmsMessage.sms_account_id == conversation.sms_account_id)
    else:
        history_query = history_query.filter(SmsMessage.sms_account_id.is_(None))
    history_messages = history_query.order_by(SmsMessage.occurred_at.desc()).all()

    if not history_messages:
        return True

    # Consolidate burst: grab all messages in this turn (same turn_ref)
    burst_msgs = [m for m in history_messages if m.customer_turn_ref == turn_ref]
    if not burst_msgs:
        # Fallback to the latest message
        burst_msgs = [history_messages[0]]

    combined_body = " ".join([m.body for m in reversed(burst_msgs)])
    parent_id = burst_msgs[0].id
    effective_ai_mode = account.ai_mode if account else ai_mode
    conversation_state: Dict[str, Any] = {}

    # 1.5 Stage 2 Deterministic Server-Gated Confirmation (BEFORE any LLM call)
    active_proposal = get_active_sms_proposal(
        db,
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        for_update=True,
    )
    if active_proposal is not None and active_proposal.created_turn_ref != turn_ref:
        now_utc = datetime.now(timezone.utc)
        if _ensure_utc(active_proposal.expires_at) <= now_utc:
            active_proposal.status = "expired"
            active_proposal.updated_at = now_utc
            db.add(
                SmsConversationEvent(
                    tenant_id=conversation.tenant_id,
                    conversation_id=conversation.id,
                    type="booking_proposal_expired",
                    meta={"proposal_id": active_proposal.id},
                )
            )
            db.commit()
            active_proposal = None
            conversation_state["last_proposal_status"] = "expired"
        elif is_explicit_booking_rejection(combined_body):
            reject_sms_booking_proposal(
                db,
                tenant_id=conversation.tenant_id,
                provider_id=conversation.provider_id,
                conversation_id=conversation.id,
                proposal_id=active_proposal.id,
            )
            active_proposal = None
            conversation_state["last_proposal_status"] = "rejected"
        elif is_explicit_booking_confirmation(combined_body):
            if effective_ai_mode == "draft":
                conversation.state = "needs-review"
                draft_body = (
                    "Customer confirmed the proposed appointment. "
                    "Staff approval is required to finalize the booking."
                )
                draft_msg = enqueue_outbound_message_transactional(
                    db=db,
                    account=account,
                    conversation=conversation,
                    body=draft_body,
                    author_type="ai",
                    status="draft",
                    parent_message_id=parent_id,
                    customer_turn_ref=turn_ref,
                )
                db.add(
                    SmsConversationEvent(
                        tenant_id=conversation.tenant_id,
                        conversation_id=conversation.id,
                        type="booking_confirmation_requires_review",
                        meta={
                            "proposal_id": active_proposal.id,
                            "message_id": draft_msg.id,
                            "ai_mode": effective_ai_mode,
                            "requires_review": True,
                        },
                    )
                )
                db.commit()
                return True

            confirm_result = confirm_sms_booking_proposal(
                db,
                tenant_id=conversation.tenant_id,
                provider_id=conversation.provider_id,
                conversation_id=conversation.id,
                proposal_id=active_proposal.id,
                current_turn_ref=turn_ref,
            )
            if confirm_result.get("success"):
                confirm_reply = format_confirmed_booking_sms(confirm_result)
                ai_message = enqueue_outbound_message_transactional(
                    db=db,
                    account=account,
                    conversation=conversation,
                    body=confirm_reply,
                    author_type="ai",
                    status="queued",
                    parent_message_id=parent_id,
                    customer_turn_ref=turn_ref,
                )
                db.add(
                    SmsConversationEvent(
                        tenant_id=conversation.tenant_id,
                        conversation_id=conversation.id,
                        type="ai_reply_generated",
                        meta={
                            "message_id": ai_message.id,
                            "ai_mode": effective_ai_mode,
                            "requires_review": False,
                            "booking_id": confirm_result.get("booking_id"),
                            "proposal_id": active_proposal.id,
                        },
                    )
                )
                db.commit()
                return True

            if confirm_result.get("requires_escalation"):
                conversation.state = "needs-review"
                db.add(
                    SmsConversationEvent(
                        tenant_id=conversation.tenant_id,
                        conversation_id=conversation.id,
                        type="booking_escalation_required",
                        meta={
                            "proposal_id": active_proposal.id,
                            "reason": confirm_result.get("escalation_reason"),
                            "requires_review": True,
                        },
                    )
                )
                db.commit()
                return True

            if confirm_result.get("status") == "conflict":
                active_proposal = None
                conversation_state["last_proposal_status"] = "conflict"
                conversation_state["booking_conflict_notice"] = (
                    "The previously proposed time slot is no longer available. "
                    "Apologize briefly and offer fresh open slots."
                )

    if active_proposal is not None and active_proposal.status == "awaiting_confirmation":
        conversation_state["active_booking_proposal"] = {
            "proposal_id": active_proposal.id,
            "service_id": active_proposal.service_id,
            "start_time": _ensure_utc(active_proposal.start_time).isoformat(),
            "end_time": _ensure_utc(active_proposal.end_time).isoformat(),
            "service_mode": active_proposal.service_mode,
            "status": active_proposal.status,
            "expires_at": _ensure_utc(active_proposal.expires_at).isoformat(),
        }

    def _fail_closed(reason: str) -> bool:
        conversation.state = "needs-review"
        event = SmsConversationEvent(
            conversation_id=conversation.id,
            type="ai_orchestration_failed",
            meta={
                "reason": reason,
                "requires_review": True,
                "ai_mode": effective_ai_mode,
            },
        )
        db.add(event)
        db.commit()
        return False

    # 2. Check OpenAI Key availability and generate response
    from ...core.config import settings
    openai_key = settings.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY")
    ai_reply = None
    verified_via_tools = False

    if not openai_key or not str(openai_key).strip():
        logger.error(
            "OPENAI_API_KEY is not configured for SMS conversation %s; failing closed to staff review.",
            conversation.id,
        )
        return _fail_closed("openai_api_key_missing")
    try:
        if use_tool_runtime:
            turn_result = run_assistant_runtime_sms_turn(
                db=db,
                account=account,
                conversation=conversation,
                message_body=combined_body,
                turn_ref=turn_ref,
                conversation_state=conversation_state or None,
            )
            # Check if propose_booking triggered a fail-closed escalation (deposit / approval)
            if turn_result.runtime_context:
                for exec_rec in turn_result.runtime_context.tool_executions:
                    res = exec_rec.result if isinstance(exec_rec.result, dict) else {}
                    if exec_rec.tool_name == "propose_booking" and res.get("requires_escalation"):
                        conversation.state = "needs-review"
                        db.add(
                            SmsConversationEvent(
                                tenant_id=conversation.tenant_id,
                                conversation_id=conversation.id,
                                type="booking_escalation_required",
                                meta={
                                    "reason": res.get("escalation_reason"),
                                    "requires_review": True,
                                    "ai_mode": effective_ai_mode,
                                },
                            )
                        )
                        db.commit()
                        return True
            ai_reply = (turn_result.reply_text or "").strip()
            verified_via_tools = bool(turn_result.executed_tools)
        else:
            ai_reply = await call_openai_chat_completions(db, account, conversation, combined_body, turn_ref)
    except Exception:
        logger.exception(
            "OpenAI completion failed for SMS conversation %s; failing closed to staff review.",
            conversation.id,
        )
        return _fail_closed("openai_completion_failed")

    if not ai_reply:
        return True

    dynamic_request = _requires_verified_dynamic_data(combined_body)
    if ai_reply.startswith("[[HANDOFF"):
        conversation.state = "needs-review"
        event = SmsConversationEvent(
            conversation_id=conversation.id,
            type="ai_handoff_required",
            meta={"requires_review": True, "ai_mode": effective_ai_mode},
        )
        db.add(event)
        db.commit()
        return True

    # 3. Determine status: draft mode or autopilot
    status = "draft"
    if effective_ai_mode == "autopilot" and (not dynamic_request or verified_via_tools):
        status = "queued"
    else:
        conversation.state = "needs-review"
        
    # Enqueue AI response
    ai_message = enqueue_outbound_message_transactional(
        db=db,
        account=account,
        conversation=conversation,
        body=ai_reply,
        author_type="ai",
        status=status,
        parent_message_id=parent_id,
        customer_turn_ref=turn_ref
    )
    
    # Audit log event
    shadow_meta = getattr(conversation, "_last_shadow_metrics", None)
    event_meta = {
        "message_id": ai_message.id,
        "ai_mode": effective_ai_mode,
        "requires_review": status == "draft",
    }
    if shadow_meta:
        event_meta["shadow_metrics"] = shadow_meta

    event = SmsConversationEvent(
        conversation_id=conversation.id,
        type="ai_reply_generated",
        meta=event_meta,
    )
    db.add(event)
    db.commit()
    return True

def run_assistant_runtime_sms_turn(
    db: Session,
    account: Optional[SmsAccount],
    conversation: SmsConversation,
    message_body: str,
    turn_ref: str,
    conversation_state: Optional[Dict[str, Any]] = None,
):
    """Execute a live SMS turn through AssistantRuntimeService with Stage 1 booking tools."""
    from ..assistant.runtime_context import ClientInfo, RuntimeContext
    from ..assistant.runtime_service import AssistantRuntimeService

    context = RuntimeContext(
        tenant_id=conversation.tenant_id,
        provider_id=conversation.provider_id,
        channel_type="sms",
        channel_account_id=conversation.sms_account_id,
        conversation_id=conversation.id,
        client=ClientInfo(
            id=conversation.client_id,
            phone=conversation.customer_address,
        ),
    )
    context.set_flag("turn_ref", turn_ref)

    prior_query = db.query(SmsMessage).filter(
        SmsMessage.conversation_id == conversation.id,
        SmsMessage.tenant_id == conversation.tenant_id,
        SmsMessage.provider_id == conversation.provider_id,
        SmsMessage.direction.in_(("inbound", "outbound", "draft")),
        SmsMessage.status.notin_(("failed", "discarded")),
    )
    if conversation.sms_account_id is not None:
        prior_query = prior_query.filter(SmsMessage.sms_account_id == conversation.sms_account_id)
    else:
        prior_query = prior_query.filter(SmsMessage.sms_account_id.is_(None))

    for msg in prior_query.order_by(SmsMessage.occurred_at.asc()).all():
        if msg.customer_turn_ref == turn_ref and msg.direction == "inbound":
            continue
        role = "user" if msg.direction == "inbound" else "assistant"
        source = "client" if msg.direction == "inbound" else "assistant"
        context.add_turn(role=role, content=msg.body, source=source)

    return AssistantRuntimeService.execute_turn(
        db=db,
        runtime_context=context,
        user_message=message_body,
        is_simulation=False,
        allow_booking_mutations=True,
        conversation_state=conversation_state,
    )


async def call_openai_chat_completions(
    db: Session, 
    account: Optional[SmsAccount], 
    conversation: SmsConversation, 
    message_body: str,
    turn_ref: str
) -> str:
    """Extract credentials, assemble prompt payload, call OpenAI, and parse response."""
    import os
    import time
    import httpx
    from sqlalchemy import or_

    # 1. Extract API key from server-side config only
    from ...core.config import settings
    api_key = settings.OPENAI_API_KEY
    if not api_key:
        api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        raise ValueError("OpenAI API Key is missing.")

    # 2. Assemble prompt hierarchy via UnifiedPromptBuilder
    # Global tenant prompt
    global_prompt = db.query(SmsPromptProfile).filter(
        SmsPromptProfile.tenant_id == conversation.tenant_id,
        SmsPromptProfile.provider_id.is_(None),
        SmsPromptProfile.sms_account_id.is_(None),
        SmsPromptProfile.is_active == True,
    ).first()
    tenant_policy = global_prompt.system_prompt if (global_prompt and global_prompt.system_prompt) else None

    # Provider instructions / line prompt fallback
    provider_instructions = None
    if conversation.provider_id is not None:
        p_profile = db.query(SmsPromptProfile).filter(
            SmsPromptProfile.tenant_id == conversation.tenant_id,
            SmsPromptProfile.provider_id == conversation.provider_id,
            SmsPromptProfile.sms_account_id.is_(None),
            SmsPromptProfile.is_active == True,
        ).first()
        if p_profile and p_profile.system_prompt:
            provider_instructions = p_profile.system_prompt
    line_prompt = getattr(account, "line_prompt", None) if account else None
    if not provider_instructions and line_prompt:
        provider_instructions = line_prompt

    # Style Lab profile & custom training notes from SmsBootcampSettings
    bootcamp_settings = db.query(SmsBootcampSettings).filter(
        SmsBootcampSettings.tenant_id == conversation.tenant_id
    ).first()
    style_profile = bootcamp_settings.active_style_profile if (bootcamp_settings and bootcamp_settings.active_style_profile) else None
    custom_notes = bootcamp_settings.custom_training_notes if (bootcamp_settings and bootcamp_settings.custom_training_notes) else None

    # Structured provider & services configuration
    provider = None
    services = []
    if conversation.provider_id is not None:
        provider = db.query(Provider).filter(
            Provider.id == conversation.provider_id,
            Provider.tenant_id == conversation.tenant_id,
        ).first()
        services = db.query(Service).filter(
            Service.tenant_id == conversation.tenant_id,
            Service.active == True,
        ).all()

    # Phase 11 & 13: Live learned-context retrieval exclusively via Knowledge Gateway / Graphiti (Specs 26, 46, 54, 65)
    from ..knowledge.gateway import knowledge_gateway
    from ..knowledge.types import RetrievalQuery

    retrieval_query = RetrievalQuery(
        tenant_id=conversation.tenant_id,
        provider_id=conversation.provider_id,
        query=message_body,
    )
    retrieval_result = knowledge_gateway.retrieve(retrieval_query, db=db)

    if hasattr(conversation, "id") and conversation.id:
        conversation._last_shadow_metrics = retrieval_result.metadata if retrieval_result else None
        try:
            from ...models.sms_outbox import SmsConversationEvent
            event = SmsConversationEvent(
                conversation_id=conversation.id,
                type="knowledge_retrieved",
                meta=retrieval_result.metadata if retrieval_result else {},
            )
            db.add(event)
        except Exception:
            pass

    # Chronological conversation history
    prior_db_query = db.query(SmsMessage).filter(
        SmsMessage.conversation_id == conversation.id,
        SmsMessage.tenant_id == conversation.tenant_id,
        SmsMessage.provider_id == conversation.provider_id,
        SmsMessage.direction.in_(("inbound", "outbound", "draft")),
        SmsMessage.status.notin_(("failed", "discarded")),
    )
    if conversation.sms_account_id is not None:
        prior_db_query = prior_db_query.filter(SmsMessage.sms_account_id == conversation.sms_account_id)
    else:
        prior_db_query = prior_db_query.filter(SmsMessage.sms_account_id.is_(None))
    prior_db_messages = prior_db_query.order_by(SmsMessage.occurred_at.asc()).all()

    prior_messages = [m for m in prior_db_messages if m.customer_turn_ref != turn_ref]

    # Customer familiarity
    is_new_customer = getattr(conversation, "client_id", None) is None or len(prior_db_messages) <= 1

    # Compile layered prompt hierarchy via UnifiedPromptBuilder
    builder = (
        UnifiedPromptBuilder(tenant_id=conversation.tenant_id, provider_id=conversation.provider_id)
        .with_core_safety()
        .with_tenant_policy(tenant_policy)
        .with_provider_profile(
            text=provider_instructions,
            style_profile=style_profile,
            custom_notes=custom_notes,
        )
    )
    # Only attach structured configuration when active provider profile exists or services are configured
    if services and (provider_instructions != line_prompt or not line_prompt):
        builder.with_structured_config(provider=provider, services=services)

    builder.with_retrieval_result(retrieval_result).with_spec_54(True)

    builder.apply_situational_modulation(
        customer_text=message_body,
        prior_turns=prior_messages,
        is_new_customer=is_new_customer,
    ).with_history(history=prior_messages, current_message=message_body)

    messages = builder.build_messages_payload(discrete_system_messages=True)

    # 6. Call OpenAI using Gateway
    from ..gateway.responses_client import generate_response

    try:
        result = await generate_response(
            tenant_id=conversation.tenant_id,
            messages=messages,
            policy_name="luna",
            api_key=api_key
        )
        reply = result["choices"][0]["message"]["content"].strip()
        return reply
    except Exception:
        logger.exception("OpenAI gateway request failed.")
        raise


def _requires_verified_dynamic_data(message_body: str) -> bool:
    normalized = message_body.lower()
    dynamic_terms = (
        "available",
        "availability",
        "appointment",
        "book",
        "cancel",
        "cost",
        "date",
        "link",
        "pay",
        "price",
        "reschedule",
        "slot",
        "time",
        "today",
        "tomorrow",
    )
    return any(term in normalized for term in dynamic_terms)


def _safe_local_reply(
    db: Session,
    conversation: SmsConversation,
    message_body: str,
) -> str:
    """Answer only static approved knowledge; dynamic requests require review."""

    if _requires_verified_dynamic_data(message_body):
        return "[[HANDOFF: live data verification required]]"

    normalized = message_body.strip().lower()
    from ..knowledge.gateway import knowledge_gateway
    from ..knowledge.types import RetrievalQuery
    try:
        res = knowledge_gateway.retrieve(
            RetrievalQuery(
                tenant_id=conversation.tenant_id,
                provider_id=conversation.provider_id,
                query=message_body,
            ),
            db=db,
        )
        if res and res.facts:
            for fact in res.facts:
                fact_text = fact.text if hasattr(fact, "text") else str(fact)
                keywords = [word.lower() for word in fact_text.split() if len(word) > 2]
                if any(word in normalized for word in keywords) or fact_text.lower() in normalized or normalized in fact_text.lower():
                    return fact_text
    except Exception:
        pass

    return "[[HANDOFF: inquiry requires staff assistance]]"

def run_local_rules_engine(
    db: Session, 
    account: Optional[SmsAccount], 
    conversation: SmsConversation, 
    message_body: str,
    compiled_rules: Optional[List[Dict[str, Any]]] = None
) -> str:
    """Return approved static knowledge or fail closed for staff review.

    Booking, cancellation, pricing, and availability actions deliberately do
    not exist in this fallback. Those actions require the authoritative,
    explicitly confirmed conversational-booking workflow.
    """

    return _safe_local_reply(db, conversation, message_body)
