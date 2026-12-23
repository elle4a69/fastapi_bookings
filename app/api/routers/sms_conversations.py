import hashlib
import logging
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ..deps import get_current_admin, get_current_tenant, get_db, DatabaseId
from ...models.tenant import Tenant
from ...models.user import User
from ...models.sms_account import SmsAccount
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.sms_outbox import SmsOutboundJob, SmsConversationEvent, SmsAiJob, SmsNote
from ...models.sms_receipt import SmsDeliveryReceipt
from ...models.bulk_sms import SmsOptOut
from ...models.sms_quick_tool import SmsQuickTool
from ...models.curated_memory import KnowledgeProposal
from ...models.learning_event import LearningEvent, compute_text_diff
from ...models.client import Client
from ...services.sms.pii_scrubber import scrub_pii
from ...services.sms.transports.base import normalize_sms_destination
from ...schemas.learning_event import LearningEventRead, LearningEventSummary
from ...schemas.sms_conversation import (
    SmsConversationResponse,
    SmsContactNameUpdate,
    SmsConversationControlsUpdate,
    SmsQuickToolItem,
    SmsQuickToolCreate,
    SmsAnswerInfoRequest,
    SmsCatchUpRequest,
    SmsDraftReviewRequest,
    SmsConversationActionRequest,
    SmsInternalNoteCreate,
    SmsCorrectionCreate,
    SmsBulkDraftDiscardRequest,
    SmsSimulateInboundRequest,
)
from ...schemas.sms_message import SmsMessageCreate, SmsMessageResponse
from ...services.sms.outbound_service import enqueue_outbound_message_transactional
from ...services.sms.quota_reservations import UNCONFIRMED, queued_key, reserve_sms_usage, settle_sms_usage
from ...services.sms.operations_service import (
    MMS_MAX_BYTES,
    SmsOperationConflict,
    cancel_pending_ai_jobs,
    find_oldest_catch_up_candidate,
    get_scoped_account,
    get_scoped_conversation,
    list_catch_up_candidates,
    load_mms_image_bytes,
    record_event,
    scoped_drafts,
    soft_delete_conversation,
    timeline_items,
    transition_conversation,
    validate_and_save_mms_image,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sms/conversations", tags=["sms-conversations"])

DEFAULT_QUICK_TOOLS = [
    {
        "slot_index": 0,
        "label": "ADDR",
        "content": "Our address is available on our main profile. Please let us know if you need directions or transit instructions!",
    },
    {
        "slot_index": 1,
        "label": "HOURS",
        "content": "We are open Monday to Friday from 9:00 AM to 5:00 PM, and Saturday 10:00 AM to 3:00 PM.",
    },
    {
        "slot_index": 2,
        "label": "LINK",
        "content": "You can view our available services and manage your appointment online at our booking link.",
    },
    {
        "slot_index": 3,
        "label": "PARKING",
        "content": "Dedicated customer parking is available on-site, with additional street parking nearby.",
    },
    {
        "slot_index": 4,
        "label": "POLICIES",
        "content": "Please notify us at least 24 hours in advance if you need to reschedule or cancel your appointment.",
    },
]


@router.post("/clear-pending-drafts")
async def clear_pending_drafts(
    cancel_ai_jobs: bool = True,
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Bulk-discard all pending AI/staff draft messages for the active tenant."""
    now = datetime.now(timezone.utc)
    draft_rows = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.tenant_id == tenant.id,
            SmsMessage.status == "draft",
        )
        .all()
    )
    touched_conv_ids: set[int] = set()
    for msg in draft_rows:
        msg.status = "discarded"
        if msg.conversation_id is not None:
            touched_conv_ids.add(msg.conversation_id)

    cancelled_jobs = 0
    if cancel_ai_jobs and touched_conv_ids:
        for cid in touched_conv_ids:
            cancelled_jobs += int(cancel_pending_ai_jobs(db, cid) or 0)

    for cid in touched_conv_ids:
        record_event(
            db,
            tenant_id=tenant.id,
            conversation_id=cid,
            event_type="bulk_pending_drafts_cleared",
            actor_id=admin.id,
            metadata={"cleared_at": now.isoformat()},
        )

    db.commit()
    return {
        "ok": True,
        "cleared_drafts": len(draft_rows),
        "cancelled_ai_jobs": cancelled_jobs,
    }


@router.post("/clear-review-tags")
async def clear_review_tags(
    tenant: Tenant = Depends(get_current_tenant),
    admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
) -> dict:
    """Bulk-clear 'needs-review' tags on active, non-blocked conversations for the active tenant."""
    now = datetime.now(timezone.utc)
    review_convs = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.tenant_id == tenant.id,
            SmsConversation.deleted_at.is_(None),
            SmsConversation.is_blocked.is_(False),
            SmsConversation.state == "needs-review",
        )
        .all()
    )
    for conv in review_convs:
        next_state = "auto-reply" if getattr(conv, "ai_enabled", True) else "human-active"
        conv.state = next_state
        conv.updated_at = now
        record_event(
            db,
            tenant_id=tenant.id,
            conversation_id=conv.id,
            event_type="bulk_review_tag_cleared",
            actor_id=admin.id,
            metadata={
                "new_state": next_state,
                "cleared_at": now.isoformat(),
            },
        )

    db.commit()
    return {
        "ok": True,
        "cleared_conversations": len(review_convs),
    }


def _get_opted_out_set(db: Session, tenant_id: int) -> set[tuple[int, str]]:
    rows = (
        db.query(SmsOptOut.sms_account_id, SmsOptOut.phone_e164)
        .filter(
            SmsOptOut.tenant_id == tenant_id,
            SmsOptOut.opted_out.is_(True),
        )
        .all()
    )
    opted_out: set[tuple[int, str]] = set()
    for account_id, phone in rows:
        if account_id is None or not phone:
            continue
        norm = normalize_sms_destination(phone) or phone
        opted_out.add((int(account_id), norm))
        opted_out.add((int(account_id), phone))
    return opted_out


def _is_conversation_opted_out(
    conv: SmsConversation,
    opted_out_set: set[tuple[int, str]],
) -> bool:
    if conv.sms_account_id is None or not conv.customer_address:
        return False
    norm = normalize_sms_destination(conv.customer_address) or conv.customer_address
    return (
        (int(conv.sms_account_id), norm) in opted_out_set
        or (int(conv.sms_account_id), conv.customer_address) in opted_out_set
    )


def _format_message_preview(body: Optional[str], max_len: int = 140) -> Optional[str]:
    if not body:
        return None
    collapsed = " ".join(body.split())
    if not collapsed:
        return None
    if len(collapsed) <= max_len:
        return collapsed
    if max_len <= 1:
        return "…"[:max_len]
    return collapsed[: max_len - 1].rstrip() + "…"


def _load_conversation_previews(
    db: Session,
    tenant_id: int,
    conversation_ids: List[int],
) -> Dict[int, Optional[str]]:
    if not conversation_ids:
        return {}
    ranked = (
        db.query(
            SmsMessage.conversation_id.label("conversation_id"),
            SmsMessage.body.label("body"),
            func.row_number()
            .over(
                partition_by=SmsMessage.conversation_id,
                order_by=(SmsMessage.occurred_at.desc().nullslast(), SmsMessage.id.desc()),
            )
            .label("rn"),
        )
        .filter(
            SmsMessage.tenant_id == tenant_id,
            SmsMessage.conversation_id.in_(conversation_ids),
            or_(SmsMessage.direction.is_(None), SmsMessage.direction != "draft"),
            or_(SmsMessage.status.is_(None), SmsMessage.status.notin_(("draft", "discarded"))),
        )
        .subquery()
    )
    rows = (
        db.query(ranked.c.conversation_id, ranked.c.body)
        .filter(ranked.c.rn == 1)
        .all()
    )
    return {
        int(conv_id): _format_message_preview(body)
        for conv_id, body in rows
    }


def _load_conversation_client_names(
    db: Session,
    tenant_id: int,
    client_ids: List[int],
) -> Dict[int, Optional[str]]:
    if not client_ids:
        return {}
    rows = (
        db.query(Client.id, Client.name)
        .filter(
            Client.tenant_id == tenant_id,
            Client.id.in_(client_ids),
        )
        .all()
    )
    return {
        int(client_id): (name.strip() if isinstance(name, str) and name.strip() else None)
        for client_id, name in rows
    }


HANDOFF_REASON_EVENT_TYPES = (
    "ai_handoff_required",
    "booking_escalation_required",
    "ai_reply_blocked_unsafe",
    "ai_orchestration_failed",
    "arrival_sms_needs_review",
    "ai_reply_generated",
)


def _load_conversation_handoff_reasons(
    db: Session,
    tenant_id: int,
    conversation_ids: List[int],
) -> Dict[int, Optional[str]]:
    if not conversation_ids:
        return {}
    rows = (
        db.query(
            SmsConversationEvent.conversation_id,
            SmsConversationEvent.meta,
        )
        .filter(
            SmsConversationEvent.tenant_id == tenant_id,
            SmsConversationEvent.conversation_id.in_(conversation_ids),
            SmsConversationEvent.type.in_(HANDOFF_REASON_EVENT_TYPES),
        )
        .order_by(
            SmsConversationEvent.created_at.desc().nullslast(),
            SmsConversationEvent.id.desc(),
        )
        .all()
    )
    reasons: Dict[int, Optional[str]] = {}
    for conv_id, meta in rows:
        cid = int(conv_id)
        if cid in reasons:
            continue
        raw = (meta or {}).get("reason") if isinstance(meta, dict) else None
        if isinstance(raw, str):
            cleaned = raw.strip()
            if cleaned:
                reasons[cid] = cleaned
    return reasons


def _serialize_conversation(
    conv: SmsConversation,
    *,
    is_opted_out: bool = False,
    client_name: Optional[str] = None,
    last_message_preview: Optional[str] = None,
    handoff_reason: Optional[str] = None,
) -> SmsConversationResponse:
    return SmsConversationResponse(
        id=conv.id,
        tenant_id=conv.tenant_id,
        provider_id=conv.provider_id,
        sms_account_id=conv.sms_account_id,
        customer_address=conv.customer_address,
        client_id=conv.client_id,
        client_name=client_name,
        last_message_preview=last_message_preview,
        handoff_reason=handoff_reason,
        state=conv.state,
        unread_count=conv.unread_count,
        is_pinned=bool(conv.is_pinned),
        is_blocked=bool(conv.is_blocked),
        is_opted_out=bool(is_opted_out),
        ai_enabled=bool(conv.ai_enabled),
        last_activity_at=conv.last_activity_at,
        created_at=conv.created_at,
        updated_at=conv.updated_at,
    )


def _serialize_conversations(
    db: Session,
    tenant_id: int,
    conversations: List[SmsConversation],
) -> List[SmsConversationResponse]:
    if not conversations:
        return []
    conv_ids = [int(conv.id) for conv in conversations]
    review_conv_ids = [int(conv.id) for conv in conversations if conv.state == "needs-review"]
    client_ids = list({int(conv.client_id) for conv in conversations if conv.client_id is not None})
    opted_out_set = _get_opted_out_set(db, tenant_id)
    previews = _load_conversation_previews(db, tenant_id, conv_ids)
    client_names = _load_conversation_client_names(db, tenant_id, client_ids)
    handoff_reasons = _load_conversation_handoff_reasons(db, tenant_id, review_conv_ids)
    return [
        _serialize_conversation(
            conv,
            is_opted_out=_is_conversation_opted_out(conv, opted_out_set),
            client_name=client_names.get(int(conv.client_id)) if conv.client_id is not None else None,
            last_message_preview=previews.get(int(conv.id)),
            handoff_reason=handoff_reasons.get(int(conv.id)) if conv.state == "needs-review" else None,
        )
        for conv in conversations
    ]


@router.get("", response_model=List[SmsConversationResponse])
async def list_conversations(
    provider_id: Optional[int] = None,
    sms_account_id: Optional[int] = None,
    unread_only: bool = False,
    state: Optional[str] = None,
    pinned_only: bool = False,
    search: Optional[str] = None,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    query = db.query(SmsConversation).filter(
        SmsConversation.tenant_id == tenant.id,
        SmsConversation.deleted_at.is_(None),
    )

    if provider_id is not None:
        query = query.filter(SmsConversation.provider_id == provider_id)
    if sms_account_id is not None:
        query = query.filter(SmsConversation.sms_account_id == sms_account_id)
    if unread_only:
        query = query.filter(SmsConversation.unread_count > 0)
    if state:
        query = query.filter(SmsConversation.state == state)
    if pinned_only:
        query = query.filter(SmsConversation.is_pinned.is_(True))
    if search and search.strip():
        term = f"%{search.strip()}%"
        matching_msg_conv_ids = db.query(SmsMessage.conversation_id).filter(
            SmsMessage.tenant_id == tenant.id,
            SmsMessage.body.ilike(term),
        )
        query = (
            query.outerjoin(Client, Client.id == SmsConversation.client_id)
            .filter(
                or_(
                    SmsConversation.customer_address.ilike(term),
                    SmsConversation.id.in_(matching_msg_conv_ids),
                )
            )
            .distinct()
        )

    # Sort pinned conversations first, then by last activity
    conversations = query.order_by(
        SmsConversation.is_pinned.desc(),
        SmsConversation.last_activity_at.desc(),
    ).all()

    return _serialize_conversations(db, tenant.id, conversations)


@router.post("/catch-up")
async def catch_up_missed_messages(
    payload: Optional[SmsCatchUpRequest] = None,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Run one safe AI catch-up turn for the oldest unanswered recent conversation."""
    from ...services.sms.ai_orchestrator import _get_tenant_ai_toggles

    global_ai_enabled, training_mode_enabled = _get_tenant_ai_toggles(db, tenant.id)
    if not global_ai_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Global AI is currently off. Turn AI on before catching up missed messages.",
        )
    if training_mode_enabled:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Turn Training Mode off before running Catch-up.",
        )

    target_account_id = payload.sms_account_id if payload else None
    account_query = db.query(SmsAccount).filter(
        SmsAccount.tenant_id == tenant.id,
        SmsAccount.is_enabled.is_(True),
    )
    if target_account_id is not None:
        account_query = account_query.filter(SmsAccount.id == target_account_id)
    accounts = account_query.order_by(SmsAccount.id.asc()).all()
    if not accounts:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No enabled SMS line is available for Catch-up.",
        )

    ai_accounts = [a for a in accounts if a.ai_enabled and a.ai_mode in {"draft", "autopilot"}]
    if not ai_accounts:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Turn AI on before catching up missed messages.",
        )

    autopilot_accounts = [a for a in ai_accounts if a.ai_mode == "autopilot"]
    if not autopilot_accounts:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Turn draft/training mode off (switch to autopilot) before running Catch-up.",
        )

    candidate = find_oldest_catch_up_candidate(
        db,
        tenant_id=tenant.id,
        sms_account_id=target_account_id,
    )
    if candidate is None:
        return {"processed": False, "outcome": "complete", "remaining": 0}

    conv, latest_msg, account = candidate
    from ...services.sms.ai_orchestrator import run_ai_orchestration

    turn_ref = latest_msg.customer_turn_ref or f"catchup_{latest_msg.id}"
    try:
        succeeded = await run_ai_orchestration(
            db=db,
            account=account,
            conversation=conv,
            turn_ref=turn_ref,
            ai_mode=account.ai_mode,
            use_tool_runtime=True,
            source_message_id=latest_msg.id,
        )
    except Exception as exc:
        logger.exception("Catch-up orchestration failed for conversation_id=%s", conv.id)
        db.rollback()
        conv_ref = get_scoped_conversation(db, tenant_id=tenant.id, conversation_id=conv.id)
        if conv_ref is not None:
            conv_ref.state = "needs-review"
            record_event(
                db,
                tenant_id=tenant.id,
                conversation_id=conv_ref.id,
                event_type="catch_up_failed",
                actor_id=admin_user.id,
                metadata={"reason": f"{type(exc).__name__}"},
            )
            db.commit()
        remaining = len(
            list_catch_up_candidates(db, tenant_id=tenant.id, sms_account_id=target_account_id)
        )
        return {
            "processed": True,
            "conversation_id": conv.id,
            "outcome": "needs-review",
            "remaining": remaining,
        }

    latest_after = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conv.id,
            SmsMessage.tenant_id == tenant.id,
            SmsMessage.status.notin_(("failed", "discarded", "cancelled")),
        )
        .order_by(SmsMessage.occurred_at.desc(), SmsMessage.id.desc())
        .first()
    )
    outcome = (
        "sent"
        if succeeded and latest_after is not None and latest_after.direction == "outbound"
        else "needs-review"
    )
    remaining = len(
        list_catch_up_candidates(db, tenant_id=tenant.id, sms_account_id=target_account_id)
    )
    return {
        "processed": True,
        "conversation_id": conv.id,
        "outcome": outcome,
        "remaining": remaining,
    }


@router.get("/jobs", response_model=List[dict])
async def list_outbound_jobs(
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    # Fetch jobs that belong to the accounts of this tenant
    jobs = (
        db.query(SmsOutboundJob)
        .join(SmsAccount, SmsAccount.id == SmsOutboundJob.sms_account_id)
        .filter(SmsAccount.tenant_id == tenant.id)
        .order_by(SmsOutboundJob.created_at.desc())
        .limit(50)
        .all()
    )

    return [
        {
            "id": job.id,
            "message_id": job.message_id,
            "sms_account_id": job.sms_account_id,
            "status": job.status,
            "retry_count": job.retry_count,
            "has_error": bool(job.error_log),
            "created_at": job.created_at,
        }
        for job in jobs
    ]


@router.post("/jobs/{job_id}/retry", status_code=status.HTTP_200_OK)
async def retry_outbound_job(
    job_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    job = (
        db.query(SmsOutboundJob)
        .join(SmsMessage, SmsMessage.id == SmsOutboundJob.message_id)
        .join(SmsConversation, SmsConversation.id == SmsMessage.conversation_id)
        .join(SmsAccount, SmsAccount.id == SmsOutboundJob.sms_account_id)
        .filter(
            SmsOutboundJob.id == job_id,
            SmsAccount.tenant_id == tenant.id,
            SmsAccount.is_enabled.is_(True),
            SmsMessage.tenant_id == tenant.id,
            SmsConversation.tenant_id == tenant.id,
            SmsMessage.provider_id == SmsConversation.provider_id,
            SmsMessage.sms_account_id == SmsConversation.sms_account_id,
        )
        .first()
    )

    if not job:
        raise HTTPException(status_code=404, detail="Outbound job not found.")
    message = db.query(SmsMessage).filter(SmsMessage.id == job.message_id).first()
    msg_retryable = bool(message and message.status in {"failed", "stalled"})
    if job.status != "FAILED" and not msg_retryable:
        raise HTTPException(
            status_code=409,
            detail="Only failed or stalled outbound messages can be retried.",
        )
    if job.message.conversation.is_blocked:
        raise HTTPException(status_code=409, detail="Blocked conversations cannot retry delivery.")
    if job.error_log == UNCONFIRMED:
        raise HTTPException(status_code=409, detail="Check the original delivery before sending again.")

    job.status = "PENDING"
    job.retry_count = 0
    job.error_log = None
    job.lease_token = None
    job.lease_expires_at = None
    job.processed_at = None

    retry_generation = 1
    if message:
        message.status = "queued"
        message.provider_message_id = None
        meta_copy = dict(message.ai_metadata) if isinstance(message.ai_metadata, dict) else {}
        retry_generation = int(meta_copy.get("retry_generation") or 0) + 1
        reserve_sms_usage(db, tenant.id, queued_key(tenant.id, message.id, retry_generation), "queued")
        meta_copy["retry_generation"] = retry_generation
        meta_copy.pop("delivery_error", None)
        message.ai_metadata = meta_copy

    db.commit()
    return {
        "status": "success",
        "detail": "Job marked for retry.",
        "retry_generation": retry_generation,
    }


@router.post(
    "/{conversation_id}/messages/{message_id}/retry",
    status_code=status.HTTP_200_OK,
)
async def retry_conversation_message(
    conversation_id: DatabaseId,
    message_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Retry a failed or stalled outbound SMS/MMS message with a fresh idempotency generation."""
    conversation = get_scoped_conversation(
        db,
        tenant_id=tenant.id,
        conversation_id=conversation_id,
    )
    if not conversation:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    if conversation.is_blocked:
        raise HTTPException(status_code=409, detail="Blocked conversations cannot retry delivery.")

    account = get_scoped_account(db, conversation=conversation, require_enabled=True)
    if not account:
        raise HTTPException(status_code=409, detail="SMS line is disabled or unavailable.")

    message = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.id == message_id,
            SmsMessage.conversation_id == conversation.id,
            SmsMessage.tenant_id == tenant.id,
            SmsMessage.direction == "outbound",
        )
        .first()
    )
    if not message:
        raise HTTPException(status_code=404, detail="Outbound message not found.")
    if message.status not in {"failed", "stalled"}:
        raise HTTPException(
            status_code=409,
            detail="Only failed or stalled outbound messages can be retried.",
        )
    if (message.ai_metadata or {}).get("delivery_error") == UNCONFIRMED:
        raise HTTPException(status_code=409, detail="Check the original delivery before sending again.")

    job = (
        db.query(SmsOutboundJob)
        .filter(SmsOutboundJob.message_id == message.id)
        .order_by(SmsOutboundJob.id.desc())
        .first()
    )
    if job is None:
        job = SmsOutboundJob(
            tenant_id=tenant.id,
            message_id=message.id,
            sms_account_id=account.id,
            status="PENDING",
            retry_count=0,
            created_at=datetime.now(timezone.utc),
        )
        db.add(job)
        db.flush()
    else:
        job.status = "PENDING"
        job.retry_count = 0
        job.error_log = None
        job.lease_token = None
        job.lease_expires_at = None
        job.processed_at = None

    message.status = "queued"
    message.provider_message_id = None
    meta_copy = dict(message.ai_metadata) if isinstance(message.ai_metadata, dict) else {}
    retry_generation = int(meta_copy.get("retry_generation") or 0) + 1
    reserve_sms_usage(db, tenant.id, queued_key(tenant.id, message.id, retry_generation), "queued")
    meta_copy["retry_generation"] = retry_generation
    meta_copy.pop("delivery_error", None)
    message.ai_metadata = meta_copy

    db.commit()
    return {
        "status": "success",
        "message_id": message.id,
        "job_id": job.id,
        "retry_generation": retry_generation,
    }


# --- Draft Messages Review Queue ---


@router.get("/drafts/queue", response_model=List[dict])
async def list_drafts_queue(
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Return all pending AI draft messages across conversations for this tenant."""
    drafts = (
        db.query(SmsMessage)
        .join(SmsConversation, SmsConversation.id == SmsMessage.conversation_id)
        .filter(
            SmsConversation.tenant_id == tenant.id,
            SmsMessage.tenant_id == tenant.id,
            SmsMessage.status == "draft",
        )
        .order_by(SmsMessage.occurred_at.desc(), SmsMessage.id.desc())
        .all()
    )

    results = []
    for d in drafts:
        conv = d.conversation
        client_name = None
        latest_inbound = (
            db.query(SmsMessage.body)
            .filter(
                SmsMessage.tenant_id == tenant.id,
                SmsMessage.conversation_id == d.conversation_id,
                SmsMessage.direction == "inbound",
                SmsMessage.occurred_at <= d.occurred_at,
            )
            .order_by(SmsMessage.occurred_at.desc(), SmsMessage.id.desc())
            .first()
        )
        inbound_snippet = latest_inbound[0] if latest_inbound else None

        results.append(
            {
                "id": d.id,
                "message_id": d.id,
                "conversation_id": d.conversation_id,
                "customer_address": conv.customer_address if conv else "",
                "client_name": client_name,
                "body": d.body,
                "direction": d.direction,
                "author_type": d.author_type,
                "status": d.status,
                "occurred_at": d.occurred_at,
                "received_at": d.received_at,
                "inbound_snippet": inbound_snippet,
            }
        )
    return results


@router.post("/drafts/{draft_id}/review", response_model=SmsMessageResponse)
async def review_draft_message(
    draft_id: DatabaseId,
    payload: SmsDraftReviewRequest,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Review a draft message: approve, discard, or edit."""
    message = (
        db.query(SmsMessage)
        .join(SmsConversation, SmsConversation.id == SmsMessage.conversation_id)
        .filter(
            SmsMessage.id == draft_id,
            SmsMessage.tenant_id == tenant.id,
            SmsConversation.tenant_id == tenant.id,
            SmsMessage.provider_id == SmsConversation.provider_id,
            SmsMessage.sms_account_id == SmsConversation.sms_account_id,
        )
        .first()
    )

    if not message:
        raise HTTPException(status_code=404, detail="Draft message not found.")

    original_text = message.body or ""
    new_text = payload.text or payload.body

    if payload.action == "edit":
        if message.status != "draft":
            raise HTTPException(status_code=409, detail="Only pending drafts can be edited.")
        if not new_text:
            raise HTTPException(status_code=422, detail="Edited draft text is required.")

        clean_new = new_text.strip()
        if original_text and clean_new != original_text.strip():
            diff_payload = compute_text_diff(original_text, clean_new)
            learning_event = LearningEvent(
                tenant_id=tenant.id,
                provider_id=message.provider_id,
                conversation_id=str(message.conversation_id),
                message_id=str(message.id),
                event_type="draft_edit",
                source="production_messages",
                original_ai_content=scrub_pii(original_text),
                human_content=scrub_pii(clean_new),
                diff_payload=diff_payload,
                status="pending",
                confidence_score=0.5,
                created_at=datetime.now(timezone.utc),
            )
            db.add(learning_event)

        message.body = clean_new
        message.normalized_body = message.body.lower()
        record_event(
            db,
            tenant_id=tenant.id,
            conversation_id=message.conversation_id,
            event_type="draft_edited",
            actor_id=admin_user.id,
            metadata={"message_id": message.id},
        )
        db.commit()
        db.refresh(message)
        return message

    elif payload.action == "discard":
        if message.status != "draft":
            raise HTTPException(status_code=409, detail="Only pending drafts can be discarded.")
        message.status = "discarded"
        record_event(
            db,
            tenant_id=tenant.id,
            conversation_id=message.conversation_id,
            event_type="draft_discarded",
            actor_id=admin_user.id,
            metadata={"message_id": message.id},
        )
        db.commit()
        db.refresh(message)
        return message

    elif payload.action == "approve":
        if message.status != "draft":
            return message

        now = datetime.now(timezone.utc)
        clean_new = new_text.strip() if new_text else None
        if clean_new and original_text and clean_new != original_text.strip():
            diff_payload = compute_text_diff(original_text, clean_new)
            learning_event = LearningEvent(
                tenant_id=tenant.id,
                provider_id=message.provider_id,
                conversation_id=str(message.conversation_id),
                message_id=str(message.id),
                event_type="draft_edit",
                source="production_messages",
                original_ai_content=scrub_pii(original_text),
                human_content=scrub_pii(clean_new),
                diff_payload=diff_payload,
                status="pending",
                confidence_score=0.5,
                created_at=now,
            )
            db.add(learning_event)
            message.body = clean_new
            message.normalized_body = message.body.lower()
        else:
            learning_event = LearningEvent(
                tenant_id=tenant.id,
                provider_id=message.provider_id,
                conversation_id=str(message.conversation_id),
                message_id=str(message.id),
                event_type="approved_draft",
                source="production_messages",
                original_ai_content=scrub_pii(original_text) if original_text else None,
                human_content=scrub_pii(original_text) if original_text else None,
                status="pending",
                confidence_score=0.2,
                created_at=now,
            )
            db.add(learning_event)

        conversation = message.conversation
        account = get_scoped_account(db, conversation=conversation, require_enabled=True)
        if account is None or conversation.is_blocked:
            raise HTTPException(status_code=409, detail="The bound SMS line cannot send this draft.")

        reserve_sms_usage(db, tenant.id, queued_key(tenant.id, message.id), "queued")
        message.direction = "outbound"
        message.status = "queued"

        existing_job = db.query(SmsOutboundJob).filter(SmsOutboundJob.message_id == message.id).first()
        if existing_job is None:
            db.add(
                SmsOutboundJob(
                    tenant_id=tenant.id,
                    message_id=message.id,
                    sms_account_id=message.sms_account_id,
                    status="PENDING",
                    retry_count=0,
                    created_at=now,
                )
            )

        if conversation.state == "needs-review":
            other_pending_draft = (
                db.query(SmsMessage.id)
                .filter(
                    SmsMessage.tenant_id == tenant.id,
                    SmsMessage.conversation_id == conversation.id,
                    SmsMessage.id != message.id,
                    SmsMessage.status == "draft",
                )
                .first()
            )
            if other_pending_draft is None:
                conversation.state = "active"

        record_event(
            db,
            tenant_id=tenant.id,
            conversation_id=message.conversation_id,
            event_type="draft_approved",
            actor_id=admin_user.id,
            metadata={"message_id": message.id},
        )
        db.commit()
        db.refresh(message)
        return message


@router.post("/drafts/bulk/discard")
async def bulk_discard_drafts(
    payload: SmsBulkDraftDiscardRequest,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Explicitly discard selected drafts and audit each affected conversation."""

    drafts = scoped_drafts(db, tenant_id=tenant.id, message_ids=payload.message_ids)
    if len(drafts) != len(set(payload.message_ids)):
        raise HTTPException(
            status_code=409,
            detail="Every selected message must be a pending draft owned by this tenant.",
        )

    by_conversation: dict[int, int] = {}
    for draft in drafts:
        draft.status = "discarded"
        by_conversation[draft.conversation_id] = by_conversation.get(draft.conversation_id, 0) + 1

    for conversation_id, discarded_count in by_conversation.items():
        record_event(
            db,
            tenant_id=tenant.id,
            conversation_id=conversation_id,
            event_type="drafts_bulk_discarded",
            actor_id=admin_user.id,
            metadata={
                "discarded_count": discarded_count,
                "reason": payload.reason.strip(),
            },
        )
    db.commit()
    return {"discarded_count": len(drafts)}


@router.post("/messages/{message_id}/approve", response_model=SmsMessageResponse)
async def approve_draft_message(
    message_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    # Retrieve message, checking tenant boundary
    message = (
        db.query(SmsMessage)
        .join(SmsConversation, SmsConversation.id == SmsMessage.conversation_id)
        .filter(
            SmsMessage.id == message_id,
            SmsMessage.tenant_id == tenant.id,
            SmsConversation.tenant_id == tenant.id,
            SmsMessage.provider_id == SmsConversation.provider_id,
            SmsMessage.sms_account_id == SmsConversation.sms_account_id,
        )
        .first()
    )

    if not message:
        raise HTTPException(status_code=404, detail="Draft message not found.")

    if message.status in {"queued", "sending", "sent", "delivered"}:
        # Already approved/processed; return current message (idempotency!)
        return message
    if message.status != "draft":
        raise HTTPException(status_code=409, detail="Only pending drafts can be approved.")

    account = get_scoped_account(db, conversation=message.conversation, require_enabled=True)
    if account is None or message.conversation.is_blocked:
        raise HTTPException(status_code=409, detail="The bound SMS line cannot send this draft.")

    # Mark message as queued for outbound send
    reserve_sms_usage(db, tenant.id, queued_key(tenant.id, message.id), "queued")
    message.direction = "outbound"
    message.status = "queued"

    # Create the SmsOutboundJob record transactionally
    existing_job = db.query(SmsOutboundJob).filter(SmsOutboundJob.message_id == message.id).first()
    if existing_job is None:
        db.add(
            SmsOutboundJob(
                tenant_id=tenant.id,
                message_id=message.id,
                sms_account_id=message.sms_account_id,
                status="PENDING",
                retry_count=0,
                created_at=datetime.now(timezone.utc),
            )
        )

    conversation = message.conversation
    if conversation is not None and conversation.state == "needs-review":
        other_pending_draft = (
            db.query(SmsMessage.id)
            .filter(
                SmsMessage.tenant_id == tenant.id,
                SmsMessage.conversation_id == conversation.id,
                SmsMessage.id != message.id,
                SmsMessage.status == "draft",
            )
            .first()
        )
        if other_pending_draft is None:
            conversation.state = "active"

    # Ingest learning event for unchanged draft approval
    now = datetime.now(timezone.utc)
    db.add(
        LearningEvent(
            tenant_id=tenant.id,
            provider_id=message.provider_id,
            conversation_id=str(message.conversation_id),
            message_id=str(message.id),
            event_type="approved_draft",
            source="production_messages",
            original_ai_content=scrub_pii(message.body) if message.body else None,
            human_content=scrub_pii(message.body) if message.body else None,
            status="pending",
            confidence_score=0.2,
            created_at=now,
        )
    )

    # Log approval event
    record_event(
        db,
        tenant_id=tenant.id,
        conversation_id=message.conversation_id,
        event_type="draft_approved",
        actor_id=admin_user.id,
        metadata={"message_id": message.id},
    )
    db.commit()
    db.refresh(message)

    return message


@router.post("/messages/{message_id}/discard", response_model=SmsMessageResponse)
async def discard_draft_message(
    message_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    message = (
        db.query(SmsMessage)
        .join(SmsConversation, SmsConversation.id == SmsMessage.conversation_id)
        .filter(
            SmsMessage.id == message_id,
            SmsMessage.tenant_id == tenant.id,
            SmsConversation.tenant_id == tenant.id,
            SmsMessage.provider_id == SmsConversation.provider_id,
            SmsMessage.sms_account_id == SmsConversation.sms_account_id,
        )
        .first()
    )

    if not message:
        raise HTTPException(status_code=404, detail="Draft message not found.")

    if message.status != "draft":
        raise HTTPException(
            status_code=400, detail="Only draft messages can be discarded."
        )

    message.status = "discarded"

    record_event(
        db,
        tenant_id=tenant.id,
        conversation_id=message.conversation_id,
        event_type="draft_discarded",
        actor_id=admin_user.id,
        metadata={"message_id": message.id},
    )
    db.commit()
    db.refresh(message)

    return message


# --- Quick Tools Endpoints ---


@router.get("/quick-tools", response_model=List[SmsQuickToolItem])
async def get_quick_tools(
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Return 5 saved macro buttons for the tenant/user, defaulting to sensible defaults if none saved."""
    tools = (
        db.query(SmsQuickTool)
        .filter(
            SmsQuickTool.tenant_id == tenant.id,
            (SmsQuickTool.user_id == admin_user.id) | (SmsQuickTool.user_id.is_(None)),
        )
        .all()
    )

    # User-specific tools take precedence over tenant-wide tools
    slot_map: dict[int, SmsQuickTool] = {}
    for tool in tools:
        if tool.slot_index not in slot_map or tool.user_id == admin_user.id:
            slot_map[tool.slot_index] = tool

    results: list[SmsQuickToolItem] = []
    for slot_idx in range(5):
        if slot_idx in slot_map:
            t = slot_map[slot_idx]
            results.append(
                SmsQuickToolItem(
                    id=t.id,
                    tenant_id=t.tenant_id,
                    user_id=t.user_id,
                    slot_index=t.slot_index,
                    label=t.label,
                    content=t.content,
                    updated_at=t.updated_at,
                )
            )
        else:
            default_item = DEFAULT_QUICK_TOOLS[slot_idx]
            results.append(
                SmsQuickToolItem(
                    id=None,
                    tenant_id=tenant.id,
                    user_id=admin_user.id,
                    slot_index=slot_idx,
                    label=default_item["label"],
                    content=default_item["content"],
                    updated_at=datetime.now(timezone.utc),
                )
            )

    return results


@router.post("/quick-tools", response_model=SmsQuickToolItem)
async def save_quick_tool(
    payload: SmsQuickToolCreate,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Save or update one of the 5 macro button slots (0-4)."""
    tool = (
        db.query(SmsQuickTool)
        .filter(
            SmsQuickTool.tenant_id == tenant.id,
            SmsQuickTool.slot_index == payload.slot_index,
            SmsQuickTool.user_id == admin_user.id,
        )
        .first()
    )

    now = datetime.now(timezone.utc)
    if tool:
        tool.label = payload.label.strip()[:8]
        tool.content = payload.content.strip()
        tool.user_id = admin_user.id
        tool.updated_at = now
    else:
        tool = SmsQuickTool(
            tenant_id=tenant.id,
            user_id=admin_user.id,
            slot_index=payload.slot_index,
            label=payload.label.strip()[:8],
            content=payload.content.strip(),
            updated_at=now,
        )
        db.add(tool)

    db.commit()
    db.refresh(tool)
    return tool


# --- Simulator Endpoint ---


@router.post("/simulate-inbound")
async def simulate_inbound(
    payload: SmsSimulateInboundRequest,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Simulate an incoming SMS message and optionally execute dialogue turn."""
    account_query = db.query(SmsAccount).filter(
        SmsAccount.tenant_id == tenant.id, SmsAccount.is_enabled == True
    )
    if payload.account_id is not None:
        account = account_query.filter(SmsAccount.id == payload.account_id).first()
    else:
        account = account_query.first()

    if not account:
        raise HTTPException(
            status_code=400,
            detail="No enabled SMS account available for simulation.",
        )

    sender = payload.sender.strip()
    message_text = payload.message.strip()
    if not sender or not message_text:
        raise HTTPException(
            status_code=422, detail="Both sender and message are required."
        )

    # Find or create conversation
    conv = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.sms_account_id == account.id,
            SmsConversation.customer_address == sender,
        )
        .first()
    )

    if not conv:
        matching_client = (
            db.query(Client)
            .filter(Client.tenant_id == tenant.id, Client.phone == sender)
            .first()
        )
        conv = SmsConversation(
            tenant_id=tenant.id,
            provider_id=account.provider_id,
            sms_account_id=account.id,
            customer_address=sender,
            client_id=matching_client.id if matching_client else None,
            state="auto-reply",
            unread_count=0,
            is_pinned=False,
            is_blocked=False,
            ai_enabled=True,
        )
        db.add(conv)
        db.flush()

    now = datetime.now(timezone.utc)
    turn_ref = f"sim_{int(now.timestamp())}"

    inbound_msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=conv.provider_id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body=message_text,
        normalized_body=message_text.lower(),
        direction="inbound",
        author_type="customer",
        status="received",
        provider_message_id=f"sim-prov-{int(now.timestamp())}",
        customer_turn_ref=turn_ref,
        occurred_at=now,
        received_at=now,
    )
    db.add(inbound_msg)
    conv.unread_count += 1
    conv.last_activity_at = now
    db.commit()
    db.refresh(inbound_msg)
    db.refresh(conv)

    turn_result = None
    reply_text = None

    if payload.execute_dialogue_turn and conv.ai_enabled and not conv.is_blocked:
        try:
            from ...engine.dialogue_graph import process_dialogue_turn
            from ...engine.state import AgentState, DialogueTurn
            from langchain_core.messages import HumanMessage
            from ...db.async_session import AsyncSessionLocal

            client_name = None
            initial_state: AgentState = {
                "messages": [HumanMessage(content=message_text)],
                "tenant_id": tenant.id,
                "provider_id": conv.provider_id,
                "customer_name": client_name,
                "conversation_id": conv.id,
                "dialogue_turn": DialogueTurn(),
                "should_escalate": False,
            }
            async with AsyncSessionLocal() as async_db:
                turn_result = await process_dialogue_turn(initial_state, async_db)

            if isinstance(turn_result, dict):
                reply_text = turn_result.get("reply_text")
            else:
                reply_text = getattr(turn_result, "reply_text", None)

            if reply_text:
                status_val = (
                    "queued" if account.ai_mode == "autopilot" else "draft"
                )
                enqueue_outbound_message_transactional(
                    db=db,
                    account=account,
                    conversation=conv,
                    body=reply_text,
                    author_type="ai",
                    status=status_val,
                    parent_message_id=inbound_msg.id,
                    customer_turn_ref=turn_ref,
                )
                db.commit()
        except Exception as e:
            logger.exception("LangGraph simulation turn execution failed")
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Dialogue turn execution failed: {e}",
            ) from e

    return {
        "status": "success",
        "conversation_id": conv.id,
        "message_id": inbound_msg.id,
        "turn_ref": turn_ref,
        "executed_turn": payload.execute_dialogue_turn,
        "dialogue_reply": (
            turn_result.get("reply_text")
            if isinstance(turn_result, dict)
            else reply_text
        )
        if (turn_result or reply_text)
        else None,
    }




@router.get("/learning-events", response_model=List[LearningEventRead])
async def list_learning_events(
    source: Optional[str] = None,
    event_type: Optional[str] = None,
    status: Optional[str] = None,
    conversation_id: Optional[str] = None,
    provider_id: Optional[int] = None,
    limit: int = 50,
    offset: int = 0,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Retrieve learning events scoped to the authenticated tenant."""
    query = db.query(LearningEvent).filter(LearningEvent.tenant_id == tenant.id)
    if source:
        query = query.filter(LearningEvent.source == source)
    if event_type:
        query = query.filter(LearningEvent.event_type == event_type)
    if status:
        query = query.filter(LearningEvent.status == status)
    if conversation_id:
        query = query.filter(LearningEvent.conversation_id == conversation_id)
    if provider_id is not None:
        query = query.filter(LearningEvent.provider_id == provider_id)
    return query.order_by(LearningEvent.created_at.desc()).offset(offset).limit(limit).all()


@router.get("/learning-events/summary", response_model=LearningEventSummary)
async def get_learning_events_summary(
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Retrieve aggregate summary counts for learning events for the tenant."""
    events = db.query(LearningEvent).filter(LearningEvent.tenant_id == tenant.id).all()
    by_source: Dict[str, int] = {}
    by_type: Dict[str, int] = {}
    pending = 0
    processed = 0
    ignored = 0
    for ev in events:
        by_source[ev.source] = by_source.get(ev.source, 0) + 1
        by_type[ev.event_type] = by_type.get(ev.event_type, 0) + 1
        if ev.status == "pending":
            pending += 1
        elif ev.status == "processed":
            processed += 1
        elif ev.status == "ignored":
            ignored += 1
    return LearningEventSummary(
        total_count=len(events),
        pending_count=pending,
        processed_count=processed,
        ignored_count=ignored,
        by_source=by_source,
        by_type=by_type,
    )


# --- Conversation-Specific Endpoints ---


@router.get("/{conversation_id}", response_model=SmsConversationResponse)
async def get_conversation(
    conversation_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )

    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    # Mark as read when opening details
    if conv.unread_count > 0:
        conv.unread_count = 0
        db.commit()

    return _serialize_conversations(db, tenant.id, [conv])[0]


@router.get("/{conversation_id}/website-contact")
async def get_website_contact(
    conversation_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Return a visitor-supplied contact to staff as explicitly unverified data."""
    conv = get_scoped_conversation(db, tenant_id=tenant.id, conversation_id=conversation_id)
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    contact = None
    if conv.source == "web_chat":
        events = (db.query(SmsConversationEvent)
                  .filter(SmsConversationEvent.conversation_id == conv.id,
                          SmsConversationEvent.type == "web_chat_message")
                  .order_by(SmsConversationEvent.id.desc()).all())
        for event in events:
            value = (event.meta or {}).get("visitor_contact_unverified")
            if isinstance(value, str) and value.strip():
                contact = value.strip()
                break
    return {"contact_unverified": contact}


@router.patch("/{conversation_id}/contact", response_model=SmsConversationResponse)
async def update_conversation_contact(
    conversation_id: DatabaseId,
    payload: SmsContactNameUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Rename the linked Client for a conversation, reusing an existing non-deleted Client by phone when available."""
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    # A name belongs to a specific booking, not the shared conversation client.
    # There is no booking context on this legacy endpoint.
    raise HTTPException(status_code=409, detail="Set the name on the relevant booking instead.")


@router.get("/{conversation_id}/timeline", response_model=List[dict])
async def get_conversation_timeline(
    conversation_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    conversation = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return timeline_items(db, conversation)


@router.post("/{conversation_id}/notes", status_code=status.HTTP_201_CREATED)
async def add_internal_note(
    conversation_id: DatabaseId,
    payload: SmsInternalNoteCreate,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    conversation = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    note = SmsNote(
        conversation_id=conversation.id,
        author_id=admin_user.id,
        text=payload.text.strip(),
    )
    db.add(note)
    db.flush()
    record_event(
        db,
        tenant_id=tenant.id,
        conversation_id=conversation.id,
        event_type="internal_note_added",
        actor_id=admin_user.id,
        metadata={"note_id": note.id},
    )
    db.commit()
    return {"id": note.id, "created_at": note.created_at}


@router.post("/{conversation_id}/corrections", status_code=status.HTTP_201_CREATED)
async def record_ai_correction(
    conversation_id: DatabaseId,
    payload: SmsCorrectionCreate,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Retain correction evidence without changing reusable AI knowledge."""

    conversation = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    message = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.id == payload.message_id,
            SmsMessage.conversation_id == conversation.id,
            SmsMessage.tenant_id == tenant.id,
            SmsMessage.author_type == "ai",
        )
        .first()
    )
    if message is None:
        raise HTTPException(status_code=404, detail="AI message not found.")
    now = datetime.now(timezone.utc)
    reason_str = payload.reason.strip()
    corrected_wording = payload.corrected_wording.strip() if payload.corrected_wording else None
    human_content = corrected_wording or reason_str

    # Find prior customer inbound message for learning context
    prior_customer_msg_obj = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conversation.id,
            SmsMessage.tenant_id == tenant.id,
            SmsMessage.direction == "inbound",
            SmsMessage.occurred_at <= message.occurred_at,
        )
        .order_by(SmsMessage.occurred_at.desc())
        .first()
    )
    prior_customer_msg = prior_customer_msg_obj.body if prior_customer_msg_obj else None

    # Ingest KnowledgeProposal so live corrections are fed to the curator queue
    proposal_fingerprint = hashlib.sha256(
        f"production_correction:{tenant.id}:{conversation.id}:{message.id}:{now.isoformat()}".encode("utf-8")
    ).hexdigest()
    scrubbed_query = scrub_pii(prior_customer_msg) if prior_customer_msg else None
    scrubbed_response = scrub_pii(human_content) if human_content else None
    proposal = KnowledgeProposal(
        tenant_id=tenant.id,
        provider_id=conversation.provider_id,
        proposal_type="conflict",
        status="pending",
        category="faq",
        knowledge_kind="durable_fact",
        authority="production_correction",
        user_query=scrubbed_query,
        proposed_response=scrubbed_response,
        fingerprint=proposal_fingerprint,
        reason_code=f"production_correction: {reason_str}"[:64],
        confidence_score=1.0,
        contains_dynamic_fact=payload.contains_dynamic_facts,
        requires_review=True,
        evidence_count=1,
        created_at=now,
        updated_at=now,
    )
    db.add(proposal)

    # Ingest unified LearningEvent
    learning_event = LearningEvent(
        tenant_id=tenant.id,
        provider_id=conversation.provider_id,
        conversation_id=str(conversation.id),
        message_id=str(message.id),
        event_type="flagged_response",
        source="production_messages",
        customer_message=scrubbed_query,
        original_ai_content=scrub_pii(message.body) if message.body else None,
        human_content=scrubbed_response,
        metadata_payload={
            "reason": reason_str,
            "contains_dynamic_facts": payload.contains_dynamic_facts,
        },
        status="pending",
        confidence_score=1.0,
        created_at=now,
    )
    db.add(learning_event)

    record_event(
        db,
        tenant_id=tenant.id,
        conversation_id=conversation.id,
        event_type="ai_correction_recorded",
        actor_id=admin_user.id,
        metadata={
            "message_id": message.id,
            "reason": reason_str,
            "corrected_wording": corrected_wording,
            "contains_dynamic_facts": payload.contains_dynamic_facts,
        },
    )
    db.commit()
    return {
        "status": "recorded",
        "knowledge_changed": False,
        "proposal_id": proposal.id,
        "learning_event_id": learning_event.id,
    }


async def _transition_endpoint(
    *,
    conversation_id: int,
    action: str,
    payload: SmsConversationActionRequest,
    tenant: Tenant,
    admin_user: User,
    db: Session,
) -> SmsConversationResponse:
    conversation = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    try:
        transition_conversation(
            db,
            conversation=conversation,
            action=action,
            actor_id=admin_user.id,
            reason=payload.reason,
        )
    except SmsOperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    db.refresh(conversation)
    return _serialize_conversations(db, tenant.id, [conversation])[0]


@router.post("/{conversation_id}/escalate", response_model=SmsConversationResponse)
async def escalate_conversation(
    conversation_id: DatabaseId,
    payload: SmsConversationActionRequest = SmsConversationActionRequest(),
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    return await _transition_endpoint(
        conversation_id=conversation_id,
        action="escalate",
        payload=payload,
        tenant=tenant,
        admin_user=admin_user,
        db=db,
    )


@router.post("/{conversation_id}/resolve", response_model=SmsConversationResponse)
async def resolve_conversation(
    conversation_id: DatabaseId,
    payload: SmsConversationActionRequest = SmsConversationActionRequest(),
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    return await _transition_endpoint(
        conversation_id=conversation_id,
        action="resolve",
        payload=payload,
        tenant=tenant,
        admin_user=admin_user,
        db=db,
    )


@router.post("/{conversation_id}/release", response_model=SmsConversationResponse)
async def release_conversation(
    conversation_id: DatabaseId,
    payload: SmsConversationActionRequest = SmsConversationActionRequest(),
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    return await _transition_endpoint(
        conversation_id=conversation_id,
        action="release",
        payload=payload,
        tenant=tenant,
        admin_user=admin_user,
        db=db,
    )


@router.post("/{conversation_id}/review-state/clear", response_model=SmsConversationResponse)
async def clear_review_state(
    conversation_id: DatabaseId,
    payload: SmsConversationActionRequest = SmsConversationActionRequest(),
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    return await _transition_endpoint(
        conversation_id=conversation_id,
        action="clear_review",
        payload=payload,
        tenant=tenant,
        admin_user=admin_user,
        db=db,
    )


@router.patch("/{conversation_id}/controls", response_model=SmsConversationResponse)
async def update_conversation_controls(
    conversation_id: DatabaseId,
    payload: SmsConversationControlsUpdate,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Update conversation assistant UI controls (ai_enabled, is_pinned, is_blocked)."""
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )

    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    resulting_blocked = (
        payload.is_blocked if payload.is_blocked is not None else bool(conv.is_blocked)
    )
    if payload.ai_enabled is True:
        account = get_scoped_account(db, conversation=conv, require_enabled=True)
        if resulting_blocked:
            raise HTTPException(status_code=409, detail="Blocked conversations cannot enable AI.")
        if conv.state in {"needs-review", "escalated", "resolved"}:
            raise HTTPException(
                status_code=409,
                detail="This conversation state must be cleared through its audited workflow before enabling AI.",
            )
        if account is None or not account.ai_enabled or account.ai_mode not in {"draft", "autopilot"}:
            raise HTTPException(status_code=409, detail="The bound SMS line is not enabled for AI handling.")

    if payload.ai_enabled is not None:
        conv.ai_enabled = payload.ai_enabled
        if not payload.ai_enabled:
            if conv.state == "auto-reply":
                conv.state = "paused"
            cancel_pending_ai_jobs(db, conv.id)

    if payload.is_pinned is not None:
        conv.is_pinned = payload.is_pinned

    if payload.is_blocked is not None:
        conv.is_blocked = payload.is_blocked
        if payload.is_blocked:
            conv.ai_enabled = False
            conv.state = "paused"
            cancel_pending_ai_jobs(db, conv.id)

    record_event(
        db,
        tenant_id=tenant.id,
        conversation_id=conv.id,
        event_type="controls_updated",
        actor_id=admin_user.id,
        metadata={
            "ai_enabled": conv.ai_enabled,
            "is_pinned": conv.is_pinned,
            "is_blocked": conv.is_blocked,
            "state": conv.state,
        },
    )
    db.commit()
    db.refresh(conv)

    return _serialize_conversations(db, tenant.id, [conv])[0]


@router.post(
    "/{conversation_id}/answer-info-request",
    status_code=status.HTTP_200_OK,
)
async def answer_info_request(
    conversation_id: DatabaseId,
    payload: SmsAnswerInfoRequest,
    auto_curate: bool = Query(False),
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Staff answer to an info request: safely queue as a pending KnowledgeProposal.

    Live knowledge (CuratedMemory / SmsKnowledgeEntry) is NEVER modified directly,
    ensuring governed curator review before facts enter agent ground truth.
    """
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    question = (payload.question or "").strip()
    answer = (payload.answer or payload.reply or payload.knowledge or "").strip()
    if not question and not answer:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either question or answer must be provided.",
        )

    now = datetime.now(timezone.utc)
    fingerprint = hashlib.sha256(
        f"{tenant.id}:{conversation_id}:{question}:{answer}:{now.isoformat()}".encode("utf-8")
    ).hexdigest()

    scrubbed_question = scrub_pii(question) if question else None
    scrubbed_answer = scrub_pii(answer) if answer else None
    proposal = KnowledgeProposal(
        tenant_id=tenant.id,
        provider_id=conv.provider_id,
        proposal_type="gap",
        status="pending",
        category=payload.category or "faq",
        knowledge_kind="durable_fact",
        authority="conversation_candidate",
        user_query=scrubbed_question,
        proposed_response=scrubbed_answer,
        fingerprint=fingerprint,
        reason_code="staff_info_request_answer",
        confidence_score=1.0,
        contains_dynamic_fact=False,
        requires_review=True,
        evidence_count=1,
        created_at=now,
        updated_at=now,
    )
    db.add(proposal)
    db.flush()

    learning_event = LearningEvent(
        tenant_id=tenant.id,
        provider_id=conv.provider_id,
        conversation_id=str(conv.id),
        event_type="knowledge_answer",
        source="production_messages",
        customer_message=scrubbed_question,
        human_content=scrubbed_answer,
        status="pending",
        confidence_score=1.0,
        created_at=now,
    )
    db.add(learning_event)
    db.flush()

    curator_decision = None
    should_auto_curate = auto_curate or getattr(payload, "auto_curate", False)
    if should_auto_curate:
        from app.services.knowledge.curator import unified_curator
        curator_decision = unified_curator.process_learning_event(db, learning_event)

    reply_message = None
    should_send_reply = payload.send_reply is not False
    if should_send_reply and answer:
        if conv.is_blocked:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot send reply: conversation is blocked.",
            )
        account = get_scoped_account(db, conversation=conv, require_enabled=True)
        if account is None or not account.is_enabled:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot send reply: bound SMS account is missing or disabled.",
            )
        reply_status = "draft" if account.ai_mode == "draft" else "queued"
        try:
            reply_message = enqueue_outbound_message_transactional(
                db=db,
                account=account,
                conversation=conv,
                body=answer,
                author_type="staff",
                author_id=admin_user.id,
                status=reply_status,
            )
        except ValueError as exc:
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc),
            ) from exc
        if reply_message.status == "failed":
            db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Reply was blocked by outbound safety policy.",
            )
        cancel_pending_ai_jobs(db, conv.id)
        if conv.state == "needs-review":
            conv.state = "auto-reply" if conv.ai_enabled else "paused"

    record_event(
        db,
        tenant_id=tenant.id,
        conversation_id=conv.id,
        event_type="info_request_proposal_created",
        actor_id=admin_user.id,
        metadata={
            "proposal_id": proposal.id,
            "proposal_type": proposal.proposal_type,
            "category": proposal.category,
            "reply_message_id": reply_message.id if reply_message else None,
        },
    )
    db.commit()
    db.refresh(proposal)

    return {
        "status": "success",
        "proposal_id": proposal.id,
        "proposal_type": proposal.proposal_type,
        "learning_event_id": learning_event.id,
        "curated_memory_id": curator_decision.memory_id if curator_decision else None,
        "reply_message_id": reply_message.id if reply_message else None,
        "reply_status": reply_message.status if reply_message else None,
        "detail": "Knowledge answered and curated into memory." if curator_decision else "Knowledge proposal created and queued for curator review.",
    }


@router.get("/knowledge/proposals", response_model=List[dict])
async def list_conversation_knowledge_proposals(
    status: Optional[str] = "pending",
    proposal_type: Optional[str] = None,
    provider_id: Optional[int] = None,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    from .sms_settings import list_knowledge_proposals
    return await list_knowledge_proposals(
        status=status,
        proposal_type=proposal_type,
        provider_id=provider_id,
        tenant=tenant,
        _admin=_admin,
        db=db,
    )


@router.post("/knowledge/proposals/{proposal_id}/resolve")
async def resolve_conversation_knowledge_proposal(
    proposal_id: DatabaseId,
    payload: dict,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    from .sms_settings import resolve_knowledge_proposal, SmsProposalResolveRequest
    req = SmsProposalResolveRequest(**payload)
    return await resolve_knowledge_proposal(
        proposal_id=proposal_id,
        payload=req,
        tenant=tenant,
        admin_user=admin_user,
        db=db,
    )


@router.get("/{conversation_id}/messages", response_model=List[SmsMessageResponse])
async def list_conversation_messages(
    conversation_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    # Verify conversation belongs to tenant and is not soft-deleted
    conv = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.id == conversation_id,
            SmsConversation.tenant_id == tenant.id,
            SmsConversation.deleted_at.is_(None),
        )
        .first()
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    messages = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conversation_id,
            SmsMessage.tenant_id == tenant.id,
            SmsMessage.provider_id == conv.provider_id,
            SmsMessage.sms_account_id == conv.sms_account_id,
        )
        .order_by(
            SmsMessage.occurred_at.asc(),
            SmsMessage.received_at.asc(),
            SmsMessage.id.asc(),
        )
        .all()
    )

    return messages


@router.post("/{conversation_id}/messages", response_model=SmsMessageResponse)
async def send_manual_reply(
    conversation_id: DatabaseId,
    payload: SmsMessageCreate,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    if conv.is_blocked:
        raise HTTPException(status_code=409, detail="Unblock this contact before sending.")
    if not payload.client_request_id:
        raise HTTPException(status_code=422, detail="client_request_id is required.")

    existing = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.tenant_id == tenant.id,
            SmsMessage.conversation_id == conv.id,
            SmsMessage.sms_account_id == conv.sms_account_id,
            SmsMessage.client_request_id == payload.client_request_id,
        )
        .first()
    )
    if existing is not None:
        return existing

    account = get_scoped_account(db, conversation=conv, require_enabled=True)
    if not account or not account.is_enabled:
        raise HTTPException(
            status_code=400, detail="SMS account is disabled or missing."
        )

    # 1. Enqueue message
    msg = enqueue_outbound_message_transactional(
        db=db,
        account=account,
        conversation=conv,
        body=payload.body,
        author_type="staff",
        author_id=admin_user.id,
        status="queued",
        client_request_id=payload.client_request_id,
    )
    if msg.status == "failed":
        db.commit()
        raise HTTPException(
            status_code=409,
            detail="The message was blocked by the outbound safety policy.",
        )

    # 2. Cancel pending AI jobs (since staff took action, current turn is resolved)
    cancel_pending_ai_jobs(db, conv.id)

    # 3. Log event (preserve conv.ai_enabled and conv.state; no forced auto-takeover)
    record_event(
        db,
        tenant_id=tenant.id,
        conversation_id=conv.id,
        event_type="staff_replied",
        actor_id=admin_user.id,
        metadata={"message_id": msg.id},
    )

    db.commit()
    db.refresh(msg)
    return msg


@router.post("/{conversation_id}/messages/mms", response_model=SmsMessageResponse)
async def send_manual_mms_reply(
    conversation_id: DatabaseId,
    file: UploadFile = File(...),
    caption: Optional[str] = Form(None),
    client_request_id: Optional[str] = Form(None),
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Upload a validated MMS image (<=5MB, JPEG/PNG/WebP) and enqueue outbound MMS."""
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    if conv.is_blocked:
        raise HTTPException(status_code=409, detail="Unblock this contact before sending.")

    account = get_scoped_account(db, conversation=conv, require_enabled=True)
    if not account or not account.is_enabled:
        raise HTTPException(
            status_code=400, detail="SMS account is disabled or missing."
        )

    # Read bounded bytes (+1 byte to detect > 5MB before writing to disk)
    raw_bytes = await file.read(MMS_MAX_BYTES + 1)
    if len(raw_bytes) > MMS_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="MMS image must be no larger than 5 MB.",
        )

    try:
        saved_meta = validate_and_save_mms_image(raw_bytes)
    except OverflowError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    body_text = (caption or "").strip() or "[MMS Photo]"
    try:
        msg = enqueue_outbound_message_transactional(
            db=db,
            account=account,
            conversation=conv,
            body=body_text,
            author_type="staff",
            author_id=admin_user.id,
            status="queued",
            client_request_id=(client_request_id or "").strip() or None,
            ai_metadata={"attachments": [saved_meta]},
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    if msg.status == "failed":
        db.commit()
        raise HTTPException(
            status_code=409,
            detail="The message was blocked by the outbound safety policy.",
        )

    cancel_pending_ai_jobs(db, conv.id)
    record_event(
        db,
        tenant_id=tenant.id,
        conversation_id=conv.id,
        event_type="staff_replied",
        actor_id=admin_user.id,
        metadata={"message_id": msg.id, "mms": True},
    )
    db.commit()
    db.refresh(msg)
    return msg


@router.get("/{conversation_id}/messages/{message_id}/media")
async def get_message_mms_media(
    conversation_id: DatabaseId,
    message_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    _admin: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Serve a tenant-scoped MMS image with Cache-Control: no-store and nosniff."""
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    msg = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.id == message_id,
            SmsMessage.conversation_id == conv.id,
            SmsMessage.tenant_id == tenant.id,
        )
        .first()
    )
    if not msg:
        raise HTTPException(status_code=404, detail="Message not found.")

    raw_meta = msg.ai_metadata if isinstance(msg.ai_metadata, dict) else {}
    attachments = raw_meta.get("attachments")
    if not isinstance(attachments, list) or not attachments:
        raise HTTPException(status_code=404, detail="No media attachment found on this message.")

    first_att = attachments[0] if isinstance(attachments[0], dict) else {}
    media_rel_path = first_att.get("media_rel_path")
    content_type = first_att.get("content_type") or "application/octet-stream"
    if not media_rel_path:
        raise HTTPException(status_code=404, detail="Media file reference missing.")

    try:
        raw_bytes = load_mms_image_bytes(str(media_rel_path))
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail="MMS media file not found.") from exc

    return Response(
        content=raw_bytes,
        media_type=str(content_type),
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/{conversation_id}/messages/{message_id}", status_code=status.HTTP_200_OK)
async def delete_conversation_message(
    conversation_id: DatabaseId,
    message_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """FK-safely delete a single message from a tenant-scoped SMS conversation."""
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    msg = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.id == message_id,
            SmsMessage.conversation_id == conv.id,
            SmsMessage.tenant_id == tenant.id,
        )
        .first()
    )
    if not msg:
        raise HTTPException(status_code=404, detail="Message not found.")

    outbound_jobs = (
        db.query(SmsOutboundJob)
        .filter(SmsOutboundJob.message_id == msg.id)
        .populate_existing()
        .with_for_update()
        .all()
    )
    if any(job.status == "PROCESSING" for job in outbound_jobs):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot delete message while outbound delivery is actively processing.",
        )
    if msg.status == "queued":
        generation = int((msg.ai_metadata or {}).get("retry_generation") or 0)
        settle_sms_usage(db, tenant.id, queued_key(tenant.id, msg.id, generation), "rejected")

    db.query(SmsOutboundJob).filter(SmsOutboundJob.message_id == msg.id).delete(
        synchronize_session=False
    )
    db.query(SmsDeliveryReceipt).filter(SmsDeliveryReceipt.message_id == msg.id).delete(
        synchronize_session=False
    )
    db.query(SmsMessage).filter(SmsMessage.parent_message_id == msg.id).update(
        {SmsMessage.parent_message_id: None}, synchronize_session=False
    )
    db.query(SmsAiJob).filter(SmsAiJob.source_message_id == msg.id).update(
        {SmsAiJob.source_message_id: None}, synchronize_session=False
    )

    db.delete(msg)
    record_event(
        db,
        tenant_id=tenant.id,
        conversation_id=conv.id,
        event_type="message_deleted",
        actor_id=admin_user.id,
        metadata={"message_id": message_id},
    )
    db.commit()
    return {"ok": True, "deleted_message_id": message_id}


@router.delete("/{conversation_id}", status_code=status.HTTP_200_OK)
async def delete_conversation(
    conversation_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    """Soft-delete a tenant-owned SMS conversation and cancel any pending AI jobs."""
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    soft_delete_conversation(db, conversation=conv, actor_id=admin_user.id)
    db.commit()
    return {"status": "success", "deleted_conversation_id": conv.id}


@router.post("/{conversation_id}/takeover", response_model=SmsConversationResponse)
async def takeover_conversation(
    conversation_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    transition_conversation(
        db,
        conversation=conv,
        action="takeover",
        actor_id=admin_user.id,
        reason=None,
    )
    db.commit()
    db.refresh(conv)

    return _serialize_conversations(db, tenant.id, [conv])[0]


@router.post("/{conversation_id}/auto-reply", response_model=SmsConversationResponse)
async def restore_auto_reply(
    conversation_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    admin_user: User = Depends(get_current_admin),
    db: Session = Depends(get_db),
):
    conv = get_scoped_conversation(
        db, tenant_id=tenant.id, conversation_id=conversation_id
    )
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found.")

    try:
        transition_conversation(
            db,
            conversation=conv,
            action="release",
            actor_id=admin_user.id,
            reason=None,
        )
    except SmsOperationConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    db.commit()
    db.refresh(conv)

    return _serialize_conversations(db, tenant.id, [conv])[0]
