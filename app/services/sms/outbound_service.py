import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional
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


OUTGOING_URL_RE = re.compile(
    r"(?:https?://)?(?:www\.)?[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z]{2,})+(?:/[^\s<>\"']*)?",
    re.IGNORECASE,
)
URL_TRAILING_PUNCTUATION_RE = re.compile(
    r"((?:https?://|www\.)[^\s<>\"']+?)[.,;:!?]+(?=\s|$)",
    re.IGNORECASE,
)

INTERNAL_INSTRUCTION_REPLY_PATTERNS = (
    r"\bdo not reveal\b",
    r"\bsystem prompt\b",
    r"\binternal instruction",
    r"\bunder platform rules\b",
    r"\bas an ai\b",
    r"\blanguage model\b",
    r"\btier \d+\b",
    r"\btool_calls?\b",
    r"\bpropose_booking\b",
    r"\bcheck_availability\b",
)

UNSAFE_HOLDING_REPLY_PATTERNS = (
    r"^(?:just a moment|one moment|hang on|hold on|let me check|checking now|i(?:'ll| will) check and get back to you)[\s.!]*$",
)


def strip_url_scheme_for_message(url: str) -> str:
    return re.sub(r"^https?://", "", url, flags=re.IGNORECASE)


def sanitize_outgoing_urls(text: Optional[str]) -> Optional[str]:
    """Apply final SMS typography and URL safety rules (strip https:// scheme, fix em-dashes, trim trailing punct)."""
    if not text:
        return text
    cleaned = re.sub(r"\s*—\s*", ", ", text).replace("–", "-")
    cleaned = URL_TRAILING_PUNCTUATION_RE.sub(r"\1", cleaned)
    return OUTGOING_URL_RE.sub(lambda m: strip_url_scheme_for_message(m.group(0)), cleaned)


def _normalise_url_for_comparison(url: str) -> str:
    cleaned = URL_TRAILING_PUNCTUATION_RE.sub(r"\1", url).strip()
    cleaned = re.sub(r"^https?://", "", cleaned, flags=re.IGNORECASE)
    return cleaned.rstrip("/").lower()


def _coerce_utc_datetime(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)
    return None


def customer_explicitly_requests_link(message: str) -> bool:
    """Allow repeating a link when the customer asks for it or asks who is texting."""
    normalised = str(message or "").lower().replace("’", "'")
    return bool(
        re.search(
            r"\b(?:send|share|give|need|want|where(?:'s| is)|what(?:'s| is)).{0,40}\b(?:link|url|website|web\s*site|page|bio|profile)\b"
            r"|\b(?:link|url|website|web\s*site|page|bio|profile).{0,40}\b(?:again|please)\b"
            r"|\b(?:who(?:'s| is)\s+this|can'?t\s+remember)\b",
            normalised,
        )
    )


def customer_explicitly_requests_payment_details(message: str) -> bool:
    return bool(
        re.search(
            r"\b(?:cash|deposit|payment|payid|bank\s*transfer|card|how\s+(?:do|can)\s+i\s+pay|payment\s+method)\b",
            str(message or ""),
            re.IGNORECASE,
        )
    )


def suppress_unrequested_payment_details(reply: str, customer_message: str) -> str:
    """Do not volunteer payment method or deposit terms unless the customer asked."""
    if customer_explicitly_requests_payment_details(customer_message):
        return reply
    cleaned = re.sub(
        r"\s*,?\s*cash(?:\s+on\s+arrival)?(?:\s+only)?\s+and\s+no\s+deposit\b",
        "",
        reply,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(
        r"\s*,?\s*(?:cash(?:\s+on\s+arrival)?(?:\s+only)?|no\s+deposit)\b",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r",\s*,", ",", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    return cleaned.strip(" ,")


def suppress_recently_sent_links(
    reply: str,
    history_messages: List[Any],
    customer_message: str,
    *,
    max_age_hours: float = 24.0,
    reference_time: Optional[datetime] = None,
) -> str:
    """Remove URLs sent within max_age_hours unless requested again or stripping leaves a dangling colon."""
    if customer_explicitly_requests_link(customer_message):
        return reply
    ref_utc = _coerce_utc_datetime(reference_time) or datetime.now(timezone.utc)
    cutoff = ref_utc - timedelta(hours=max_age_hours)
    prior_urls = set()
    for msg in history_messages[-100:]:
        direction = getattr(msg, "direction", None)
        status_val = getattr(msg, "status", None)
        if direction == "outbound" and status_val not in {"failed", "discarded", "cancelled"}:
            raw_ts = (
                getattr(msg, "occurred_at", None)
                or getattr(msg, "created_at", None)
                or getattr(msg, "at", None)
            )
            msg_ts = _coerce_utc_datetime(raw_ts)
            if msg_ts is not None and msg_ts < cutoff:
                continue
            body_text = str(getattr(msg, "body", "") or "")
            for url in OUTGOING_URL_RE.findall(body_text):
                prior_urls.add(_normalise_url_for_comparison(url))
    if not prior_urls:
        return reply
    repeated_urls = {
        url for url in OUTGOING_URL_RE.findall(reply)
        if _normalise_url_for_comparison(url) in prior_urls
    }
    for url in repeated_urls:
        candidate = reply.replace(url, "")
        candidate = re.sub(r"[ \t]+\n", "\n", candidate)
        candidate = re.sub(r"\n{3,}", "\n\n", candidate)
        if re.search(r":\s*$", candidate.strip()):
            continue
        reply = candidate
    reply = re.sub(r"[ \t]+\n", "\n", reply)
    reply = re.sub(r"\n{3,}", "\n\n", reply)
    return reply.strip()


def contains_verbatim_internal_instruction(reply: str, internal_instructions: str) -> bool:
    """Detect a model copying a complete internal instruction line into its reply."""
    if not internal_instructions:
        return False
    normalized_reply = " ".join((reply or "").casefold().replace("’", "'").split())
    for raw_line in internal_instructions.splitlines():
        normalized_line = " ".join(
            raw_line.lstrip(" -*\t").casefold().replace("’", "'").split()
        )
        instruction_words = normalized_line.split()
        if len(instruction_words) >= 6 and normalized_line in normalized_reply:
            return True
        if len(instruction_words) >= 10 and any(
            " ".join(instruction_words[idx : idx + 10]) in normalized_reply
            for idx in range(len(instruction_words) - 9)
        ):
            return True
    return False


def unsafe_ai_reply_reason(
    reply: str,
    *,
    requested_booking_confirmed: bool = False,
    internal_instructions: str = "",
) -> Optional[str]:
    """Reject low-information, leaked-instruction, or contradictory AI replies before queuing."""
    normalized = " ".join((reply or "").casefold().replace("’", "'").split())
    if not normalized:
        return "empty-reply"
    if (
        any(re.search(pattern, normalized) for pattern in INTERNAL_INSTRUCTION_REPLY_PATTERNS)
        or contains_verbatim_internal_instruction(reply, internal_instructions)
    ):
        return "internal-instruction-leak"
    if any(re.search(pattern, normalized) for pattern in UNSAFE_HOLDING_REPLY_PATTERNS):
        return "generic-holding-reply"
    if requested_booking_confirmed and re.search(
        r"\b(?:no longer available|been taken|isn't available|not available)\b",
        normalized,
    ):
        return "contradicts-customer-booking"
    return None


def normalized_reply_fingerprint(text: str) -> str:
    """Normalize harmless formatting differences for same-turn reply deduplication."""
    return re.sub(r"\W+", " ", (text or "").casefold()).strip()


def identical_ai_reply_exists_for_customer_turn(
    db: Session,
    conversation_id: int,
    received_at: datetime,
    reply: str,
) -> bool:
    """Return True when an identical AI reply already exists for the active customer turn."""
    fingerprint = normalized_reply_fingerprint(reply)
    if not fingerprint:
        return False
    prior_replies = (
        db.query(SmsMessage.body)
        .filter(
            SmsMessage.conversation_id == conversation_id,
            SmsMessage.author_type == "ai",
            SmsMessage.status.notin_(("failed", "discarded", "cancelled")),
            SmsMessage.occurred_at >= received_at,
        )
        .all()
    )
    return any(normalized_reply_fingerprint(row.body) == fingerprint for row in prior_replies)


def is_outbound_body_safe(body: str) -> bool:
    normalized = (body or "").strip().lower()
    return bool(normalized) and not any(term in normalized for term in OUTBOUND_SAFETY_BLOCKLIST)


ANTI_BANTER_BOOKING_INTENT_RE = re.compile(
    r"\b(?:book|booking|appointment|appt|slot|available|availability|tomorrow|today|tonight|"
    r"monday|tuesday|wednesday|thursday|friday|saturday|sunday|reschedule|cancel|cancellation|"
    r"price|pricing|rate|rates|cost|service|services|address|suburb|location|in-?call|out-?call|"
    r"duration|hour|hours|mins|minutes|time|times|schedule|confirm|confirmed|deposit)\b"
    r"|\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b",
    re.IGNORECASE,
)

ANTI_BANTER_WINDUP_REPLY = (
    "I'd love to help get you booked in, but I need to keep things focused on appointments. "
    "Let me know what day, time, and service you'd like to book whenever you're ready!"
)


def _extract_customer_turn_text(item: Any) -> Optional[str]:
    """Normalize SMS (direction/body) and BootCamp (role/text) messages to customer text or None."""
    if isinstance(item, dict):
        direction = str(item.get("direction") or "").strip().lower()
        role = str(item.get("role") or "").strip().lower()
        is_customer = direction == "inbound" or role in ("persona", "user", "customer")
        if not is_customer:
            return None
        text = item.get("body")
        if text is None:
            text = item.get("text")
        if text is None:
            text = item.get("content")
        return str(text or "").strip()

    direction = str(getattr(item, "direction", "") or "").strip().lower()
    role = str(getattr(item, "role", "") or "").strip().lower()
    is_customer = direction == "inbound" or role in ("persona", "user", "customer")
    if not is_customer:
        return None
    text = getattr(item, "body", None)
    if text is None:
        text = getattr(item, "text", None)
    if text is None:
        text = getattr(item, "content", None)
    return str(text or "").strip()


def evaluate_anti_banter_windup(
    messages: List[Any],
    latest_customer_text: str,
    *,
    threshold_turns: int = 5,
    has_active_booking_context: bool = False,
) -> Optional[str]:
    """Deterministic 5-turn anti-banter wind-up guardrail shared by live SMS and BootCamp.

    Returns a polite, firm wind-up reply when the customer has sent >= ``threshold_turns``
    consecutive messages without any booking/scheduling intent (and no active booking context).
    """
    if has_active_booking_context:
        return None
    latest = str(latest_customer_text or "").strip()
    if latest and ANTI_BANTER_BOOKING_INTENT_RE.search(latest):
        return None

    customer_texts: List[str] = []
    for item in messages or []:
        extracted = _extract_customer_turn_text(item)
        if extracted is not None and extracted != "":
            customer_texts.append(extracted)

    if latest and (not customer_texts or customer_texts[-1] != latest):
        customer_texts.append(latest)

    consecutive = 0
    for txt in reversed(customer_texts):
        if ANTI_BANTER_BOOKING_INTENT_RE.search(txt):
            break
        consecutive += 1

    if consecutive >= max(1, int(threshold_turns)):
        return ANTI_BANTER_WINDUP_REPLY
    return None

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
    ai_metadata: Optional[dict[str, Any]] = None,
    commit_metering: bool = True,
    correlation_id: Optional[str] = None,
    intent_type: Optional[str] = None,
    expected_booking_id: Optional[int] = None,
    expected_booking_version: Optional[int] = None,
    expected_booking_status: Optional[str] = None,
    expected_booking_start_at: Optional[datetime] = None,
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

    # Lock before idempotency reads so simultaneous enqueues see the first result.
    if status == "queued":
        if db.get_bind().dialect.name == "postgresql":
            # Guarded replies already own this conversation row. Ordinary
            # sends must take it before the tenant quota lock too. The later
            # activity-only update does not run the per-client eligibility trigger.
            current = db.query(SmsConversation.is_blocked).filter(
                SmsConversation.id == conversation.id,
                SmsConversation.tenant_id == conversation.tenant_id,
                SmsConversation.provider_id == conversation.provider_id,
                SmsConversation.sms_account_id == account.id,
                SmsConversation.deleted_at.is_(None),
            ).with_for_update(key_share=True).one_or_none()
            if current is None or current.is_blocked:
                raise ValueError("Outbound delivery is disabled for this conversation.")
        from .quota_reservations import lock_sms_quota
        lock_sms_quota(db, conversation.tenant_id)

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
    # Allow empty caption when MMS attachments are present; still check blocklist if body is non-empty.
    has_attachments = isinstance(ai_metadata, dict) and bool(ai_metadata.get("attachments"))
    body_text = body or ""
    if has_attachments and not body_text.strip():
        body_is_safe = True
    else:
        body_is_safe = is_outbound_body_safe(body_text)

    if not body_is_safe:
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

    merged_metadata = dict(ai_metadata) if isinstance(ai_metadata, dict) else {}
    if allow_opted_out_confirmation:
        merged_metadata["opt_out_confirmation"] = True

    if status == "queued":
        from .quota_reservations import require_sms_capacity
        require_sms_capacity(db, conversation.tenant_id)

    from ...core.clock import tenant_now

    effective_tid = account.tenant_id if account else conversation.tenant_id
    now_utc = tenant_now(effective_tid, db)
    # 4. Create SmsMessage record
    message = SmsMessage(
        tenant_id=effective_tid,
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
        ai_metadata=merged_metadata if merged_metadata else None,
        occurred_at=now_utc,
        received_at=now_utc,
    )
    db.add(message)
    db.flush()  # populate message.id

    # 4. If queued, create SmsOutboundJob record and record metered usage
    if status == "queued":
        job = SmsOutboundJob(
            tenant_id=effective_tid,
            message_id=message.id,
            sms_account_id=account.id if account else None,
            status="PENDING",
            retry_count=0,
            correlation_id=correlation_id,
            intent_type=intent_type,
            expected_booking_id=expected_booking_id,
            expected_booking_version=expected_booking_version,
            expected_booking_status=expected_booking_status,
            expected_booking_start_at=expected_booking_start_at,
            created_at=now_utc,
        )
        db.add(job)

        # Capacity is reserved with the message/job; only provider acceptance
        # makes this reservation eligible for billing dispatch.
        from .quota_reservations import queued_key, reserve_sms_usage
        reserve_sms_usage(
            db, message.tenant_id, queued_key(message.tenant_id, message.id), "queued",
            occurred_at=message.occurred_at,
        )

    # Update conversation's last activity
    conversation.last_activity_at = now_utc
    db.flush()
    if status == "queued" and commit_metering:
        db.commit()
    
    return message
