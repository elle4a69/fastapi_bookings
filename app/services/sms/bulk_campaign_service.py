"""Native Rate-Limited, Time-Windowed Bulk SMS Campaigns + Per-Account Opt-Out Service."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import logging
import random
import re
from typing import Any, Dict, List, Optional, Tuple
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from ...models.bulk_sms import BulkSmsCampaign, BulkSmsRecipient, SmsOptOut
from ...models.client import Client
from ...models.sms_account import SmsAccount
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.sms_outbox import SmsAiJob, SmsConversationEvent
from ...schemas.bulk_sms import (
    BulkSmsCampaignCreate,
    parse_hhmm_minutes,
    validate_hhmm,
    validate_iana_timezone,
)
from ..platform_billing.entitlement_guard import (
    EntitlementRequiredError,
    QuotaExceededError,
)
from .outbound_service import enqueue_outbound_message_transactional
from .transports import get_transport_adapter
from .transports.base import OutboundSmsCommand, normalize_sms_destination

logger = logging.getLogger(__name__)

# Full-message normalized match ONLY. NEVER include bare "CANCEL" (booking false positive).
STOP_KEYWORDS = frozenset(
    {
        "STOP",
        "STOPALL",
        "STOP ALL",
        "UNSUBSCRIBE",
        "QUIT",
        "END",
        "OPTOUT",
        "OPT OUT",
    }
)

# Only triggers when an active SmsOptOut(opted_out=True) row already exists for
# (tenant_id, sms_account_id, customer_address); otherwise falls through normally.
UNSTOP_KEYWORDS = frozenset({"START", "UNSTOP", "YES"})

OPT_OUT_FOOTER = "Reply STOP to opt out."

_PUNCT_EDGE_RE = re.compile(r"^[\s.!?,]+|[\s.!?,]+$")
_MULTI_SPACE_RE = re.compile(r"\s+")
_APOSTROPHE_TRANS = str.maketrans({"\u2019": "'", "\u2018": "'", "`": "'"})
_OPT_OUT_PHRASE_RE = re.compile(
    r"\b(?:"
    r"stop\s+(?:texting|messaging|sms|contacting|sending)(?:\s+me)?"
    r"|(?:don'?t|do\s+not|never)\s+(?:text|message|sms|contact)(?:\s+me)?"
    r"|no\s+more\s+(?:messages?|texts?|sms)"
    r"|unsubscribe(?:\s+me)?"
    r"|opt[\s-]*(?:me\s+)?out"
    r"|take\s+me\s+off(?:\s+(?:your|the|this)\s+list)?"
    r"|(?:remove|delete)\s+(?:me|my\s+number)"
    r"|leave\s+me\s+alone"
    r"|do\s+not\s+disturb"
    r"|do\s+not\s+call\s+list"
    r"|put\s+me\s+on\s+(?:the\s+)?dnc"
    r"|dnc\s+list"
    r")\b",
    re.IGNORECASE,
)


def is_bulk_sms_opt_out_message(text: Optional[str]) -> bool:
    """Return True if an inbound SMS body contains an explicit opt-out phrase.

    Never matches bare 'cancel' (which is used for booking cancellations).
    """
    if not text:
        return False
    cleaned = _MULTI_SPACE_RE.sub(" ", str(text).translate(_APOSTROPHE_TRANS)).strip()
    if not cleaned:
        return False
    return _OPT_OUT_PHRASE_RE.search(cleaned) is not None


def _compute_jittered_interval_seconds(rate_per_minute: int) -> float:
    """Compute per-message pacing interval with randomized +/-3s jitter."""
    base = 60.0 / max(1, int(rate_per_minute))
    max_jitter = min(3.0, base * 0.45)
    return max(1.0, base + random.uniform(-max_jitter, max_jitter))


class BulkSmsNotFoundError(Exception):
    """Raised when a requested campaign, account, or opt-out record is not found."""


class BulkSmsConflictError(Exception):
    """Raised when a campaign state transition or precondition is invalid (HTTP 409)."""


class BulkSmsValidationError(Exception):
    """Raised when input validation fails at the service boundary (HTTP 422)."""


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_keyword(body: str) -> str:
    """Normalize an inbound SMS body for full-message STOP/UNSTOP keyword matching.

    Strips leading/trailing whitespace and punctuation (.!?,) and collapses
    internal whitespace to a single space, uppercased.
    """
    if not body:
        return ""
    stripped = _PUNCT_EDGE_RE.sub("", body)
    collapsed = _MULTI_SPACE_RE.sub(" ", stripped)
    return collapsed.upper()


def _normalize_phone(phone: Optional[str]) -> Optional[str]:
    if not phone:
        return None
    return normalize_sms_destination(phone)


def is_phone_opted_out(
    db: Session,
    tenant_id: int,
    sms_account_id: int,
    phone_e164: str,
) -> bool:
    """Return True if phone_e164 has an active opt-out for (tenant_id, sms_account_id)."""
    normalized = _normalize_phone(phone_e164) or (phone_e164 or "").strip()
    if not normalized:
        return False
    row = (
        db.query(SmsOptOut.id)
        .filter(
            SmsOptOut.tenant_id == tenant_id,
            SmsOptOut.sms_account_id == sms_account_id,
            SmsOptOut.phone_e164 == normalized,
            SmsOptOut.opted_out.is_(True),
        )
        .first()
    )
    return row is not None


def _is_recipient_blocked_or_opted_out(
    db: Session,
    tenant_id: int,
    sms_account_id: int,
    phone_e164: str,
    client: Optional[Client] = None,
) -> bool:
    """Check per-account opt-out, Client consent flags, and blocked conversation state."""
    if is_phone_opted_out(db, tenant_id, sms_account_id, phone_e164):
        return True
    if client is not None and (
        bool(getattr(client, "opted_out", False))
        or not bool(getattr(client, "sms_consent", True))
    ):
        return True
    blocked_conv = (
        db.query(SmsConversation.id)
        .filter(
            SmsConversation.tenant_id == tenant_id,
            SmsConversation.sms_account_id == sms_account_id,
            SmsConversation.customer_address == phone_e164,
            SmsConversation.is_blocked.is_(True),
        )
        .first()
    )
    return blocked_conv is not None


def _mark_pending_campaign_recipients_opted_out(
    db: Session,
    tenant_id: int,
    sms_account_id: int,
    phone_e164: str,
    now: datetime,
) -> int:
    """Mark all pending campaign recipients for this account+phone as skipped_opt_out."""
    active_campaign_ids = [
        cid
        for (cid,) in (
            db.query(BulkSmsCampaign.id)
            .filter(
                BulkSmsCampaign.tenant_id == tenant_id,
                BulkSmsCampaign.sms_account_id == sms_account_id,
                BulkSmsCampaign.status.in_(["draft", "scheduled", "running", "paused"]),
            )
            .all()
        )
    ]
    if not active_campaign_ids:
        return 0

    pending_recipients = (
        db.query(BulkSmsRecipient)
        .filter(
            BulkSmsRecipient.tenant_id == tenant_id,
            BulkSmsRecipient.campaign_id.in_(active_campaign_ids),
            BulkSmsRecipient.phone_e164 == phone_e164,
            BulkSmsRecipient.status == "pending",
        )
        .all()
    )
    if not pending_recipients:
        return 0

    affected_campaign_ids = set()
    for rcpt in pending_recipients:
        rcpt.status = "skipped_opt_out"
        rcpt.error_code = "OPTED_OUT"
        rcpt.updated_at = now
        affected_campaign_ids.add(rcpt.campaign_id)

    db.flush()
    for cid in affected_campaign_ids:
        _recalculate_campaign_counters(db, cid)
        camp = db.query(BulkSmsCampaign).filter(BulkSmsCampaign.id == cid).first()
        if camp is not None and camp.status == "running":
            remaining = (
                db.query(BulkSmsRecipient.id)
                .filter(
                    BulkSmsRecipient.campaign_id == cid,
                    BulkSmsRecipient.status.in_(["pending", "sending"]),
                )
                .count()
            )
            if remaining == 0:
                camp.status = "completed"
                camp.completed_at = now
                camp.next_send_at = None
                camp.updated_at = now
    return len(pending_recipients)


def handle_inbound_opt_out_keyword(
    db: Session,
    tenant_id: int,
    account: SmsAccount,
    conversation: SmsConversation,
    inbound_body: str,
) -> Optional[Dict[str, Any]]:
    """Intercept exact-match STOP / UNSTOP keywords on inbound SMS.

    - STOP_KEYWORDS always opt the sender out for this specific SmsAccount, cancel
      pending AI jobs, skip pending campaign recipients, and enqueue one statutory
      confirmation reply with ``allow_opted_out_confirmation=True``.
    - UNSTOP_KEYWORDS trigger ONLY when an active ``sms_opt_outs(opted_out=True)``
      row already exists for ``(tenant_id, account.id, phone)``; otherwise return
      ``None`` so normal booking/AI flows proceed uninterrupted.
    """
    keyword = _normalize_keyword(inbound_body)
    if not keyword:
        return None

    phone = _normalize_phone(conversation.customer_address) or (
        conversation.customer_address or ""
    ).strip()
    if not phone:
        return None

    now = datetime.now(timezone.utc)

    is_exact_stop = keyword in STOP_KEYWORDS
    is_phrase_stop = (not is_exact_stop) and is_bulk_sms_opt_out_message(inbound_body)
    if is_exact_stop or is_phrase_stop:
        recorded_keyword = keyword if is_exact_stop else "PHRASE_OPT_OUT"
        existing = (
            db.query(SmsOptOut)
            .filter(
                SmsOptOut.tenant_id == tenant_id,
                SmsOptOut.sms_account_id == account.id,
                SmsOptOut.phone_e164 == phone,
            )
            .first()
        )
        if existing:
            existing.opted_out = True
            existing.source = "inbound_stop"
            existing.last_keyword = recorded_keyword
            existing.opted_out_at = now
            existing.updated_at = now
        else:
            db.add(
                SmsOptOut(
                    tenant_id=tenant_id,
                    sms_account_id=account.id,
                    phone_e164=phone,
                    opted_out=True,
                    source="inbound_stop",
                    last_keyword=recorded_keyword,
                    opted_out_at=now,
                    created_at=now,
                    updated_at=now,
                )
            )
        db.flush()

        # Skip pending bulk campaign recipients for this account + phone (STOP = bulk SMS only)
        skipped = _mark_pending_campaign_recipients_opted_out(
            db, tenant_id, account.id, phone, now
        )

        db.add(
            SmsConversationEvent(
                conversation_id=conversation.id,
                type="sms_opt_out",
                meta={
                    "keyword": recorded_keyword,
                    "skipped_campaign_recipients": skipped,
                    "scope": "bulk_only",
                },
            )
        )

        # Enqueue 1 statutory confirmation reply
        confirmation_body = "You've been opted out of bulk messages."
        enqueue_outbound_message_transactional(
            db=db,
            account=account,
            conversation=conversation,
            body=confirmation_body,
            author_type="system",
            allow_opted_out_confirmation=True,
        )
        db.flush()

        return {
            "action": "stop",
            "keyword": recorded_keyword,
            "phone_e164": phone,
            "skipped_campaign_recipients": skipped,
        }

    if keyword in UNSTOP_KEYWORDS:
        existing = (
            db.query(SmsOptOut)
            .filter(
                SmsOptOut.tenant_id == tenant_id,
                SmsOptOut.sms_account_id == account.id,
                SmsOptOut.phone_e164 == phone,
                SmsOptOut.opted_out.is_(True),
            )
            .first()
        )
        if not existing:
            # No active opt-out row -> do NOT intercept; let booking/AI handle "YES" / "START"
            return None

        existing.opted_out = False
        existing.source = "inbound_unstop"
        existing.last_keyword = keyword
        existing.opted_in_at = now
        existing.updated_at = now
        db.flush()

        db.add(
            SmsConversationEvent(
                conversation_id=conversation.id,
                type="sms_opt_in",
                meta={"keyword": keyword},
            )
        )

        confirmation_body = (
            f"You have been resubscribed to {account.display_name}. "
            "Reply STOP to unsubscribe."
        )
        enqueue_outbound_message_transactional(
            db=db,
            account=account,
            conversation=conversation,
            body=confirmation_body,
            author_type="system",
        )
        db.flush()

        return {
            "action": "unstop",
            "keyword": keyword,
            "phone_e164": phone,
        }

    return None


def _recalculate_campaign_counters(db: Session, campaign_id: int) -> None:
    campaign = (
        db.query(BulkSmsCampaign).filter(BulkSmsCampaign.id == campaign_id).first()
    )
    if not campaign:
        return
    rows = (
        db.query(BulkSmsRecipient.status, func.count(BulkSmsRecipient.id))
        .filter(BulkSmsRecipient.campaign_id == campaign_id)
        .group_by(BulkSmsRecipient.status)
        .all()
    )
    counts = {status_key: int(cnt) for status_key, cnt in rows}
    campaign.total_recipients = sum(counts.values())
    campaign.sent_count = counts.get("sent", 0)
    campaign.failed_count = counts.get("failed", 0)
    campaign.skipped_opt_out_count = counts.get("skipped_opt_out", 0)
    campaign.updated_at = datetime.now(timezone.utc)


def _render_campaign_body(
    template: str,
    recipient_name: Optional[str],
    include_opt_out_footer: bool,
) -> str:
    # Campaigns do not identify a specific booking; use a neutral greeting.
    safe_name = "there"
    rendered = template.replace("{name}", safe_name).strip()
    if include_opt_out_footer and "stop" not in rendered.lower():
        rendered = f"{rendered}\n{OPT_OUT_FOOTER}"
    return rendered


def create_campaign(
    db: Session,
    tenant_id: int,
    created_by_id: Optional[int],
    payload: BulkSmsCampaignCreate,
) -> BulkSmsCampaign:
    """Create a tenant-scoped bulk SMS campaign and pre-screen opted-out recipients."""
    account = (
        db.query(SmsAccount)
        .filter(
            SmsAccount.id == payload.sms_account_id,
            SmsAccount.tenant_id == tenant_id,
        )
        .first()
    )
    if not account:
        raise BulkSmsNotFoundError("SMS account not found for this tenant.")

    # Fail-closed validation of timezone & send window
    try:
        tz_name = validate_iana_timezone(payload.timezone)
        start_str = validate_hhmm(payload.send_window_start)
        end_str = validate_hhmm(payload.send_window_end)
        if parse_hhmm_minutes(start_str) >= parse_hhmm_minutes(end_str):
            raise ValueError("send_window_start must be earlier than send_window_end.")
    except ValueError as exc:
        raise BulkSmsValidationError(str(exc)) from exc

    # Gather recipients deduplicated by normalized phone_e164
    deduped: Dict[str, Tuple[Optional[Client], Optional[str]]] = {}

    if payload.client_ids:
        clients = (
            db.query(Client)
            .filter(
                Client.tenant_id == tenant_id,
                Client.id.in_(payload.client_ids),
                Client.deleted_at.is_(None),
            )
            .all()
        )
        clients_by_id = {c.id: c for c in clients}
        for cid in payload.client_ids:
            client = clients_by_id.get(cid)
            if not client or not client.phone:
                continue
            norm = _normalize_phone(client.phone)
            if not norm or norm in deduped:
                continue
            deduped[norm] = (client, None)

    for manual in payload.manual_recipients:
        norm = _normalize_phone(manual.phone)
        if not norm or norm in deduped:
            continue
        deduped[norm] = (None, None)

    if not deduped:
        raise BulkSmsValidationError(
            "No valid recipient phone numbers were provided for this campaign."
        )

    now = datetime.now(timezone.utc)
    scheduled_at = _as_utc(payload.scheduled_at)
    initial_status = "scheduled" if scheduled_at is not None else "draft"

    campaign = BulkSmsCampaign(
        tenant_id=tenant_id,
        sms_account_id=account.id,
        created_by_id=created_by_id,
        name=payload.name,
        body_template=payload.body_template,
        include_opt_out_footer=payload.include_opt_out_footer,
        hide_from_thread=payload.hide_from_thread,
        status=initial_status,
        timezone=tz_name,
        send_window_start=start_str,
        send_window_end=end_str,
        rate_per_minute=payload.rate_per_minute,
        scheduled_at=scheduled_at,
        next_send_at=scheduled_at,
        total_recipients=len(deduped),
        sent_count=0,
        failed_count=0,
        skipped_opt_out_count=0,
        created_at=now,
        updated_at=now,
    )
    db.add(campaign)
    db.flush()

    skipped_count = 0
    for pos, (phone_e164, (client, recipient_name)) in enumerate(deduped.items()):
        rendered_body = _render_campaign_body(
            payload.body_template,
            recipient_name,
            payload.include_opt_out_footer,
        )
        opted_out = _is_recipient_blocked_or_opted_out(
            db, tenant_id, account.id, phone_e164, client=client
        )
        if opted_out:
            rcpt_status = "skipped_opt_out"
            rcpt_error = "OPTED_OUT"
            skipped_count += 1
        else:
            rcpt_status = "pending"
            rcpt_error = None

        db.add(
            BulkSmsRecipient(
                tenant_id=tenant_id,
                campaign_id=campaign.id,
                client_id=client.id if client else None,
                phone_e164=phone_e164,
                recipient_name=recipient_name,
                rendered_body=rendered_body,
                position=pos,
                status=rcpt_status,
                error_code=rcpt_error,
                attempt_count=0,
                created_at=now,
                updated_at=now,
            )
        )

    campaign.skipped_opt_out_count = skipped_count
    db.commit()
    db.refresh(campaign)
    return campaign


def list_campaigns(
    db: Session,
    tenant_id: int,
    status_filter: Optional[str] = None,
    sms_account_id: Optional[int] = None,
) -> List[BulkSmsCampaign]:
    query = db.query(BulkSmsCampaign).filter(BulkSmsCampaign.tenant_id == tenant_id)
    if status_filter:
        query = query.filter(BulkSmsCampaign.status == status_filter)
    if sms_account_id is not None:
        query = query.filter(BulkSmsCampaign.sms_account_id == sms_account_id)
    return query.order_by(BulkSmsCampaign.id.desc()).all()


def get_campaign(
    db: Session,
    tenant_id: int,
    campaign_id: int,
) -> BulkSmsCampaign:
    campaign = (
        db.query(BulkSmsCampaign)
        .filter(
            BulkSmsCampaign.id == campaign_id,
            BulkSmsCampaign.tenant_id == tenant_id,
        )
        .first()
    )
    if not campaign:
        raise BulkSmsNotFoundError("Bulk SMS campaign not found.")
    return campaign


def start_campaign(
    db: Session,
    tenant_id: int,
    campaign_id: int,
) -> BulkSmsCampaign:
    campaign = get_campaign(db, tenant_id, campaign_id)
    if campaign.status not in {"draft", "scheduled", "paused"}:
        raise BulkSmsConflictError(
            f"Cannot start campaign in status '{campaign.status}'."
        )

    account = (
        db.query(SmsAccount)
        .filter(
            SmsAccount.id == campaign.sms_account_id,
            SmsAccount.tenant_id == tenant_id,
        )
        .first()
    )
    if not account or not account.is_enabled:
        raise BulkSmsConflictError(
            "Cannot start campaign: assigned SMS account is disabled or missing."
        )

    now = datetime.now(timezone.utc)
    campaign.status = "running"
    if campaign.started_at is None:
        campaign.started_at = now
    campaign.paused_at = None
    campaign.pause_reason = None
    campaign.next_send_at = None
    campaign.updated_at = now
    db.commit()
    db.refresh(campaign)
    return campaign


def pause_campaign(
    db: Session,
    tenant_id: int,
    campaign_id: int,
    reason: Optional[str] = None,
) -> BulkSmsCampaign:
    campaign = get_campaign(db, tenant_id, campaign_id)
    if campaign.status not in {"running", "scheduled"}:
        raise BulkSmsConflictError(
            f"Cannot pause campaign in status '{campaign.status}'."
        )
    now = datetime.now(timezone.utc)
    campaign.status = "paused"
    campaign.paused_at = now
    campaign.pause_reason = reason or "MANUAL_PAUSE"
    campaign.updated_at = now
    db.commit()
    db.refresh(campaign)
    return campaign


def cancel_campaign(
    db: Session,
    tenant_id: int,
    campaign_id: int,
) -> BulkSmsCampaign:
    campaign = get_campaign(db, tenant_id, campaign_id)
    if campaign.status not in {"draft", "scheduled", "running", "paused"}:
        raise BulkSmsConflictError(
            f"Cannot cancel campaign in status '{campaign.status}'."
        )
    now = datetime.now(timezone.utc)
    campaign.status = "cancelled"
    campaign.cancelled_at = now
    campaign.updated_at = now

    db.query(BulkSmsRecipient).filter(
        BulkSmsRecipient.campaign_id == campaign.id,
        BulkSmsRecipient.status == "pending",
    ).update(
        {"status": "cancelled", "updated_at": now},
        synchronize_session=False,
    )
    db.commit()
    db.refresh(campaign)
    return campaign


def retry_failed_campaign(
    db: Session,
    tenant_id: int,
    campaign_id: int,
) -> BulkSmsCampaign:
    campaign = get_campaign(db, tenant_id, campaign_id)
    if campaign.status not in {"completed", "paused", "failed"}:
        raise BulkSmsConflictError(
            f"Cannot retry failed recipients while campaign is '{campaign.status}'."
        )
    from .quota_reservations import UNCONFIRMED
    retryable_recipients = db.query(BulkSmsRecipient).filter(
        BulkSmsRecipient.campaign_id == campaign.id,
        BulkSmsRecipient.status == "failed",
        or_(BulkSmsRecipient.error_code.is_(None),
            BulkSmsRecipient.error_code.notin_(("INTERRUPTED_SEND", UNCONFIRMED))),
    )
    failed_count = retryable_recipients.count()
    if failed_count == 0:
        raise BulkSmsConflictError("Campaign has no failed recipients to retry.")

    account = (
        db.query(SmsAccount)
        .filter(
            SmsAccount.id == campaign.sms_account_id,
            SmsAccount.tenant_id == tenant_id,
        )
        .first()
    )
    if not account or not account.is_enabled:
        raise BulkSmsConflictError(
            "Cannot retry campaign: assigned SMS account is disabled or missing."
        )

    now = datetime.now(timezone.utc)
    retryable_recipients.update(
        {
            "status": "pending",
            "error_code": None,
            "lease_token": None,
            "lease_expires_at": None,
            "updated_at": now,
        },
        synchronize_session=False,
    )
    campaign.status = "running"
    campaign.completed_at = None
    campaign.paused_at = None
    campaign.pause_reason = None
    campaign.next_send_at = None
    campaign.updated_at = now
    db.flush()
    _recalculate_campaign_counters(db, campaign.id)
    db.commit()
    db.refresh(campaign)
    return campaign


def list_opt_outs(
    db: Session,
    tenant_id: int,
    sms_account_id: Optional[int] = None,
    only_active: bool = True,
) -> List[SmsOptOut]:
    query = db.query(SmsOptOut).filter(SmsOptOut.tenant_id == tenant_id)
    if sms_account_id is not None:
        query = query.filter(SmsOptOut.sms_account_id == sms_account_id)
    if only_active:
        query = query.filter(SmsOptOut.opted_out.is_(True))
    return query.order_by(SmsOptOut.updated_at.desc(), SmsOptOut.id.desc()).all()


def create_manual_opt_out(
    db: Session,
    tenant_id: int,
    sms_account_id: int,
    phone: str,
) -> SmsOptOut:
    account = (
        db.query(SmsAccount)
        .filter(
            SmsAccount.id == sms_account_id,
            SmsAccount.tenant_id == tenant_id,
        )
        .first()
    )
    if not account:
        raise BulkSmsNotFoundError("SMS account not found for this tenant.")

    norm_phone = _normalize_phone(phone)
    if not norm_phone:
        raise BulkSmsValidationError("Phone number must be a valid E.164 phone number.")

    now = datetime.now(timezone.utc)
    existing = (
        db.query(SmsOptOut)
        .filter(
            SmsOptOut.tenant_id == tenant_id,
            SmsOptOut.sms_account_id == account.id,
            SmsOptOut.phone_e164 == norm_phone,
        )
        .first()
    )
    if existing:
        existing.opted_out = True
        existing.source = "admin_manual"
        existing.opted_out_at = now
        existing.updated_at = now
        row = existing
    else:
        row = SmsOptOut(
            tenant_id=tenant_id,
            sms_account_id=account.id,
            phone_e164=norm_phone,
            opted_out=True,
            source="admin_manual",
            opted_out_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
    db.flush()

    _mark_pending_campaign_recipients_opted_out(
        db, tenant_id, account.id, norm_phone, now
    )
    db.commit()
    db.refresh(row)
    return row


def clear_opt_out(
    db: Session,
    tenant_id: int,
    opt_out_id: int,
) -> SmsOptOut:
    row = (
        db.query(SmsOptOut)
        .filter(
            SmsOptOut.id == opt_out_id,
            SmsOptOut.tenant_id == tenant_id,
        )
        .first()
    )
    if not row:
        raise BulkSmsNotFoundError("Opt-out record not found.")
    now = datetime.now(timezone.utc)
    row.opted_out = False
    row.source = "admin_manual"
    row.opted_in_at = now
    row.updated_at = now
    db.commit()
    db.refresh(row)
    return row


def _evaluate_send_window(
    campaign: BulkSmsCampaign,
    now_utc: datetime,
) -> Tuple[bool, Optional[str]]:
    """Evaluate campaign IANA timezone and HH:MM send window. Fails closed (never UTC fallback)."""
    try:
        tz_name = validate_iana_timezone(campaign.timezone)
        tz = ZoneInfo(tz_name)
        start_str = validate_hhmm(campaign.send_window_start)
        end_str = validate_hhmm(campaign.send_window_end)
        start_mins = parse_hhmm_minutes(start_str)
        end_mins = parse_hhmm_minutes(end_str)
        if start_mins >= end_mins:
            return False, "INVALID_SEND_WINDOW"
    except (ValueError, ZoneInfoNotFoundError, KeyError):
        return False, "INVALID_TIMEZONE_OR_WINDOW"

    local_now = now_utc.astimezone(tz)
    sh, sm = divmod(start_mins, 60)
    eh, em = divmod(end_mins, 60)
    start_t = time(sh, sm)
    end_t = time(eh, em)
    local_t = local_now.time()
    in_window = start_t <= local_t < end_t
    return in_window, None


async def process_bulk_sms_campaigns(
    db: Session,
    now: Optional[datetime] = None,
    tenant_id: Optional[int] = None,
    exclude_sandbox: bool = True,
) -> Dict[str, int]:
    """Worker tick for bulk SMS campaigns.

    1. Recovers expired ``sending`` recipient leases as ``failed`` / ``INTERRUPTED_SEND``.
    2. Promotes due ``scheduled`` campaigns to ``running``.
    3. Dispatches eligible recipients directly via ``get_transport_adapter`` while
       enforcing fail-closed IANA send windows, per-minute campaign rate caps,
       account throughput limits, dispatch-time opt-out checks, and quota pauses.
    """
    from ...core.clock import tenant_now
    from ...models.tenant import Tenant
    from .quota_reservations import UNCONFIRMED, bulk_key, reserve_sms_usage, settle_sms_usage

    effective_exclude_sandbox = exclude_sandbox if tenant_id is None else False
    now_utc = _as_utc(now) or tenant_now(tenant_id, db)
    is_pg = db.get_bind().dialect.name == "postgresql"
    summary = {
        "recovered_interrupted": 0,
        "promoted_scheduled": 0,
        "dispatched": 0,
        "failed": 0,
        "skipped_opt_out": 0,
        "paused": 0,
        "completed": 0,
    }

    # 1. Crash recovery for expired 'sending' recipient leases
    stale_query = db.query(BulkSmsRecipient).filter(
        BulkSmsRecipient.status == "sending",
        BulkSmsRecipient.lease_expires_at.isnot(None),
        BulkSmsRecipient.lease_expires_at < now_utc,
    )
    if tenant_id is not None:
        stale_query = stale_query.filter(BulkSmsRecipient.tenant_id == tenant_id)
    elif effective_exclude_sandbox:
        stale_query = stale_query.join(Tenant, Tenant.id == BulkSmsRecipient.tenant_id).filter(
            Tenant.is_sandbox.is_(False)
        )
    if is_pg:
        stale_query = stale_query.with_for_update(skip_locked=True)
    stale_recipients = stale_query.all()
    if stale_recipients:
        affected_campaigns = set()
        for rcpt in stale_recipients:
            settle_sms_usage(db, rcpt.tenant_id, bulk_key(rcpt.tenant_id, rcpt.id), "unknown")
            rcpt.status = "failed"
            rcpt.error_code = "INTERRUPTED_SEND"
            rcpt.lease_token = None
            rcpt.lease_expires_at = None
            rcpt.updated_at = now_utc
            affected_campaigns.add(rcpt.campaign_id)
            summary["recovered_interrupted"] += 1
        db.flush()
        for cid in affected_campaigns:
            _recalculate_campaign_counters(db, cid)
        db.commit()

    # 2. Promote due scheduled campaigns
    due_query = db.query(BulkSmsCampaign).filter(
        BulkSmsCampaign.status == "scheduled",
        BulkSmsCampaign.scheduled_at.isnot(None),
        BulkSmsCampaign.scheduled_at <= now_utc,
    )
    if tenant_id is not None:
        due_query = due_query.filter(BulkSmsCampaign.tenant_id == tenant_id)
    elif effective_exclude_sandbox:
        due_query = due_query.join(Tenant, Tenant.id == BulkSmsCampaign.tenant_id).filter(
            Tenant.is_sandbox.is_(False)
        )
    due_campaigns = due_query.all()
    if due_campaigns:
        for camp in due_campaigns:
            camp.status = "running"
            camp.started_at = camp.started_at or now_utc
            camp.next_send_at = now_utc
            camp.updated_at = now_utc
            summary["promoted_scheduled"] += 1
        db.commit()

    # 3. Process running campaigns
    running_query = db.query(BulkSmsCampaign).filter(
        BulkSmsCampaign.status == "running"
    )
    if tenant_id is not None:
        running_query = running_query.filter(BulkSmsCampaign.tenant_id == tenant_id)
    elif effective_exclude_sandbox:
        running_query = running_query.join(Tenant, Tenant.id == BulkSmsCampaign.tenant_id).filter(
            Tenant.is_sandbox.is_(False)
        )
    running_campaigns = running_query.order_by(BulkSmsCampaign.id.asc()).all()

    window_cutoff = now_utc - timedelta(seconds=60)

    for campaign in running_campaigns:
        account = (
            db.query(SmsAccount)
            .filter(
                SmsAccount.id == campaign.sms_account_id,
                SmsAccount.tenant_id == campaign.tenant_id,
            )
            .first()
        )
        if not account or not account.is_enabled:
            campaign.status = "paused"
            campaign.paused_at = now_utc
            campaign.pause_reason = "SMS_ACCOUNT_DISABLED"
            campaign.updated_at = now_utc
            db.commit()
            summary["paused"] += 1
            continue

        # Fail-closed timezone & send-window check
        in_window, window_err = _evaluate_send_window(campaign, now_utc)
        if window_err is not None:
            campaign.status = "failed"
            campaign.pause_reason = window_err
            campaign.updated_at = now_utc
            db.commit()
            logger.error(
                "BulkSmsCampaign %s failed closed due to %s.",
                campaign.id,
                window_err,
            )
            continue

        # Check if campaign has any remaining pending/sending recipients
        remaining = (
            db.query(BulkSmsRecipient.id)
            .filter(
                BulkSmsRecipient.campaign_id == campaign.id,
                BulkSmsRecipient.status.in_(["pending", "sending"]),
            )
            .count()
        )
        if remaining == 0:
            _recalculate_campaign_counters(db, campaign.id)
            campaign.status = "completed"
            campaign.completed_at = now_utc
            campaign.updated_at = now_utc
            db.commit()
            summary["completed"] += 1
            continue

        if not in_window:
            continue

        # Jittered pacing gate checked at campaign loop entry (before candidate batch)
        if campaign.next_send_at is not None and _as_utc(campaign.next_send_at) > now_utc:
            continue

        # Compute per-minute budget: min(campaign.rate_per_minute, account.throughput_limit)
        campaign_sent_last_min = (
            db.query(BulkSmsRecipient.id)
            .filter(
                BulkSmsRecipient.campaign_id == campaign.id,
                BulkSmsRecipient.status == "sent",
                BulkSmsRecipient.sent_at.isnot(None),
                BulkSmsRecipient.sent_at >= window_cutoff,
            )
            .count()
        )
        campaign_budget = max(0, int(campaign.rate_per_minute) - campaign_sent_last_min)

        account_budget = campaign_budget
        if account.throughput_limit is not None:
            msg_sent_last_min = (
                db.query(SmsMessage.id)
                .filter(
                    SmsMessage.sms_account_id == account.id,
                    SmsMessage.direction == "outbound",
                    SmsMessage.status.in_(["sent", "delivered"]),
                    SmsMessage.occurred_at >= window_cutoff,
                )
                .count()
            )
            account_campaign_ids = [
                cid
                for (cid,) in (
                    db.query(BulkSmsCampaign.id)
                    .filter(BulkSmsCampaign.sms_account_id == account.id)
                    .all()
                )
            ]
            bulk_sent_last_min = 0
            if account_campaign_ids:
                bulk_sent_last_min = (
                    db.query(BulkSmsRecipient.id)
                    .filter(
                        BulkSmsRecipient.campaign_id.in_(account_campaign_ids),
                        BulkSmsRecipient.status == "sent",
                        BulkSmsRecipient.sent_at.isnot(None),
                        BulkSmsRecipient.sent_at >= window_cutoff,
                    )
                    .count()
                )
            total_account_last_min = msg_sent_last_min + bulk_sent_last_min
            account_budget = max(0, int(account.throughput_limit) - total_account_last_min)

        dispatch_budget = min(campaign_budget, account_budget)
        if dispatch_budget <= 0:
            continue

        # Fetch up to dispatch_budget pending recipients (plus a small buffer for opt-out skips)
        rcpt_query = (
            db.query(BulkSmsRecipient.id)
            .filter(
                BulkSmsRecipient.campaign_id == campaign.id,
                BulkSmsRecipient.status == "pending",
            )
            .order_by(BulkSmsRecipient.position.asc(), BulkSmsRecipient.id.asc())
            .limit(dispatch_budget)
        )
        candidate_ids = [row.id for row in rcpt_query.all()]

        adapter = get_transport_adapter(account.transport_type)
        paused_mid_campaign = False
        sent_in_tick = 0

        for recipient_id in candidate_ids:
            # The previous iteration committed before transport. Reclaim each
            # still-pending recipient; a previously selected row is not a lease.
            recipient_query = db.query(BulkSmsRecipient).filter_by(
                id=recipient_id, tenant_id=campaign.tenant_id, campaign_id=campaign.id,
                status="pending",
            )
            if is_pg:
                recipient_query = recipient_query.with_for_update(skip_locked=True)
            rcpt = recipient_query.populate_existing().one_or_none()
            if rcpt is None:
                continue
            # 1. Dispatch-time opt-out & consent re-check
            client = None
            if rcpt.client_id is not None:
                client = (
                    db.query(Client)
                    .filter(
                        Client.id == rcpt.client_id,
                        Client.tenant_id == campaign.tenant_id,
                    )
                    .first()
                )
            if _is_recipient_blocked_or_opted_out(
                db, campaign.tenant_id, account.id, rcpt.phone_e164, client=client
            ):
                rcpt.status = "skipped_opt_out"
                rcpt.error_code = "OPTED_OUT"
                rcpt.updated_at = now_utc
                campaign.skipped_opt_out_count += 1
                campaign.updated_at = now_utc
                db.commit()
                summary["skipped_opt_out"] += 1
                continue

            # 2. Reserve quota atomically with the carrier-attempt lease.
            reservation_key = bulk_key(campaign.tenant_id, rcpt.id)
            try:
                _, reserved = reserve_sms_usage(
                    db, campaign.tenant_id, reservation_key, "bulk", occurred_at=now_utc,
                )
                if not reserved:
                    rcpt.status = "failed"
                    rcpt.error_code = UNCONFIRMED
                    rcpt.updated_at = now_utc
                    campaign.failed_count += 1
                    db.commit()
                    summary["failed"] += 1
                    continue
            except QuotaExceededError:
                campaign.status = "paused"
                campaign.paused_at = now_utc
                campaign.pause_reason = "QUOTA_EXCEEDED"
                campaign.updated_at = now_utc
                db.commit()
                paused_mid_campaign = True
                summary["paused"] += 1
                break
            except EntitlementRequiredError:
                campaign.status = "paused"
                campaign.paused_at = now_utc
                campaign.pause_reason = "ENTITLEMENT_REQUIRED"
                campaign.updated_at = now_utc
                db.commit()
                paused_mid_campaign = True
                summary["paused"] += 1
                break

            # Pending legacy templates may contain a client-wide name. Re-render
            # them neutrally before committing the send lease; sent history stays intact.
            if "{name}" in campaign.body_template:
                rcpt.rendered_body = _render_campaign_body(
                    campaign.body_template, None, campaign.include_opt_out_footer
                )

            # 3. Commit 'sending' lease BEFORE carrier I/O (crash-safe)
            lease_token = str(uuid.uuid4())
            rcpt.status = "sending"
            rcpt.attempt_count = (rcpt.attempt_count or 0) + 1
            rcpt.lease_token = lease_token
            rcpt.lease_expires_at = now_utc + timedelta(minutes=2)
            rcpt.updated_at = now_utc
            db.commit()

            # 4. Direct transport dispatch (does not starve 1:1 outbox)
            command = OutboundSmsCommand(
                to=rcpt.phone_e164,
                body=rcpt.rendered_body,
                idempotency_key=f"bulk-{campaign.id}-{rcpt.id}-{rcpt.attempt_count}",
            )
            try:
                result = await adapter.send(account, command)
                # Never update a recipient after another worker recovered its
                # expired lease. Reconciliation retains that uncertain usage.
                rcpt = db.query(BulkSmsRecipient).filter_by(
                    id=recipient_id, tenant_id=campaign.tenant_id, lease_token=lease_token,
                    status="sending",
                ).populate_existing().with_for_update().one_or_none()
                if rcpt is None:
                    db.rollback()
                    continue
                if result.status == "success":
                    rcpt.status = "sent"
                    rcpt.provider_message_id = result.provider_message_id
                    rcpt.sent_at = now_utc
                    rcpt.lease_token = None
                    rcpt.lease_expires_at = None
                    rcpt.error_code = None
                    rcpt.updated_at = now_utc
                    campaign.sent_count += 1
                    campaign.last_dispatched_at = now_utc
                    campaign.updated_at = now_utc

                    settle_sms_usage(db, campaign.tenant_id, reservation_key, "accepted")

                    if not campaign.hide_from_thread:
                        conv = (
                            db.query(SmsConversation)
                            .filter(
                                SmsConversation.tenant_id == campaign.tenant_id,
                                SmsConversation.sms_account_id == account.id,
                                SmsConversation.customer_address == rcpt.phone_e164,
                            )
                            .first()
                        )
                        if conv:
                            db.add(
                                SmsMessage(
                                    tenant_id=campaign.tenant_id,
                                    provider_id=account.provider_id,
                                    sms_account_id=account.id,
                                    conversation_id=conv.id,
                                    body=rcpt.rendered_body,
                                    normalized_body=rcpt.rendered_body.strip().lower(),
                                    direction="outbound",
                                    author_type="system",
                                    status="sent",
                                    provider_message_id=result.provider_message_id,
                                    occurred_at=now_utc,
                                    received_at=now_utc,
                                )
                            )
                            conv.last_activity_at = now_utc

                    db.commit()
                    summary["dispatched"] += 1
                    sent_in_tick += 1
                else:
                    rcpt.status = "failed"
                    rcpt.error_code = UNCONFIRMED if result.retryable else "SEND_REJECTED"
                    settle_sms_usage(db, campaign.tenant_id, reservation_key,
                                     "unknown" if result.retryable else "rejected")
                    rcpt.lease_token = None
                    rcpt.lease_expires_at = None
                    rcpt.updated_at = now_utc
                    campaign.failed_count += 1
                    campaign.updated_at = now_utc
                    db.commit()
                    summary["failed"] += 1
            except Exception:
                db.rollback()
                rcpt_ref = (
                    db.query(BulkSmsRecipient)
                    .filter_by(id=recipient_id, tenant_id=campaign.tenant_id,
                               lease_token=lease_token, status="sending")
                    .with_for_update()
                    .first()
                )
                camp_ref = (
                    db.query(BulkSmsCampaign)
                    .filter(BulkSmsCampaign.id == campaign.id)
                    .first()
                )
                if rcpt_ref is not None:
                    settle_sms_usage(db, campaign.tenant_id, reservation_key, "unknown")
                    rcpt_ref.status = "failed"
                    rcpt_ref.error_code = UNCONFIRMED
                    rcpt_ref.lease_token = None
                    rcpt_ref.lease_expires_at = None
                    rcpt_ref.updated_at = now_utc
                if camp_ref is not None:
                    _recalculate_campaign_counters(db, camp_ref.id)
                db.commit()
                summary["failed"] += 1

        # 5. Finalize campaign if still running and 0 pending/sending remain; otherwise schedule jittered next_send_at
        if not paused_mid_campaign:
            remaining_after = (
                db.query(BulkSmsRecipient.id)
                .filter(
                    BulkSmsRecipient.campaign_id == campaign.id,
                    BulkSmsRecipient.status.in_(["pending", "sending"]),
                )
                .count()
            )
            if remaining_after == 0:
                _recalculate_campaign_counters(db, campaign.id)
                campaign.status = "completed"
                campaign.completed_at = now_utc
                campaign.next_send_at = None
                campaign.updated_at = now_utc
                db.commit()
                summary["completed"] += 1
            elif sent_in_tick > 0:
                campaign.next_send_at = now_utc + timedelta(
                    seconds=_compute_jittered_interval_seconds(campaign.rate_per_minute)
                )
                campaign.updated_at = now_utc
                db.commit()

    return summary


_OPT_OUT_FOOTER_STRIP_RE = re.compile(
    r"(?:\s*[\r\n]+)?\s*Reply\s+STOP\s+to\s+opt\s+out\.?\s*$",
    re.IGNORECASE,
)


def _strip_opt_out_footer_for_context(text: Optional[str]) -> str:
    return _OPT_OUT_FOOTER_STRIP_RE.sub("", str(text or "")).strip()


def _format_campaign_timestamp(dt: Optional[datetime], tz_name: str = "Australia/Sydney") -> str:
    if dt is None:
        return "recently"
    utc_dt = _as_utc(dt)
    if utc_dt is None:
        return "recently"
    try:
        tz = ZoneInfo(tz_name or "Australia/Sydney")
    except ZoneInfoNotFoundError:
        tz = ZoneInfo("Australia/Sydney")
    return utc_dt.astimezone(tz).strftime("%A %d %B %Y, %I:%M %p %Z")


def has_recent_bulk_sms_sent_to_phone(
    db: Session,
    tenant_id: int,
    sms_account_id: int,
    customer_phone: str,
    *,
    lookback_days: int = 14,
) -> bool:
    """Return True if a bulk SMS campaign was recently sent to customer_phone on sms_account_id."""
    normalized_phone = _normalize_phone(customer_phone) or (customer_phone or "").strip()
    if not normalized_phone or not sms_account_id:
        return False
    cutoff = datetime.now(timezone.utc) - timedelta(days=lookback_days)
    candidates = {normalized_phone}
    if not normalized_phone.startswith("+"):
        candidates.add(f"+{normalized_phone}")
    else:
        candidates.add(normalized_phone.lstrip("+"))
    return (
        db.query(BulkSmsRecipient.id)
        .join(BulkSmsCampaign, BulkSmsRecipient.campaign_id == BulkSmsCampaign.id)
        .filter(
            BulkSmsCampaign.tenant_id == tenant_id,
            BulkSmsCampaign.sms_account_id == sms_account_id,
            BulkSmsRecipient.tenant_id == tenant_id,
            BulkSmsRecipient.phone_e164.in_(list(candidates)),
            BulkSmsRecipient.status == "sent",
            BulkSmsRecipient.sent_at >= cutoff,
        )
        .first()
        is not None
    )


def build_recent_bulk_campaign_context(
    db: Session,
    tenant_id: int,
    sms_account_id: int,
    customer_phone: str,
    *,
    recipient_lookback_days: int = 14,
    general_lookback_days: int = 7,
    timezone_name: str = "Australia/Sydney",
) -> str:
    """Build prompt context describing recent outbound bulk SMS campaigns for this customer or line."""
    if not sms_account_id:
        return ""
    now_utc = datetime.now(timezone.utc)
    normalized_phone = _normalize_phone(customer_phone) or (customer_phone or "").strip()

    if normalized_phone:
        candidates = {normalized_phone}
        if not normalized_phone.startswith("+"):
            candidates.add(f"+{normalized_phone}")
        else:
            candidates.add(normalized_phone.lstrip("+"))
        recipient_cutoff = now_utc - timedelta(days=recipient_lookback_days)
        direct_rows = (
            db.query(
                BulkSmsRecipient.rendered_body,
                BulkSmsCampaign.body_template,
                BulkSmsRecipient.sent_at,
                BulkSmsCampaign.timezone,
            )
            .join(BulkSmsCampaign, BulkSmsRecipient.campaign_id == BulkSmsCampaign.id)
            .filter(
                BulkSmsCampaign.tenant_id == tenant_id,
                BulkSmsCampaign.sms_account_id == sms_account_id,
                BulkSmsRecipient.tenant_id == tenant_id,
                BulkSmsRecipient.phone_e164.in_(list(candidates)),
                BulkSmsRecipient.status == "sent",
                BulkSmsRecipient.sent_at >= recipient_cutoff,
            )
            .order_by(BulkSmsRecipient.sent_at.desc(), BulkSmsCampaign.created_at.desc())
            .limit(3)
            .all()
        )
        if direct_rows:
            lines = [
                "[Recent Outbound Bulk SMS Campaign Context]",
                (
                    "You recently sent this customer the following message (hidden from the inbox thread "
                    "if hide-from-thread was enabled). Treat their reply as a natural response to it; "
                    "never refer to it as a 'bulk SMS', 'campaign', or 'blast'."
                ),
            ]
            for rendered_body, raw_template, sent_at, camp_tz in direct_rows:
                preview = _strip_opt_out_footer_for_context(rendered_body or raw_template)
                if preview:
                    ts_label = _format_campaign_timestamp(sent_at, camp_tz or timezone_name)
                    lines.append(f'- Sent {ts_label}: "{preview}"')
            return "\n".join(lines) if len(lines) > 2 else ""

    general_cutoff = now_utc - timedelta(days=general_lookback_days)
    general_rows = (
        db.query(
            BulkSmsCampaign.body_template,
            BulkSmsCampaign.last_dispatched_at,
            BulkSmsCampaign.timezone,
        )
        .filter(
            BulkSmsCampaign.tenant_id == tenant_id,
            BulkSmsCampaign.sms_account_id == sms_account_id,
            BulkSmsCampaign.sent_count > 0,
            BulkSmsCampaign.last_dispatched_at >= general_cutoff,
        )
        .order_by(BulkSmsCampaign.last_dispatched_at.desc(), BulkSmsCampaign.created_at.desc())
        .limit(2)
        .all()
    )
    if not general_rows:
        return ""

    lines = [
        "[Recent Line Broadcast Context]",
        (
            "This line recently sent the following general broadcast to customers. "
            "If the customer's reply references it, respond naturally without calling it a 'bulk SMS', 'campaign', or 'blast'."
        ),
    ]
    for raw_template, last_dispatched_at, camp_tz in general_rows:
        preview = _strip_opt_out_footer_for_context(raw_template)
        if preview:
            ts_label = _format_campaign_timestamp(last_dispatched_at, camp_tz or timezone_name)
            lines.append(f'- Sent {ts_label}: "{preview}"')
    return "\n".join(lines) if len(lines) > 2 else ""
