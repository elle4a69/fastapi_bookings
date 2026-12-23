import json
import logging
import hashlib
import random
import re
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from fastapi import Request, HTTPException

from .transports import get_transport_adapter
from .transports.base import IgnoredWebhookEvent
from ...models.bulk_sms import BulkSmsCampaign, BulkSmsRecipient
from ...models.sms_account import SmsAccount
from ...models.sms_arrival import SmsArrivalSession
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.sms_receipt import SmsInboundReceipt
from ...models.sms_outbox import SmsOutboundJob, SmsConversationEvent, SmsAiJob
from ...models.client import Client
from .outbound_service import enqueue_outbound_message_transactional

logger = logging.getLogger(__name__)

OUTBOUND_ECHO_WINDOW_SECONDS = 300
INBOUND_CONTENT_DEDUP_WINDOW_SECONDS = 15


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def is_allowed_au_mobile_sender(raw_sender: str) -> bool:
    """Return True only when raw_sender is a digits-only AU mobile starting with 614 or 04."""
    text = str(raw_sender or "").strip()
    if not text:
        return False
    if text.startswith("+"):
        text = text[1:]
    cleaned = re.sub(r"[\s\-()]", "", text)
    if not cleaned or not cleaned.isdigit():
        return False
    return cleaned.startswith("614") or cleaned.startswith("04")


def _matching_clients(db: Session, tenant_id: int, address: str, adapter) -> list[Client]:
    """Find every normalized match in this tenant, stopping once ambiguity is known."""
    matches = []
    candidates = db.query(Client).filter(Client.tenant_id == tenant_id, Client.phone.isnot(None))
    for client in candidates.yield_per(500):
        if adapter.normalise_address(client.phone) == address:
            matches.append(client)
            if len(matches) == 2:
                break
    return matches


def _has_active_arrival_session(db: Session, conversation_id: int) -> bool:
    """Return True when the conversation has an open, arrived, unacknowledged arrival session."""
    return (
        db.query(SmsArrivalSession.id)
        .filter(
            SmsArrivalSession.conversation_id == conversation_id,
            SmsArrivalSession.arrived_at.isnot(None),
            SmsArrivalSession.acknowledged_at.is_(None),
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
        )
        .first()
        is not None
    )


def _is_outbound_echo(
    db: Session,
    *,
    account: SmsAccount,
    conversation: Optional[SmsConversation],
    customer_address: str,
    inbound_body: str,
    now_utc: datetime,
) -> bool:
    """Return True if inbound_body matches an outbound SMS or bulk SMS sent to this phone within 300s."""
    normalized_inbound = " ".join(str(inbound_body or "").strip().split())
    if not normalized_inbound:
        return False
    echo_cutoff = now_utc - timedelta(seconds=OUTBOUND_ECHO_WINDOW_SECONDS)

    if conversation is not None:
        recent_outbound = (
            db.query(SmsMessage.body)
            .filter(
                SmsMessage.conversation_id == conversation.id,
                SmsMessage.tenant_id == account.tenant_id,
                SmsMessage.direction == "outbound",
                SmsMessage.status.notin_(("failed", "discarded", "cancelled")),
                SmsMessage.occurred_at >= echo_cutoff,
            )
            .all()
        )
        if any(
            " ".join(str(row.body or "").strip().split()) == normalized_inbound
            for row in recent_outbound
        ):
            return True

    candidates = {customer_address}
    if not customer_address.startswith("+"):
        candidates.add(f"+{customer_address}")
    else:
        candidates.add(customer_address.lstrip("+"))

    recent_bulk = (
        db.query(BulkSmsRecipient.rendered_body)
        .join(BulkSmsCampaign, BulkSmsRecipient.campaign_id == BulkSmsCampaign.id)
        .filter(
            BulkSmsCampaign.tenant_id == account.tenant_id,
            BulkSmsCampaign.sms_account_id == account.id,
            BulkSmsRecipient.tenant_id == account.tenant_id,
            BulkSmsRecipient.phone_e164.in_(list(candidates)),
            BulkSmsRecipient.status == "sent",
            BulkSmsRecipient.sent_at >= echo_cutoff,
        )
        .all()
    )
    if any(
        " ".join(str(row.rendered_body or "").strip().split()) == normalized_inbound
        for row in recent_bulk
    ):
        return True

    return False

async def process_inbound_webhook(
    db: Session,
    transport_type: str,
    account_public_id: str,
    request: Request
) -> dict:
    """Intake pipeline for incoming SMS webhooks."""
    # 1. Resolve enabled SMS account
    account = db.query(SmsAccount).filter(
        SmsAccount.public_id == account_public_id,
        SmsAccount.transport_type == transport_type,
        SmsAccount.is_enabled == True
    ).first()
    
    if not account:
        logger.warning("Inbound webhook rejected for an unknown or disabled SMS account.")
        raise HTTPException(status_code=404, detail="SMS account not found or disabled.")

    adapter = get_transport_adapter(transport_type)

    # 2. Verify signature
    await adapter.verify_webhook(request, account)

    # 3. Parse and normalize
    try:
        norm_msg = await adapter.parse_inbound(request, account)
    except IgnoredWebhookEvent as ignored:
        logger.info("Ignoring non-inbound SMS webhook event=%s for account_id=%s.", ignored.event, account.id)
        return {
            "status": "ignored",
            "event": ignored.event,
        }
    
    if not norm_msg.sender:
        logger.warning("Inbound SMS rejected: Customer phone number is invalid or cannot be normalized.")
        raise HTTPException(status_code=422, detail="Customer phone number format is invalid.")

    # 3a. Configurable AU mobile sender filter
    if bool(getattr(account, "restrict_au_mobile_only", True)) and not is_allowed_au_mobile_sender(norm_msg.sender):
        logger.warning(
            "Inbound SMS ignored by AU mobile filter for account_id=%s tenant_id=%s.",
            account.id,
            account.tenant_id,
        )
        return {
            "status": "ignored",
            "reason": "invalid_sender_prefix",
        }

    # 3b. Self-sender loop protection (ignore inbound messages from our own tenant SMS lines)
    own_addresses = set()
    if account.sender_address:
        norm_own = adapter.normalise_address(account.sender_address)
        if norm_own:
            own_addresses.add(norm_own)
    tenant_accounts = (
        db.query(SmsAccount.sender_address)
        .filter(
            SmsAccount.tenant_id == account.tenant_id,
            SmsAccount.is_enabled == True,
        )
        .all()
    )
    for (addr,) in tenant_accounts:
        if addr:
            norm_addr = adapter.normalise_address(addr)
            if norm_addr:
                own_addresses.add(norm_addr)

    if norm_msg.sender in own_addresses:
        logger.warning(
            "Inbound SMS ignored by self-sender loop guard for account_id=%s tenant_id=%s.",
            account.id,
            account.tenant_id,
        )
        return {
            "status": "ignored",
            "reason": "self_sender_loop_guard",
        }

    # 4. Atomic Idempotency Check using Inbound Receipts (savepoint + IntegrityError)
    receipt_key = hashlib.sha256(
        f"{account.id}:{norm_msg.event_key}".encode("utf-8")
    ).hexdigest()
    try:
        with db.begin_nested():
            receipt = SmsInboundReceipt(
                sms_account_id=account.id,
                event_key=receipt_key,
                raw_payload=None,
            )
            db.add(receipt)
            db.flush()
    except IntegrityError:
        logger.info("Duplicate inbound event was deduplicated atomically.")
        conversation = db.query(SmsConversation).filter(
            SmsConversation.sms_account_id == account.id,
            SmsConversation.customer_address == norm_msg.sender
        ).first()
        return {
            "status": "success",
            "duplicate": True,
            "conversation_id": conversation.id if conversation else None
        }

    # 5. Resolve or create conversation
    customer_address = norm_msg.sender
    conversation = db.query(SmsConversation).filter(
        SmsConversation.sms_account_id == account.id,
        SmsConversation.customer_address == customer_address
    ).first()

    # 5a. 300-second outbound echo suppression (against SmsMessage + BulkSmsRecipient)
    from ...core.clock import tenant_now

    now_utc = tenant_now(account.tenant_id, db)
    if _is_outbound_echo(
        db,
        account=account,
        conversation=conversation,
        customer_address=customer_address,
        inbound_body=norm_msg.body,
        now_utc=now_utc,
    ):
        db.rollback()
        logger.warning(
            "Inbound SMS ignored as outbound echo within %ss for account_id=%s.",
            OUTBOUND_ECHO_WINDOW_SECONDS,
            account.id,
        )
        return {
            "status": "ignored",
            "reason": "outbound_echo",
        }

    # 5a-ii. 15-second content+sender sliding-window dedup (dual-webhook / carrier retry protection)
    if conversation is not None:
        incoming_normalized = norm_msg.body.strip().lower()
        recent_same_body = (
            db.query(SmsMessage)
            .filter(
                SmsMessage.conversation_id == conversation.id,
                SmsMessage.tenant_id == account.tenant_id,
                SmsMessage.direction == "inbound",
                SmsMessage.normalized_body == incoming_normalized,
            )
            .order_by(SmsMessage.id.desc())
            .limit(5)
            .all()
        )
        for existing_msg in recent_same_body:
            existing_ts = _as_utc(existing_msg.received_at or existing_msg.occurred_at)
            if existing_ts is not None and (now_utc - existing_ts).total_seconds() <= INBOUND_CONTENT_DEDUP_WINDOW_SECONDS:
                db.commit()
                logger.info(
                    "Duplicate inbound SMS suppressed by %ss content window for conversation_id=%s.",
                    INBOUND_CONTENT_DEDUP_WINDOW_SECONDS,
                    conversation.id,
                )
                return {
                    "status": "success",
                    "duplicate": True,
                    "dedup_reason": "content_window",
                    "conversation_id": conversation.id,
                }

    # 5b. Re-open soft-deleted conversation when customer sends a new inbound SMS
    if conversation is not None and getattr(conversation, "deleted_at", None) is not None:
        conversation.deleted_at = None

    # Do not choose a client when multiple existing records share this number.
    matching_clients = _matching_clients(db, account.tenant_id, customer_address, adapter)
    ambiguous_client = len(matching_clients) > 1
    matching_client = matching_clients[0] if len(matching_clients) == 1 else None
    is_new_conversation = False
    if not conversation:
        is_new_conversation = True
        conversation = SmsConversation(
            tenant_id=account.tenant_id,
            provider_id=account.provider_id,
            sms_account_id=account.id,
            customer_address=customer_address,
            client_id=matching_client.id if matching_client else None,
            state=(
                "auto-reply"
                if account.ai_enabled and account.ai_mode in {"draft", "autopilot"}
                else "paused"
            ),
            unread_count=0
        )
        db.add(conversation)
        db.flush()  # populate conversation.id

    # 6. Save message and update conversation (receipt already inserted atomically in step 4)

    # Determine unique turn identifier for grouping bursts
    # If the last message was inbound and within 5 seconds, reuse its turn ref, otherwise new turn ref
    turn_ref = f"turn_{norm_msg.event_key}"
    last_msg = db.query(SmsMessage).filter(
        SmsMessage.conversation_id == conversation.id
    ).order_by(SmsMessage.occurred_at.desc()).first()
    
    if last_msg and last_msg.direction == "inbound" and last_msg.received_at:
        t1 = norm_msg.received_at
        t2 = last_msg.received_at
        if t1.tzinfo is not None and t2.tzinfo is None:
            t2 = t2.replace(tzinfo=timezone.utc)
        elif t1.tzinfo is None and t2.tzinfo is not None:
            t1 = t1.replace(tzinfo=timezone.utc)
        time_diff = t1 - t2
        if time_diff.total_seconds() <= 10.0:
            turn_ref = last_msg.customer_turn_ref or turn_ref

    inbound_message = SmsMessage(
        tenant_id=account.tenant_id,
        provider_id=account.provider_id,
        sms_account_id=account.id,
        conversation_id=conversation.id,
        body=norm_msg.body,
        normalized_body=norm_msg.body.strip().lower(),
        direction="inbound",
        author_type="customer",
        status="received",
        provider_message_id=norm_msg.event_key,
        customer_turn_ref=turn_ref,
        occurred_at=norm_msg.received_at,
        received_at=tenant_now(account.tenant_id, db)
    )
    db.add(inbound_message)

    # Update conversation status
    conversation.unread_count += 1
    conversation.last_activity_at = tenant_now(account.tenant_id, db)
    db.flush()

    # 6a. Per-account STOP / UNSTOP keyword intercept (bulk SMS opt-out only; does not block 1:1)
    from .bulk_campaign_service import (
        handle_inbound_opt_out_keyword,
        has_recent_bulk_sms_sent_to_phone,
    )

    opt_out_result = handle_inbound_opt_out_keyword(
        db=db,
        tenant_id=account.tenant_id,
        account=account,
        conversation=conversation,
        inbound_body=norm_msg.body,
    )
    if opt_out_result is not None:
        db.commit()
        return {
            "status": "success",
            "duplicate": False,
            "conversation_id": conversation.id,
            "autoresponder_sent": False,
            "ai_job_enqueued": False,
            "opt_out_action": opt_out_result["action"],
            "opt_out_keyword": opt_out_result["keyword"],
        }

    # Keep the message for staff, but do not run arrival, booking or automated replies
    # against an ambiguous client identity. Existing links are preserved for review.
    if ambiguous_client:
        conversation.state = "needs-review"
        db.query(SmsAiJob).filter(
            SmsAiJob.conversation_id == conversation.id,
            SmsAiJob.status == "PENDING",
        ).update({"status": "CANCELLED"}, synchronize_session=False)
        db.add(SmsConversationEvent(
            tenant_id=account.tenant_id,
            conversation_id=conversation.id,
            type="ai_reply_skipped",
            meta={"reason": "ambiguous_client_identity", "message_id": inbound_message.id},
        ))
        db.commit()
        return {
            "status": "success", "duplicate": False, "conversation_id": conversation.id,
            "autoresponder_sent": False, "ai_job_enqueued": False,
            "skipped_reason": "ambiguous_client_identity",
        }

    # 6b-i. Inbound SMS -> Arrival v2 tunnel (keyword check-in + live chat mirror)
    # Runs before the workflow LLM classifier so arrival keywords immediately resolve any
    # active late-client case via resolve_case_on_arrival without an OpenAI round-trip.
    from .arrival_service import handle_inbound_sms_arrival_tunnel

    # Persist the real inbound message before any guarded decision. A failed
    # or contested decision must never erase the customer's message.
    receipt_message_id = inbound_message.id
    receipt_time = inbound_message.received_at or now_utc
    receipt_conversation_id = conversation.id
    receipt_tenant_id = conversation.tenant_id
    db.commit()
    from .arrival_service import SmsArrivalDecisionUnavailable
    from sqlalchemy.exc import DBAPIError

    arrival_tunnel_result = None
    for decision_attempt in range(3):
        try:
            conversation = db.query(SmsConversation).filter(
                SmsConversation.id == receipt_conversation_id,
                SmsConversation.tenant_id == receipt_tenant_id).one()
            arrival_tunnel_result = handle_inbound_sms_arrival_tunnel(
                db, conversation=conversation, inbound_body=norm_msg.body,
                now=receipt_time, inbound_message_id=receipt_message_id)
            # Release the advisory guard before all model or transport calls.
            db.commit()
            break
        except (SmsArrivalDecisionUnavailable, DBAPIError):
            db.rollback()
            if decision_attempt < 2:
                continue
            conversation = db.query(SmsConversation).filter(
                SmsConversation.id == receipt_conversation_id,
                SmsConversation.tenant_id == receipt_tenant_id).one()
            db.add(SmsConversationEvent(tenant_id=receipt_tenant_id,
                conversation_id=receipt_conversation_id, type='arrival_sms_needs_review',
                meta={'reason':'decision_unavailable','message_id':receipt_message_id}))
            from ..booking.appointment_workflow_service import _post_assistant_message
            from .transactional_stream import transactional_stream_events
            with transactional_stream_events(db, receipt_tenant_id):
                _post_assistant_message(db, tenant_id=receipt_tenant_id,
                    provider_id=conversation.provider_id, sender='system',
                    text=f'Please review the arrival SMS in conversation #{receipt_conversation_id}.',
                    metadata={'conversation_id':receipt_conversation_id,'message_id':receipt_message_id},
                    requires_alert=True,emit_sse=True)
            db.commit()
            arrival_tunnel_result = {'checked_in':False,'mirrored':False,'reason':'decision_unavailable'}
        except Exception:
            db.rollback()
            logger.warning('Inbound SMS arrival decision failed; preserved message needs staff review')
            conversation = db.query(SmsConversation).filter(
                SmsConversation.id == receipt_conversation_id,
                SmsConversation.tenant_id == receipt_tenant_id).one()
            db.add(SmsConversationEvent(tenant_id=receipt_tenant_id, conversation_id=receipt_conversation_id,
                type='arrival_sms_needs_review', meta={'reason':'decision_failed','message_id':receipt_message_id}))
            from ..booking.appointment_workflow_service import _post_assistant_message
            from .transactional_stream import transactional_stream_events
            with transactional_stream_events(db, receipt_tenant_id):
                _post_assistant_message(db, tenant_id=receipt_tenant_id,
                    provider_id=conversation.provider_id, sender='system',
                    text=f'Please review the arrival SMS in conversation #{receipt_conversation_id}.',
                    metadata={'conversation_id':receipt_conversation_id,'message_id':receipt_message_id},
                    requires_alert=True,emit_sse=True)
            db.commit()
            arrival_tunnel_result = {'checked_in':False,'mirrored':False,'reason':'decision_failed'}
            break

    # 6b-ii. Commit inbound receipt/message/conversation BEFORE awaiting async workflow LLM classifier
    # so zero PostgreSQL row locks are held across OpenAI HTTP calls.
    from ..booking.appointment_workflow_service import (
        handle_client_workflow_reply,
        has_active_appointment_workflow_case,
    )

    if arrival_tunnel_result is None and has_active_appointment_workflow_case(
        db,
        tenant_id=account.tenant_id,
        conversation_id=conversation.id,
        client_id=conversation.client_id,
    ):
        db.commit()
        try:
            await handle_client_workflow_reply(db, conversation, inbound_message, now=now_utc)
            db.commit()
        except Exception:
            db.rollback()
            logger.warning(
                "Appointment workflow inbound SMS hook failed for conversation_id=%s",
                conversation.id,
                exc_info=True,
            )

    # 6c. Arrival & active appointment workflow hard-stop
    hard_stop_reason: Optional[str] = None
    if arrival_tunnel_result is not None or _has_active_arrival_session(db, conversation.id):
        hard_stop_reason = "active_arrival_session"
    elif has_active_appointment_workflow_case(
        db,
        tenant_id=account.tenant_id,
        conversation_id=conversation.id,
        client_id=conversation.client_id,
    ):
        hard_stop_reason = "active_appointment_workflow"

    if hard_stop_reason is not None:
        db.add(
            SmsConversationEvent(
                tenant_id=account.tenant_id,
                conversation_id=conversation.id,
                type="ai_reply_skipped",
                meta={"reason": hard_stop_reason, "message_id": inbound_message.id},
            )
        )
        db.commit()
        return {
            "status": "success",
            "duplicate": False,
            "conversation_id": conversation.id,
            "autoresponder_sent": False,
            "ai_job_enqueued": False,
            "skipped_reason": hard_stop_reason,
        }

    # 7. Check for First-Contact Fixed Autoresponder (cooldown_days + bulk suppression + optional delay)
    autoresponder_sent = False
    autoresponder_scheduled = False
    if (
        account.autoresponder_enabled
        and account.autoresponder_text
        and conversation.state == "auto-reply"
        and not getattr(conversation, "is_blocked", False)
    ):
        cooldown_days = max(0, int(getattr(account, "autoresponder_cooldown_days", 30) or 0))
        cooldown_cutoff = now_utc - timedelta(days=cooldown_days)

        prior_recent_customer = (
            db.query(SmsMessage.id)
            .filter(
                SmsMessage.conversation_id == conversation.id,
                SmsMessage.direction == "inbound",
                SmsMessage.id != inbound_message.id,
                SmsMessage.occurred_at >= cooldown_cutoff,
            )
            .first()
        )
        prior_recent_autoresponder = (
            db.query(SmsMessage.id)
            .filter(
                SmsMessage.conversation_id == conversation.id,
                SmsMessage.author_type == "fixed_autoresponder",
                SmsMessage.occurred_at >= cooldown_cutoff,
            )
            .first()
        )
        recent_bulk_sent = has_recent_bulk_sms_sent_to_phone(
            db,
            account.tenant_id,
            account.id,
            customer_address,
        )

        if not prior_recent_customer and not prior_recent_autoresponder and not recent_bulk_sent:
            delay_seconds = max(0, int(getattr(account, "autoresponder_delay_seconds", 0) or 0))
            if delay_seconds > 0:
                db.add(
                    SmsAiJob(
                        tenant_id=account.tenant_id,
                        conversation_id=conversation.id,
                        customer_turn_ref=turn_ref,
                        job_type="first_contact_autoresponder",
                        source_message_id=inbound_message.id,
                        status="PENDING",
                        created_at=now_utc,
                        run_at=now_utc + timedelta(seconds=delay_seconds),
                    )
                )
                autoresponder_scheduled = True
            else:
                reply_body = account.autoresponder_text.replace("{name}", "there")

                enqueue_outbound_message_transactional(
                    db=db,
                    account=account,
                    conversation=conversation,
                    body=reply_body,
                    author_type="fixed_autoresponder",
                    parent_message_id=inbound_message.id,
                    customer_turn_ref=turn_ref,
                )

                event = SmsConversationEvent(
                    tenant_id=account.tenant_id,
                    conversation_id=conversation.id,
                    type="autoresponder_triggered",
                    meta={"message_id": inbound_message.id},
                )
                db.add(event)
                autoresponder_sent = True

    # 8. Check for AI Reply enqueuing (configurable debounce bounds, burst cancel)
    ai_job_enqueued = False
    if (
        account.ai_enabled
        and account.ai_mode in {"draft", "autopilot"}
        and conversation.state == "auto-reply"
        and getattr(conversation, "ai_enabled", True)
        and not getattr(conversation, "is_blocked", False)
        and not autoresponder_sent
        and not autoresponder_scheduled
    ):
        # Cancel any pending AI reply jobs for this conversation (burst debounce)
        db.query(SmsAiJob).filter(
            SmsAiJob.conversation_id == conversation.id,
            SmsAiJob.job_type == "ai_reply",
            SmsAiJob.status == "PENDING",
        ).update({"status": "CANCELLED"}, synchronize_session=False)

        debounce_min = max(0, int(getattr(account, "ai_debounce_min_seconds", 30) or 0))
        debounce_max = max(debounce_min, int(getattr(account, "ai_debounce_max_seconds", 120) or debounce_min))
        debounce_seconds = (
            random.randint(debounce_min, debounce_max)
            if debounce_max > debounce_min
            else debounce_min
        )

        ai_job = SmsAiJob(
            tenant_id=account.tenant_id,
            conversation_id=conversation.id,
            customer_turn_ref=turn_ref,
            job_type="ai_reply",
            source_message_id=inbound_message.id,
            status="PENDING",
            created_at=now_utc,
            run_at=now_utc + timedelta(seconds=debounce_seconds),
        )
        db.add(ai_job)
        ai_job_enqueued = True

    db.commit()
    
    return {
        "status": "success",
        "duplicate": False,
        "conversation_id": conversation.id,
        "autoresponder_sent": autoresponder_sent,
        "autoresponder_scheduled": autoresponder_scheduled,
        "ai_job_enqueued": ai_job_enqueued
    }
