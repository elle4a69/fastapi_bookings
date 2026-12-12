import logging
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy.orm import Session

from ...models.sms_account import SmsAccount
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.sms_outbox import SmsOutboundJob, SmsConversationEvent

logger = logging.getLogger(__name__)

OUTBOUND_SAFETY_BLOCKLIST = (
    "[[handoff",
    "system_prompt",
    "safety rules",
    "internal notes",
    "as an ai assistant",
    "internal policy",
    "under platform rules",
    "hidden notes",
    "prompt profile",
    "platform rules",
)


def is_outbound_body_safe(body: str) -> bool:
    normalized = body.strip().lower()
    return bool(normalized) and not any(term in normalized for term in OUTBOUND_SAFETY_BLOCKLIST)

def enqueue_outbound_message_transactional(
    db: Session,
    account: Optional[SmsAccount],
    conversation: SmsConversation,
    body: str,
    author_type: str,  # 'staff', 'fixed_autoresponder', 'ai', 'system'
    author_id: Optional[int] = None,
    status: str = "queued",  # 'queued', 'draft'
    parent_message_id: Optional[int] = None,
    customer_turn_ref: Optional[str] = None,
    client_request_id: Optional[str] = None,
    allow_opted_out_confirmation: bool = False,
) -> SmsMessage:
    """Creates an SmsMessage and enqueues a delivery job in one transaction."""
    if account is not None and (
        account.id != conversation.sms_account_id
        or account.tenant_id != conversation.tenant_id
        or account.provider_id != conversation.provider_id
    ):
        raise ValueError("SMS account and conversation scope do not match.")
    delivery_unavailable = (
        account is None
        or not account.is_enabled
    )
    if status == "queued" and (
        delivery_unavailable or getattr(conversation, "is_blocked", False)
    ):
        raise ValueError("Outbound delivery is disabled for this conversation.")

    # Per-account opt-out gate (fail closed unless explicit statutory STOP confirmation)
    if status == "queued" and account is not None and not allow_opted_out_confirmation:
        from .bulk_campaign_service import is_phone_opted_out

        if is_phone_opted_out(
            db,
            conversation.tenant_id,
            account.id,
            conversation.customer_address,
        ):
            raise ValueError("Recipient has opted out of SMS on this account.")

    # 0. Entitlement and Quota Check (WP3)
    if status == "queued":
        from app.services.platform_billing.entitlement_guard import (
            EntitlementGuardService,
            ENTITLEMENT_SMS_ENABLED,
            ENTITLEMENT_SMS_MONTHLY_MESSAGES,
        )
        if not EntitlementGuardService.has_entitlement(db, conversation.tenant_id, ENTITLEMENT_SMS_ENABLED, True):
            raise ValueError("SMS entitlement ('sms.enabled') is not active for this tenant.")
        EntitlementGuardService.check_quota(
            db=db,
            tenant_id=conversation.tenant_id,
            quota_key=ENTITLEMENT_SMS_MONTHLY_MESSAGES,
            requested_quantity=1,
            raise_exception=True,
        )

    # 1. Idempotency Check using Client Request ID (e.g. for UI double clicks)
    if client_request_id:
        existing_msg = db.query(SmsMessage).filter(
            SmsMessage.tenant_id == conversation.tenant_id,
            SmsMessage.provider_id == conversation.provider_id,
            SmsMessage.conversation_id == conversation.id,
            SmsMessage.sms_account_id == (account.id if account else None),
            SmsMessage.client_request_id == client_request_id
        ).first()
        if existing_msg:
            logger.info("Duplicate outbound send was deduplicated.")
            return existing_msg

    # 2. Prevent duplicate AI replies for the same turn (AI safety rule)
    if author_type == "ai" and customer_turn_ref:
        existing_ai_reply = db.query(SmsMessage).filter(
            SmsMessage.tenant_id == conversation.tenant_id,
            SmsMessage.conversation_id == conversation.id,
            SmsMessage.author_type == "ai",
            SmsMessage.customer_turn_ref == customer_turn_ref
        ).first()
        if existing_ai_reply:
            logger.warning("Duplicate AI reply was blocked.")
            return existing_ai_reply

    # 3. Safety check on outbound body content to prevent leaks
    if not is_outbound_body_safe(body):
        # Create as a failed message and log a safety event, bypassing SMS outbox send
        message = SmsMessage(
            tenant_id=account.tenant_id if account else conversation.tenant_id,
            provider_id=account.provider_id if account else conversation.provider_id,
            sms_account_id=account.id if account else None,
            conversation_id=conversation.id,
            body=body,
            normalized_body=body.strip().lower(),
            direction="outbound",
            author_type=author_type,
            author_id=author_id,
            status="failed",
            parent_message_id=parent_message_id,
            client_request_id=client_request_id,
            customer_turn_ref=customer_turn_ref,
            occurred_at=datetime.now(timezone.utc),
            received_at=datetime.now(timezone.utc)
        )
        db.add(message)
        db.flush()

        event = SmsConversationEvent(
            conversation_id=conversation.id,
            type="outbound_safety_blocked",
            meta={"message_id": message.id}
        )
        db.add(event)
        db.flush()
        logger.warning("Outbound SMS safety policy blocked delivery.")
        return message

    # 4. Create SmsMessage record
    message = SmsMessage(
        tenant_id=account.tenant_id if account else conversation.tenant_id,
        provider_id=account.provider_id if account else conversation.provider_id,
        sms_account_id=account.id if account else None,
        conversation_id=conversation.id,
        body=body,
        normalized_body=body.strip().lower(),
        direction="draft" if status == "draft" else "outbound",
        author_type=author_type,
        author_id=author_id,
        status=status,
        parent_message_id=parent_message_id,
        client_request_id=client_request_id,
        customer_turn_ref=customer_turn_ref,
        ai_metadata={"opt_out_confirmation": True} if allow_opted_out_confirmation else None,
        occurred_at=datetime.now(timezone.utc),
        received_at=datetime.now(timezone.utc)
    )
    db.add(message)
    db.flush()  # populate message.id

    # 4. If queued, create SmsOutboundJob record and record metered usage
    if status == "queued":
        job = SmsOutboundJob(
            message_id=message.id,
            sms_account_id=account.id if account else None,
            status="PENDING",
            retry_count=0,
            created_at=datetime.now(timezone.utc)
        )
        db.add(job)

        # Record metered usage event with deduplication
        from app.services.platform_billing.entitlement_guard import EntitlementGuardService
        meter_idempotency_key = f"sms:{message.tenant_id}:msg_{message.id}"
        EntitlementGuardService.record_usage_with_deduplication(
            db=db,
            tenant_id=message.tenant_id,
            meter_key="sms_outbound",
            quantity=1,
            idempotency_key=meter_idempotency_key,
            occurred_at=message.occurred_at,
        )
        
    # Update conversation's last activity
    conversation.last_activity_at = datetime.now(timezone.utc)
    db.flush()
    
    return message
