import os
import re
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Dict, Any, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ...core.clock import tenant_now
from ...models.sms_account import SmsAccount
from ...models.sms_arrival import SmsArrivalSession
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.sms_outbox import SmsAiJob, SmsConversationEvent
from ...models.sms_knowledge import SmsKnowledgeEntry, SmsPromptProfile
from ...models.provider import Provider
from ...models.service import Service
from ...models.sms_bootcamp import SmsBootcampSettings
from ...models.operational_settings import TenantOperationalSettings
from ...models.tenant import Tenant
from .prompt_builder import UnifiedPromptBuilder
from .outbound_service import (
    enqueue_outbound_message_transactional,
    evaluate_anti_banter_windup,
    identical_ai_reply_exists_for_customer_turn,
    sanitize_outgoing_urls,
    suppress_recently_sent_links,
    suppress_unrequested_payment_details,
    unsafe_ai_reply_reason,
)
from .operational_settings_service import (
    get_active_daily_agent_note,
    normalize_custom_qa_rules,
)


HANDOFF_RE = re.compile(r"\[\[HANDOFF(?::\s*(.*?))?\s*\]\]", re.IGNORECASE | re.DOTALL)
_INTERNAL_TIMESTAMP_PREFIX_RE = re.compile(
    r"^(?:\[(?:Sent|Received|Processing now):[^\]]*\]\s*)+",
    re.IGNORECASE,
)


def strip_internal_timestamp_prefixes(text: str) -> str:
    """Strip any leaked internal history timestamp prefixes from outbound AI SMS replies."""
    if not text:
        return ""
    return _INTERNAL_TIMESTAMP_PREFIX_RE.sub("", text).strip()


def match_custom_qa_rule(
    rules: Any,
    message_body: str,
) -> Optional[Dict[str, Any]]:
    """Return the first enabled custom Q&A rule whose trigger matches message_body (case-insensitive)."""
    body_lower = str(message_body or "").strip().lower()
    if not body_lower:
        return None
    for rule in normalize_custom_qa_rules(rules):
        if not rule.get("enabled", True):
            continue
        trigger = str(rule.get("trigger") or "").strip().lower()
        if trigger and trigger in body_lower:
            return rule
    return None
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

AI_JOB_LEASE_SECONDS = 90


def _get_tenant_ai_toggles(db: Session, tenant_id: int) -> Tuple[bool, bool]:
    """Return (global_ai_enabled, training_mode_enabled) for a tenant."""
    row = (
        db.query(
            TenantOperationalSettings.global_ai_enabled,
            TenantOperationalSettings.training_mode_enabled,
        )
        .filter(TenantOperationalSettings.tenant_id == tenant_id)
        .first()
    )
    if row is None:
        return True, False
    return bool(row[0]), bool(row[1])


def _tenant_timezone(db: Session, tenant_id: int) -> Tuple[ZoneInfo, str]:
    tenant = db.query(Tenant.timezone).filter(Tenant.id == tenant_id).first()
    tz_name = (tenant[0] if tenant and tenant[0] else None) or "Australia/Sydney"
    try:
        return ZoneInfo(tz_name), tz_name
    except ZoneInfoNotFoundError:
        return ZoneInfo("Australia/Sydney"), "Australia/Sydney"


def _format_local_timestamp(dt: Optional[datetime], tz: ZoneInfo) -> str:
    if dt is None:
        return ""
    utc_dt = _ensure_utc(dt)
    return utc_dt.astimezone(tz).strftime("%A %d %B %Y, %I:%M %p %Z")


def human_replied_after(
    db: Session,
    conversation_id: int,
    received_at: datetime,
) -> bool:
    """Return True when staff replied in this conversation after received_at."""
    received_utc = _ensure_utc(received_at)
    staff_msg = (
        db.query(SmsMessage.id)
        .filter(
            SmsMessage.conversation_id == conversation_id,
            SmsMessage.direction == "outbound",
            SmsMessage.author_type == "staff",
            SmsMessage.status.notin_(("failed", "discarded", "cancelled")),
            SmsMessage.occurred_at > received_utc,
        )
        .first()
    )
    if staff_msg is not None:
        return True
    staff_event = (
        db.query(SmsConversationEvent.id)
        .filter(
            SmsConversationEvent.conversation_id == conversation_id,
            SmsConversationEvent.type == "staff_replied",
            SmsConversationEvent.created_at > received_utc,
        )
        .first()
    )
    return staff_event is not None


def latest_customer_message(db: Session, conversation_id: int) -> Optional[SmsMessage]:
    return (
        db.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conversation_id,
            SmsMessage.direction == "inbound",
            SmsMessage.status.notin_(("failed", "discarded", "cancelled")),
        )
        .order_by(SmsMessage.occurred_at.desc(), SmsMessage.id.desc())
        .first()
    )


def is_latest_customer_turn(
    db: Session,
    conversation_id: int,
    *,
    source_message_id: Optional[int] = None,
    turn_ref: Optional[str] = None,
) -> bool:
    """Only the newest inbound message/turn may own the reply for a customer burst."""
    latest = latest_customer_message(db, conversation_id)
    if latest is None:
        return False
    if source_message_id is not None:
        return latest.id == source_message_id
    if turn_ref:
        return latest.customer_turn_ref == turn_ref
    return True


def _has_active_arrival_or_workflow(
    db: Session,
    conversation: SmsConversation,
) -> Optional[str]:
    active_arrival = (
        db.query(SmsArrivalSession.id)
        .filter(
            SmsArrivalSession.conversation_id == conversation.id,
            SmsArrivalSession.arrived_at.isnot(None),
            SmsArrivalSession.acknowledged_at.is_(None),
        )
        .first()
    )
    if active_arrival is not None:
        return "active_arrival_session"

    from ..booking.appointment_workflow_service import has_active_appointment_workflow_case

    if has_active_appointment_workflow_case(
        db,
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        client_id=conversation.client_id,
    ):
        return "active_appointment_workflow"
    return None


def _collect_consecutive_inbound_burst(
    chronological_messages: List[SmsMessage],
) -> List[SmsMessage]:
    """Collect all consecutive inbound messages since the last non-draft outbound reply."""
    burst: List[SmsMessage] = []
    for msg in reversed(chronological_messages):
        if msg.direction == "inbound":
            burst.append(msg)
        elif msg.direction == "outbound" and msg.status not in {"draft", "failed", "discarded", "cancelled"}:
            break
    burst.reverse()
    return burst


async def _process_first_contact_autoresponder_job(
    db: Session,
    account: SmsAccount,
    conversation: SmsConversation,
    job: SmsAiJob,
) -> bool:
    """Execute a delayed first-contact autoresponder job with full safety checks."""
    if not account.autoresponder_enabled or not account.autoresponder_text:
        return True

    hard_stop = _has_active_arrival_or_workflow(db, conversation)
    if hard_stop:
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_skipped",
                meta={"reason": hard_stop, "job_type": "first_contact_autoresponder"},
            )
        )
        db.commit()
        return True

    source_msg = None
    if job.source_message_id is not None:
        source_msg = db.query(SmsMessage).filter(SmsMessage.id == job.source_message_id).first()
    ref_time = (
        source_msg.occurred_at
        if source_msg and source_msg.occurred_at
        else (job.created_at or tenant_now(conversation.tenant_id, db))
    )
    if human_replied_after(db, conversation.id, ref_time):
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_skipped",
                meta={"reason": "human_replied_after", "job_type": "first_contact_autoresponder"},
            )
        )
        db.commit()
        return True

    reply_body = account.autoresponder_text.replace("{name}", "there")

    enqueue_outbound_message_transactional(
        db=db,
        account=account,
        conversation=conversation,
        body=reply_body,
        author_type="fixed_autoresponder",
        parent_message_id=source_msg.id if source_msg else None,
        customer_turn_ref=job.customer_turn_ref,
    )
    db.add(
        SmsConversationEvent(
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            type="autoresponder_triggered",
            meta={
                "message_id": source_msg.id if source_msg else None,
                "delayed": True,
            },
        )
    )
    db.commit()
    return True


async def process_pending_sms_ai_jobs(
    db: Session,
    *,
    tenant_id: Optional[int] = None,
    exclude_sandbox: bool = False,
    now: Optional[datetime] = None,
) -> None:
    """Fetch, claim/reclaim to PROCESSING with a 90s lease, and process AI & delayed autoresponder jobs."""
    from ...core.clock import tenant_now
    from ...models.tenant import Tenant

    now = now or tenant_now(tenant_id, db)
    eligible_filter = or_(
        (SmsAiJob.status == "PENDING")
        & ((SmsAiJob.run_at.is_(None)) | (SmsAiJob.run_at <= now)),
        (SmsAiJob.status == "PROCESSING")
        & ((SmsAiJob.lease_expires_at.is_(None)) | (SmsAiJob.lease_expires_at <= now)),
    )
    query = db.query(SmsAiJob).filter(eligible_filter)
    if tenant_id is not None:
        query = query.filter(SmsAiJob.tenant_id == tenant_id)
    elif exclude_sandbox:
        query = query.join(Tenant, Tenant.id == SmsAiJob.tenant_id).filter(
            Tenant.is_sandbox.is_(False)
        )
    query = query.order_by(SmsAiJob.id.asc()).limit(50)

    is_pg = (db.get_bind().dialect.name == "postgresql") if db.get_bind() else False
    if is_pg:
        query = query.with_for_update(skip_locked=True)

    candidate_jobs = query.all()
    if not candidate_jobs:
        return

    # Claim jobs to PROCESSING with lease and commit BEFORE running LLM calls so inner commits never drop row locks
    lease_until = now + timedelta(seconds=AI_JOB_LEASE_SECONDS)
    claimed_job_ids: List[int] = []
    for job in candidate_jobs:
        rows = (
            db.query(SmsAiJob)
            .filter(SmsAiJob.id == job.id, eligible_filter)
            .update(
                {"status": "PROCESSING", "lease_expires_at": lease_until},
                synchronize_session=False,
            )
        )
        if rows > 0:
            claimed_job_ids.append(job.id)
    db.commit()

    for job_id in claimed_job_ids:
        job = db.query(SmsAiJob).filter(SmsAiJob.id == job_id).first()
        if not job or job.status != "PROCESSING":
            continue
        try:
            conversation = db.query(SmsConversation).filter(SmsConversation.id == job.conversation_id).first()
            if (
                not conversation
                or getattr(conversation, "deleted_at", None) is not None
                or conversation.state != "auto-reply"
                or not getattr(conversation, "ai_enabled", True)
                or getattr(conversation, "is_blocked", False)
            ):
                job.status = "PROCESSED"
                job.run_at = tenant_now(job.tenant_id, db)
                job.lease_expires_at = None
                db.commit()
                continue

            if conversation.sms_account_id is None:
                job.status = "PROCESSED"
                job.run_at = tenant_now(job.tenant_id, db)
                job.lease_expires_at = None
                db.commit()
                continue

            account = db.query(SmsAccount).filter(
                SmsAccount.id == conversation.sms_account_id,
                SmsAccount.tenant_id == conversation.tenant_id,
                SmsAccount.provider_id == conversation.provider_id,
                SmsAccount.is_enabled.is_(True),
            ).first()
            if not account:
                job.status = "PROCESSED"
                job.run_at = tenant_now(job.tenant_id, db)
                job.lease_expires_at = None
                db.commit()
                continue

            job_type = getattr(job, "job_type", None) or "ai_reply"
            if job_type == "first_contact_autoresponder":
                succeeded = await _process_first_contact_autoresponder_job(db, account, conversation, job)
                job.status = "PROCESSED" if succeeded else "FAILED"
                job.run_at = tenant_now(job.tenant_id, db)
                job.lease_expires_at = None
                db.commit()
                continue

            global_ai_enabled, training_mode_enabled = _get_tenant_ai_toggles(
                db, conversation.tenant_id
            )
            if not global_ai_enabled:
                db.add(
                    SmsConversationEvent(
                        tenant_id=conversation.tenant_id,
                        conversation_id=conversation.id,
                        type="ai-reply-skipped",
                        meta={
                            "reason": "global-ai-off",
                            "job_id": job.id,
                            "turn_ref": job.customer_turn_ref,
                        },
                    )
                )
                job.status = "PROCESSED"
                job.run_at = tenant_now(job.tenant_id, db)
                job.lease_expires_at = None
                db.commit()
                continue

            if not account.ai_enabled or account.ai_mode not in {"draft", "autopilot"}:
                job.status = "PROCESSED"
                job.run_at = tenant_now(job.tenant_id, db)
                job.lease_expires_at = None
                db.commit()
                continue

            ai_mode = "draft" if training_mode_enabled else account.ai_mode
            succeeded = await run_ai_orchestration(
                db,
                account,
                conversation,
                job.customer_turn_ref,
                ai_mode=ai_mode,
                use_tool_runtime=True,
                source_message_id=getattr(job, "source_message_id", None),
            )
            job.status = "PROCESSED" if succeeded else "FAILED"
            job.run_at = tenant_now(job.tenant_id, db)
            job.lease_expires_at = None
            db.commit()

        except Exception:
            logger.exception("SMS AI job processing failed for job %s.", job_id)
            db.rollback()
            try:
                failed_job = db.query(SmsAiJob).filter(SmsAiJob.id == job_id).first()
                if failed_job is not None:
                    failed_job.status = "FAILED"
                    failed_job.run_at = tenant_now(failed_job.tenant_id, db)
                    failed_job.lease_expires_at = None
                    db.commit()
            except Exception:
                logger.exception("Failed to persist FAILED status for SMS AI job %s.", job_id)
                db.rollback()

async def run_ai_orchestration(
    db: Session,
    account: Optional[SmsAccount],
    conversation: SmsConversation,
    turn_ref: str,
    ai_mode: str = "autopilot",
    use_tool_runtime: bool = False,
    source_message_id: Optional[int] = None,
) -> bool:
    """Core AI processing turn. Enforces full burst merge, human/latest-turn/arrival/workflow guards,
    Stage 2 deterministic confirmation, bulk campaign context injection, tool runtime, and outbound safety filters."""
    # 1. Fetch full chronological conversation history (inbound, outbound, draft)
    all_msg_query = db.query(SmsMessage).filter(
        SmsMessage.conversation_id == conversation.id,
        SmsMessage.tenant_id == conversation.tenant_id,
        SmsMessage.provider_id == conversation.provider_id,
        SmsMessage.direction.in_(("inbound", "outbound", "draft")),
        SmsMessage.status.notin_(("failed", "discarded", "cancelled")),
    )
    if conversation.sms_account_id is not None:
        all_msg_query = all_msg_query.filter(SmsMessage.sms_account_id == conversation.sms_account_id)
    else:
        all_msg_query = all_msg_query.filter(SmsMessage.sms_account_id.is_(None))
    all_messages = all_msg_query.order_by(SmsMessage.occurred_at.asc(), SmsMessage.id.asc()).all()

    inbound_messages = [m for m in all_messages if m.direction == "inbound"]
    if not inbound_messages:
        return True

    # Full consecutive inbound burst merge since the last non-draft outbound reply
    burst_msgs = _collect_consecutive_inbound_burst(all_messages)
    if not burst_msgs:
        burst_msgs = [m for m in inbound_messages if m.customer_turn_ref == turn_ref]
    if not burst_msgs:
        burst_msgs = [inbound_messages[-1]]

    combined_body = "\n".join(m.body.strip() for m in burst_msgs if (m.body or "").strip())
    if not combined_body:
        return True

    latest_inbound = burst_msgs[-1]
    parent_id = latest_inbound.id
    burst_received_at = _ensure_utc(
        burst_msgs[0].occurred_at or burst_msgs[0].received_at or tenant_now(conversation.tenant_id, db)
    )
    global_ai_enabled, training_mode_enabled = _get_tenant_ai_toggles(
        db, conversation.tenant_id
    )
    if not global_ai_enabled:
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai-reply-skipped",
                meta={"reason": "global-ai-off", "turn_ref": turn_ref},
            )
        )
        db.commit()
        return True
    effective_ai_mode = "draft" if training_mode_enabled else (account.ai_mode if account else ai_mode)
    conversation_state: Dict[str, Any] = {}

    # 1a. Pre-LLM Guards: latest customer turn, human_replied_after, arrival & workflow hard-stop
    if not is_latest_customer_turn(
        db,
        conversation.id,
        source_message_id=source_message_id,
        turn_ref=turn_ref if source_message_id is None else None,
    ):
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_skipped",
                meta={"reason": "superseded_customer_turn", "turn_ref": turn_ref},
            )
        )
        db.commit()
        return True

    if human_replied_after(db, conversation.id, burst_received_at):
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_skipped",
                meta={"reason": "human_replied_after", "turn_ref": turn_ref},
            )
        )
        db.commit()
        return True

    hard_stop_reason = _has_active_arrival_or_workflow(db, conversation)
    if hard_stop_reason is not None:
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_skipped",
                meta={"reason": hard_stop_reason, "turn_ref": turn_ref},
            )
        )
        db.commit()
        return True

    # 1b. Bulk SMS campaign context injection (Tier 9 in prompt_policy.py)
    tenant_tz, tenant_tz_name = _tenant_timezone(db, conversation.tenant_id)
    if account is not None:
        from .bulk_campaign_service import build_recent_bulk_campaign_context

        bulk_ctx = build_recent_bulk_campaign_context(
            db=db,
            tenant_id=conversation.tenant_id,
            sms_account_id=account.id,
            customer_phone=conversation.customer_address,
            timezone_name=tenant_tz_name,
        )
        if bulk_ctx:
            conversation_state["recent_bulk_campaign_context"] = bulk_ctx

    # 1.5 Stage 2 Deterministic Server-Gated Confirmation (BEFORE any LLM call)
    active_proposal = get_active_sms_proposal(
        db,
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        for_update=True,
    )
    if active_proposal is not None and active_proposal.created_turn_ref != turn_ref:
        now_utc = tenant_now(conversation.tenant_id, db)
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

    # 1b. Deterministic Custom Q&A Rules Engine (pre-LLM, tenant-scoped)
    qa_op_cfg = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == conversation.tenant_id)
        .first()
    )
    matched_qa = (
        match_custom_qa_rule(qa_op_cfg.custom_qa_rules_json, combined_body)
        if qa_op_cfg is not None
        else None
    )
    if matched_qa is not None:
        qa_reply = sanitize_outgoing_urls(str(matched_qa["reply"]).strip()) or str(
            matched_qa["reply"]
        ).strip()
        unsafe_qa_reason = unsafe_ai_reply_reason(qa_reply)
        if not unsafe_qa_reason:
            qa_status = "draft" if effective_ai_mode == "draft" else "queued"
            qa_msg = enqueue_outbound_message_transactional(
                db=db,
                account=account,
                conversation=conversation,
                body=qa_reply,
                author_type="ai",
                status=qa_status,
                parent_message_id=parent_id,
                customer_turn_ref=turn_ref,
                ai_metadata={
                    "source": "custom_qa_rule",
                    "rule_id": matched_qa["id"],
                },
            )
            db.add(
                SmsConversationEvent(
                    tenant_id=conversation.tenant_id,
                    conversation_id=conversation.id,
                    type="custom_qa_rule_matched",
                    meta={
                        "rule_id": matched_qa["id"],
                        "message_id": qa_msg.id,
                        "status": qa_msg.status,
                    },
                )
            )
            db.commit()
            return True

    # 1c. Deterministic 5-Turn Anti-Banter Wind-Up Guardrail (pre-LLM)
    recent_turn_msgs = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conversation.id,
            SmsMessage.tenant_id == conversation.tenant_id,
            SmsMessage.status.notin_(("failed", "discarded", "cancelled")),
        )
        .order_by(SmsMessage.occurred_at.asc(), SmsMessage.id.asc())
        .all()
    )
    windup_reply = evaluate_anti_banter_windup(
        recent_turn_msgs,
        combined_body,
        threshold_turns=5,
        has_active_booking_context=bool(active_proposal is not None),
    )
    if windup_reply is not None:
        windup_status = "draft" if effective_ai_mode == "draft" else "queued"
        windup_msg = enqueue_outbound_message_transactional(
            db=db,
            account=account,
            conversation=conversation,
            body=windup_reply,
            author_type="ai",
            status=windup_status,
            parent_message_id=parent_id,
            customer_turn_ref=turn_ref,
            ai_metadata={"source": "anti_banter_windup"},
        )
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="anti_banter_windup_triggered",
                meta={
                    "threshold_turns": 5,
                    "message_id": windup_msg.id,
                    "status": windup_msg.status,
                },
            )
        )
        db.commit()
        return True

    def _fail_closed(reason: str, extra_meta: Optional[Dict[str, Any]] = None) -> bool:
        conversation.state = "needs-review"
        meta: Dict[str, Any] = {
            "reason": reason,
            "requires_review": True,
            "ai_mode": effective_ai_mode,
        }
        if extra_meta:
            meta.update(extra_meta)
        event = SmsConversationEvent(
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            type="ai_orchestration_failed",
            meta=meta,
        )
        db.add(event)
        db.commit()
        return False

    # 2. Check OpenAI Key availability and generate response
    from ...core.config import settings
    openai_key = settings.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY")
    ai_reply = None
    verified_via_tools = False
    booking_confirmed_in_turn = False
    confirmation_sms_enqueued_in_turn = False
    confirmed_booking_id: Optional[int] = None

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
                effective_ai_mode=effective_ai_mode,
                burst_messages=burst_msgs,
            )
            # Check if propose_booking triggered a fail-closed escalation or single-step confirmation
            if turn_result.runtime_context:
                for exec_rec in turn_result.runtime_context.tool_executions:
                    res = exec_rec.result if isinstance(exec_rec.result, dict) else {}
                    if exec_rec.tool_name == "signal_customer_arrival" and res.get("status") == "needs_review":
                        db.refresh(conversation, with_for_update=True)
                        if (conversation.state or '').lower() not in {'taken-over', 'human_takeover'}:
                            conversation.state = 'needs-review'
                        db.add(SmsConversationEvent(tenant_id=conversation.tenant_id,
                            conversation_id=conversation.id, type='arrival_sms_needs_review',
                            meta={'reason':'unbound_assistant_arrival','message_id':source_message_id}))
                        from ..booking.appointment_workflow_service import _post_assistant_message
                        from .transactional_stream import transactional_stream_events
                        with transactional_stream_events(db, conversation.tenant_id):
                            _post_assistant_message(db, tenant_id=conversation.tenant_id,
                                provider_id=conversation.provider_id, sender='system',
                                requires_alert=True, emit_sse=True,
                                text=f'Please review the arrival SMS in conversation #{conversation.id} and select the appointment.',
                                metadata={'conversation_id':conversation.id,'message_id':source_message_id})
                        db.commit()
                        return True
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
                    if exec_rec.tool_name in {"propose_booking", "confirm_booking_proposal", "create_booking"} and res.get("booking_id"):
                        booking_confirmed_in_turn = True
                        confirmed_booking_id = int(res["booking_id"])
                        if res.get("confirmation_sms_enqueued"):
                            confirmation_sms_enqueued_in_turn = True
            if confirmation_sms_enqueued_in_turn:
                db.add(
                    SmsConversationEvent(
                        tenant_id=conversation.tenant_id,
                        conversation_id=conversation.id,
                        type="ai_reply_short_circuited_confirmation_sms",
                        meta={
                            "turn_ref": turn_ref,
                            "booking_id": confirmed_booking_id,
                            "ai_mode": effective_ai_mode,
                        },
                    )
                )
                db.commit()
                return True
            ai_reply = (turn_result.reply_text or "").strip()
            verified_via_tools = bool(turn_result.executed_tools)
        else:
            ai_reply = await call_openai_chat_completions(db, account, conversation, combined_body, turn_ref, burst_messages=burst_msgs)
    except Exception as exc:
        logger.exception(
            "OpenAI completion failed for SMS conversation %s; failing closed to staff review.",
            conversation.id,
        )
        extra_meta: Dict[str, Any] = {}
        from ..assistant.runtime_service import AssistantRuntimeUpstreamError

        if isinstance(exc, AssistantRuntimeUpstreamError):
            raw_tools = getattr(exc, "executed_tools", None)
            if isinstance(raw_tools, list):
                extra_meta["executed_tools"] = [
                    {
                        "name": str(t.get("name") or t.get("tool_name") or "unknown"),
                        "success": bool(t.get("success", False)),
                        "status": str(t.get("status") or ("success" if t.get("success") else "error")),
                    }
                    for t in raw_tools
                    if isinstance(t, dict)
                ]
            exc_turn_count = getattr(exc, "turn_count", None)
            if exc_turn_count is not None:
                extra_meta["turn_count"] = int(exc_turn_count)
        from ..simulation.repair_service import is_upstream_quota_exhausted_error

        fail_reason = (
            "upstream_quota_exhausted"
            if is_upstream_quota_exhausted_error(exc)
            else "openai_completion_failed"
        )
        return _fail_closed(fail_reason, extra_meta=extra_meta or None)

    ai_reply = strip_internal_timestamp_prefixes(ai_reply or "")
    if not ai_reply:
        return True

    # 2a. Post-LLM Guards: re-verify latest turn and human_replied_after before queuing outbound SMS
    if not is_latest_customer_turn(
        db,
        conversation.id,
        source_message_id=source_message_id,
        turn_ref=turn_ref if source_message_id is None else None,
    ):
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_skipped",
                meta={"reason": "superseded_customer_turn_post_llm", "turn_ref": turn_ref},
            )
        )
        db.commit()
        return True

    if human_replied_after(db, conversation.id, burst_received_at):
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_skipped",
                meta={"reason": "human_replied_after_post_llm", "turn_ref": turn_ref},
            )
        )
        db.commit()
        return True

    dynamic_request = _requires_verified_dynamic_data(combined_body)
    handoff_match = HANDOFF_RE.search(ai_reply)
    if handoff_match:
        handoff_reason = (handoff_match.group(1) or "").strip()
        if not handoff_reason:
            handoff_reason = "Staff review required (assistant did not specify missing information)"
        conversation.state = "needs-review"
        event = SmsConversationEvent(
            tenant_id=conversation.tenant_id,
            conversation_id=conversation.id,
            type="ai_handoff_required",
            meta={
                "reason": handoff_reason,
                "requires_review": True,
                "ai_mode": effective_ai_mode,
                "source_message_id": source_message_id,
                "turn_ref": turn_ref,
            },
        )
        db.add(event)
        db.commit()
        return True

    # 2b. Outbound Safety Filters
    ai_reply = sanitize_outgoing_urls(ai_reply) or ""
    ai_reply = suppress_unrequested_payment_details(ai_reply, combined_body)
    ai_reply = suppress_recently_sent_links(ai_reply, all_messages, combined_body)
    unsafe_reason = unsafe_ai_reply_reason(
        ai_reply,
        requested_booking_confirmed=booking_confirmed_in_turn,
    )
    if unsafe_reason is not None:
        conversation.state = "needs-review"
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_blocked_unsafe",
                meta={
                    "reason": unsafe_reason,
                    "requires_review": True,
                    "ai_mode": effective_ai_mode,
                },
            )
        )
        db.commit()
        return True

    if identical_ai_reply_exists_for_customer_turn(db, conversation.id, burst_received_at, ai_reply):
        db.add(
            SmsConversationEvent(
                tenant_id=conversation.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_skipped",
                meta={"reason": "identical_reply_already_exists", "turn_ref": turn_ref},
            )
        )
        db.commit()
        return True

    # 3. Determine status: draft mode or autopilot
    status = "draft"
    hold_reason: Optional[str] = None
    if effective_ai_mode == "autopilot" and (not dynamic_request or verified_via_tools):
        status = "queued"
    else:
        conversation.state = "needs-review"
        if effective_ai_mode == "autopilot" and dynamic_request and not verified_via_tools:
            hold_reason = (
                "Dynamic availability or booking-change question answered without "
                "tool verification — please review the pending draft."
            )
        elif effective_ai_mode == "draft":
            hold_reason = "Draft mode is enabled — please review and approve the pending reply."
        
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
    if hold_reason:
        event_meta["reason"] = hold_reason
    if shadow_meta:
        event_meta["shadow_metrics"] = shadow_meta

    event = SmsConversationEvent(
        tenant_id=conversation.tenant_id,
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
    effective_ai_mode: Optional[str] = None,
    burst_messages: Optional[List[SmsMessage]] = None,
):
    """Execute a live SMS turn through AssistantRuntimeService with booking & arrival tools."""
    from ...models.location import Location, LocationProvider
    from ..assistant.runtime_context import ClientInfo, LocationInfo, RuntimeContext
    from ..assistant.runtime_service import AssistantRuntimeService

    mode = effective_ai_mode or (account.ai_mode if account else "autopilot")
    tenant_tz, tenant_tz_name = _tenant_timezone(db, conversation.tenant_id)
    now_local = tenant_now(conversation.tenant_id, db).astimezone(tenant_tz)

    loc_obj = None
    if conversation.provider_id is not None:
        loc_obj = (
            db.query(Location)
            .join(LocationProvider, LocationProvider.location_id == Location.id)
            .filter(
                Location.tenant_id == conversation.tenant_id,
                Location.active.is_(True),
                LocationProvider.provider_id == conversation.provider_id,
                LocationProvider.tenant_id == conversation.tenant_id,
            )
            .order_by(Location.id.asc())
            .first()
        )
    if loc_obj is None:
        loc_obj = (
            db.query(Location)
            .filter(
                Location.tenant_id == conversation.tenant_id,
                Location.active.is_(True),
            )
            .order_by(Location.id.asc())
            .first()
        )
    location_info = (
        LocationInfo(
            id=loc_obj.id,
            name=loc_obj.name,
            address=loc_obj.address,
            timezone=(loc_obj.timezone or tenant_tz_name or "UTC"),
        )
        if loc_obj is not None
        else None
    )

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
        location=location_info,
    )
    context.set_flag("turn_ref", turn_ref)
    if mode == "autopilot":
        context.set_flag("auto_confirm_in_autopilot", True)

    prior_query = db.query(SmsMessage).filter(
        SmsMessage.conversation_id == conversation.id,
        SmsMessage.tenant_id == conversation.tenant_id,
        SmsMessage.provider_id == conversation.provider_id,
        SmsMessage.direction.in_(("inbound", "outbound", "draft")),
        SmsMessage.status.notin_(("failed", "discarded", "cancelled")),
    )
    if conversation.sms_account_id is not None:
        prior_query = prior_query.filter(SmsMessage.sms_account_id == conversation.sms_account_id)
    else:
        prior_query = prior_query.filter(SmsMessage.sms_account_id.is_(None))

    burst_ids = {m.id for m in (burst_messages or [])}
    for msg in prior_query.order_by(SmsMessage.occurred_at.asc(), SmsMessage.id.asc()).all():
        if msg.id in burst_ids or (not burst_ids and msg.customer_turn_ref == turn_ref and msg.direction == "inbound"):
            continue
        ts_str = _format_local_timestamp(msg.occurred_at or msg.received_at, tenant_tz)
        if msg.direction == "inbound":
            role = "user"
            source = "client"
            content = f"[Received: {ts_str}]\n{msg.body}" if ts_str else msg.body
        elif msg.status == "draft" or msg.direction == "draft":
            role = "assistant"
            source = "assistant"
            prefix = f"[UNAPPROVED DRAFT, NOT AUTHORITATIVE - {ts_str}]" if ts_str else "[UNAPPROVED DRAFT, NOT AUTHORITATIVE]"
            content = f"{prefix}\n{msg.body}"
        else:
            role = "assistant"
            source = "assistant"
            content = msg.body
        context.add_turn(role=role, content=content, source=source)

    # Render timestamped active inbound burst + [Processing now: ...]
    if burst_messages:
        fragments = []
        for bm in burst_messages:
            ts_str = _format_local_timestamp(bm.occurred_at or bm.received_at, tenant_tz)
            text = (bm.body or "").strip()
            if text:
                fragments.append(f"[Received: {ts_str}]\n{text}" if ts_str else text)
        formatted_user_message = (
            "Newest inbound turn, in chronological order:\n"
            + "\n".join(fragments)
            + f"\n[Processing now: {now_local.strftime('%A %d %B %Y, %I:%M %p %Z')}]"
        )
    else:
        formatted_user_message = (
            f"{message_body}\n[Processing now: {now_local.strftime('%A %d %B %Y, %I:%M %p %Z')}]"
        )

    context.set_flag("customer_turn_ref", turn_ref)

    return AssistantRuntimeService.execute_turn(
        db=db,
        runtime_context=context,
        user_message=formatted_user_message,
        retrieval_query=message_body,
        is_simulation=False,
        allow_booking_mutations=True,
        conversation_state=conversation_state,
    )


async def call_openai_chat_completions(
    db: Session, 
    account: Optional[SmsAccount], 
    conversation: SmsConversation, 
    message_body: str,
    turn_ref: str,
    burst_messages: Optional[List[SmsMessage]] = None,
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
    active_daily_note = get_active_daily_agent_note(db, conversation.tenant_id)
    if active_daily_note:
        note_block = f"DAILY AGENT NOTE (ACTIVE TODAY):\n{active_daily_note}"
        tenant_policy = f"{tenant_policy}\n\n{note_block}" if tenant_policy else note_block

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
                tenant_id=conversation.tenant_id,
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

    burst_ids = {m.id for m in (burst_messages or [])}
    prior_messages = [
        m for m in prior_db_messages
        if m.id not in burst_ids and (burst_ids or m.customer_turn_ref != turn_ref)
    ]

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


_DYNAMIC_POLICY_EXCLUSION_RE = re.compile(
    r"\b(?:"
    r"cancellation\s+policy"
    r"|cancel(?:ling|lation)?\s+policy"
    r"|reschedul(?:e|ing)\s+policy"
    r"|policy\s+(?:on|for|around|about)\s+(?:cancel(?:ling|lation)?|reschedul(?:e|ing))"
    r"|what\s+if\s+i\s+(?:need|have)\s+to\s+(?:cancel|reschedule)"
    r"|if\s+i\s+(?:need|have)\s+to\s+(?:cancel|reschedule)\b[^.?]*\?"
    r")\b",
    re.IGNORECASE,
)

_DYNAMIC_NON_SCHEDULE_AVAILABILITY_RE = re.compile(
    r"\b(?:"
    r"(?:options|services|themes|packages|treatments|addons|add-ons|styles|extras|modes)\s+(?:are\s+)?available"
    r"|typical\s+availability"
    r"|usual\s+availability"
    r"|general\s+availability"
    r"|appreciate\b[^.?!]{0,40}\bavailability"
    r"|thanks?\s+for\b[^.?!]{0,40}\bavailability"
    r")\b",
    re.IGNORECASE,
)

_DYNAMIC_SCHEDULE_INTENT_RE = re.compile(
    r"(?:"
    r"\b(?:are\s+you|you)\s+(?:free|available)\b"
    r"|\b(?:free|available)\s+(?:at\s+\d|today|tonight|tomorrow|this\s+(?:morning|afternoon|evening|week|weekend)|next\s+\w+|on\s+(?:mon|tue|wed|thu|fri|sat|sun)\w*)\b"
    r"|\b(?:is|would)\s+(?:\d{1,2}(?::\d{2})?\s*(?:am|pm)?|today|tonight|tomorrow|this\s+\w+|next\s+\w+|(?:mon|tue|wed|thu|fri|sat|sun)\w*)\b[^.?!]{0,30}\b(?:available|free|open)\b"
    r"|\b(?:any|what|do\s+you\s+have(?:\s+any)?|got\s+any|have\s+any)\s+(?:open\s+)?(?:times?|slots?|openings?|availability)\b"
    r"|\bwhat(?:'s|\s+is)\s+your\s+availability\b"
    r"|\b(?:open|free|available)\s+slots?\b"
    r"|\bslots?\s+(?:are\s+)?(?:open|free|available)\b"
    r"|\b(?:have|got)\s+a\s+slot\b"
    r"|\bbook\s+(?:an?\s+)?(?:appointment|session|booking|time|slot)\b"
    r")",
    re.IGNORECASE,
)

_DYNAMIC_BOOKING_MUTATION_RE = re.compile(
    r"(?:"
    r"\b(?:cancel|reschedule|move|change)\s+(?:my|our|the|this|today'?s|tomorrow'?s)\s+(?:booking|appointment|session|time|slot|\d{1,2}(?::\d{2})?\s*(?:am|pm))\b"
    r"|\b(?:need|have|want|would\s+like|like)\s+to\s+(?:cancel|reschedule)\b"
    r"|\bcan\s+i\s+(?:cancel|reschedule)\b"
    r"|\bplease\s+(?:cancel|reschedule)\b"
    r"|\breschedule\s+(?:to|for)\b"
    r")",
    re.IGNORECASE,
)


def _requires_verified_dynamic_data(message_body: str) -> bool:
    if not message_body:
        return False
    schedule_text = _DYNAMIC_NON_SCHEDULE_AVAILABILITY_RE.sub(" ", message_body)
    if _DYNAMIC_SCHEDULE_INTENT_RE.search(schedule_text):
        return True
    mutation_text = _DYNAMIC_POLICY_EXCLUSION_RE.sub(" ", message_body)
    if _DYNAMIC_BOOKING_MUTATION_RE.search(mutation_text):
        return True
    return False
