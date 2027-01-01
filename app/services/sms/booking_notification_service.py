"""Transactional booking confirmation and scheduled reminder SMS delivery."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import json
import logging
import re
from typing import Any, Dict, Optional
import zoneinfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...core.state_machine import BookingStatus
from ...models.booking import Booking
from ...models.client import Client
from ...models.notification import NotificationLog, NotificationTemplate, ReminderRule
from ...models.provider import Provider
from ...models.service import Service
from ...models.sms_account import SmsAccount
from ...models.sms_arrival import SmsArrivalSession
from ...models.sms_conversation import SmsConversation
from ...models.tenant import Tenant
from .arrival_service import create_arrival_session
from .outbound_service import enqueue_outbound_message_transactional
from .short_link_service import (
    create_arrival_short_link,
    format_arrival_short_url,
    get_active_arrival_short_link,
)
from .transports.base import normalize_sms_destination

logger = logging.getLogger(__name__)

DEFAULT_CONFIRMATION_TEMPLATE = (
    "Hey {name},\n"
    "Just confirming your booking with {provider} {when}.\n\n"
    "Please tap here for address & arrival instructions: {arrival_link}"
)

DEFAULT_REMINDER_TEMPLATE = (
    "Hey {name},\n"
    "Just a reminder about your booking with {provider} {when}.\n\n"
    "Please tap here for address & arrival instructions: {arrival_link}"
)

DEFAULT_MIN_LEAD_TIME_MINUTES = 120


def ensure_default_reminder_rules(db: Session, tenant_id: int) -> list[ReminderRule]:
    """Idempotently seed default SMS confirmation and 1-hour reminder rules for a tenant.

    If the tenant already has at least one ``ReminderRule``, returns the existing rules
    without modifying or duplicating them.
    """
    existing = (
        db.query(ReminderRule)
        .filter(ReminderRule.tenant_id == tenant_id)
        .order_by(ReminderRule.id.asc())
        .all()
    )
    if existing:
        return existing

    defaults = [
        ReminderRule(
            tenant_id=tenant_id,
            name="Booking Confirmation SMS",
            event_type="booking.confirmed",
            channel="sms",
            audience="client",
            timing="after",
            offset_minutes=0,
            active=True,
            conditions_json=None,
        ),
        ReminderRule(
            tenant_id=tenant_id,
            name="1-Hour Booking Reminder SMS",
            event_type="booking.start",
            channel="sms",
            audience="client",
            timing="before",
            offset_minutes=60,
            active=True,
            conditions_json=json.dumps({"min_lead_time_minutes": DEFAULT_MIN_LEAD_TIME_MINUTES}),
        ),
    ]
    db.add_all(defaults)
    db.flush()
    return defaults


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _resolve_timezone(tz_name: Optional[str]) -> zoneinfo.ZoneInfo:
    candidate = (tz_name or "").strip() or "UTC"
    try:
        return zoneinfo.ZoneInfo(candidate)
    except Exception:
        return zoneinfo.ZoneInfo("UTC")


def _booking_status_value(booking: Booking) -> str:
    raw = getattr(booking.status, "value", booking.status)
    return str(raw or "").lower()


def build_booking_time_tokens(
    start_dt: datetime,
    *,
    tz_name: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> Dict[str, str]:
    """Build natural relative and formatted time tokens in the tenant's timezone."""
    tz = _resolve_timezone(tz_name)
    start_local = _as_utc(start_dt).astimezone(tz)
    now_local = _as_utc(now_utc or datetime.now(timezone.utc)).astimezone(tz)

    clock_time = (
        f"{start_local.hour % 12 or 12}:{start_local.minute:02d} "
        f"{'AM' if start_local.hour < 12 else 'PM'}"
    )
    weekday = start_local.strftime("%A")
    date_str = f"{start_local.day} {start_local.strftime('%b')}"

    if start_local.hour < 12:
        part_of_day = "morning"
    elif start_local.hour < 17:
        part_of_day = "afternoon"
    elif start_local.hour < 21:
        part_of_day = "evening"
    else:
        part_of_day = "night"

    delta_days = (start_local.date() - now_local.date()).days
    if delta_days == 0:
        today_part = "tonight" if part_of_day == "night" else f"this {part_of_day}"
        when = f"for {today_part} at {clock_time}"
        when_day_part = today_part
    elif delta_days == 1:
        when = f"for tomorrow {weekday} at {clock_time}"
        when_day_part = f"tomorrow {weekday} {part_of_day}"
    else:
        when = f"on {weekday} {part_of_day} at {clock_time}"
        when_day_part = f"on {weekday} {part_of_day}"

    return {
        "time": start_local.strftime("%A, %b %d at %I:%M %p"),
        "clock_time": clock_time,
        "day": weekday,
        "date": date_str,
        "part_of_day": part_of_day,
        "when": when,
        "when_day_part": when_day_part,
    }


def render_booking_sms_template(
    template_body: str,
    variables: Dict[str, str],
) -> str:
    """Safely substitute `{token}` placeholders and auto-append arrival link when omitted."""

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in variables:
            return str(variables[key])
        return match.group(0)

    rendered = re.sub(r"\{([a-zA-Z0-9_]+)\}", _replace, template_body)
    arrival_link = (variables.get("arrival_link") or "").strip()
    if arrival_link and "{arrival_link}" not in template_body:
        rendered = (
            f"{rendered.rstrip()}\n\n"
            f"Please tap here for address & arrival instructions: {arrival_link}"
        )
    return rendered


def select_sms_account_for_booking(db: Session, booking: Booking) -> Optional[SmsAccount]:
    """Deterministically select an enabled SmsAccount: provider-matched first, else tenant default."""
    if booking.provider_id is not None:
        provider_account = (
            db.query(SmsAccount)
            .filter(
                SmsAccount.tenant_id == booking.tenant_id,
                SmsAccount.provider_id == booking.provider_id,
                SmsAccount.is_enabled.is_(True),
            )
            .order_by(SmsAccount.id.asc())
            .first()
        )
        if provider_account is not None:
            return provider_account

    return (
        db.query(SmsAccount)
        .filter(
            SmsAccount.tenant_id == booking.tenant_id,
            SmsAccount.is_enabled.is_(True),
        )
        .order_by(SmsAccount.id.asc())
        .first()
    )


def is_account_in_quiet_hours(
    account: SmsAccount,
    *,
    tenant_timezone: Optional[str] = None,
    now_utc: Optional[datetime] = None,
) -> bool:
    """Return True if the SMS account is currently inside its configured quiet hours."""
    if not account.quiet_hours_start or not account.quiet_hours_end:
        return False
    try:
        tz_name = tenant_timezone or (account.tenant.timezone if account.tenant else "UTC")
        tz = _resolve_timezone(tz_name)
        current_time = _as_utc(now_utc or datetime.now(timezone.utc)).astimezone(tz).time()

        sh, sm = map(int, account.quiet_hours_start.strip().split(":"))
        eh, em = map(int, account.quiet_hours_end.strip().split(":"))
        start_t = time(sh, sm)
        end_t = time(eh, em)

        if start_t <= end_t:
            return start_t <= current_time <= end_t
        return current_time >= start_t or current_time <= end_t
    except Exception as exc:
        logger.error("Error evaluating quiet hours for SmsAccount %s: %s", account.id, exc)
        return False


def _resolve_or_create_conversation(
    db: Session,
    *,
    account: SmsAccount,
    client: Client,
    normalized_phone: str,
    now_utc: datetime,
) -> SmsConversation:
    conversation = (
        db.query(SmsConversation)
        .filter(
            SmsConversation.tenant_id == account.tenant_id,
            SmsConversation.sms_account_id == account.id,
            SmsConversation.customer_address == normalized_phone,
        )
        .first()
    )
    if conversation is not None:
        if conversation.client_id is None:
            conversation.client_id = client.id
        if conversation.deleted_at is not None:
            conversation.deleted_at = None
        db.flush()
        return conversation

    conversation = SmsConversation(
        tenant_id=account.tenant_id,
        provider_id=account.provider_id,
        sms_account_id=account.id,
        client_id=client.id,
        customer_address=normalized_phone,
        state="auto-reply",
        source="sms",
        last_activity_at=now_utc,
    )
    db.add(conversation)
    db.flush()
    return conversation


def _ensure_arrival_short_link_for_booking(
    db: Session,
    *,
    booking: Booking,
    conversation: SmsConversation,
    account: SmsAccount,
    base_url: Optional[str],
    now_utc: datetime,
) -> Optional[str]:
    """Ensure an SmsArrivalSession + encrypted `/a/{code}` ShortLink exists and return its SMS URL."""
    existing_session = (
        db.query(SmsArrivalSession)
        .filter(
            SmsArrivalSession.booking_id == booking.id,
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
        )
        .order_by(SmsArrivalSession.id.desc())
        .first()
    )
    if existing_session is not None:
        existing_link = get_active_arrival_short_link(
            db,
            tenant_id=booking.tenant_id,
            arrival_session_id=existing_session.id,
            now=now_utc,
        )
        if existing_link is not None:
            return format_arrival_short_url(
                existing_link,
                base_url=base_url,
                include_scheme=False,
            )
        logger.warning(
            "Existing SmsArrivalSession %s for booking %s has no active ShortLink.",
            existing_session.id,
            booking.id,
        )
        return None

    # Enforce fail-closed provider isolation:
    # - Provider-scoped SmsAccount: account.provider_id == booking.provider_id AND conversation.provider_id == booking.provider_id
    # - Tenant-wide SmsAccount (provider_id is None): conversation.provider_id in (None, booking.provider_id)
    if account.provider_id is not None:
        provider_scope_ok = (
            account.provider_id == booking.provider_id
            and conversation.provider_id == booking.provider_id
        )
    else:
        provider_scope_ok = conversation.provider_id in (None, booking.provider_id)

    if not provider_scope_ok:
        logger.warning(
            "Skipping arrival short link for booking %s: scope mismatch (account.provider_id=%s, conversation.provider_id=%s, booking.provider_id=%s)",
            booking.id,
            account.provider_id,
            conversation.provider_id,
            booking.provider_id,
        )
        return None

    invitation = create_arrival_session(
        db,
        tenant_id=booking.tenant_id,
        conversation_id=conversation.id,
        booking_id=booking.id,
        now=now_utc,
    )
    short_link = create_arrival_short_link(
        db,
        tenant_id=booking.tenant_id,
        arrival_session_id=invitation.session.id,
        raw_token=invitation.token,
        expires_at=invitation.expires_at,
        commit=False,
        now=now_utc,
    )
    return format_arrival_short_url(
        short_link,
        base_url=base_url,
        include_scheme=False,
    )


def _resolve_rule_template(
    db: Session,
    *,
    rule: ReminderRule,
    default_body: str,
) -> tuple[Optional[NotificationTemplate], str]:
    if rule.template_id is not None:
        template = (
            db.query(NotificationTemplate)
            .filter(
                NotificationTemplate.id == rule.template_id,
                NotificationTemplate.tenant_id == rule.tenant_id,
                NotificationTemplate.active.is_(True),
            )
            .first()
        )
        if template is not None and (template.body or "").strip():
            return template, template.body
    return None, default_body


def _resolve_greeting_name(booking: Booking, client: Optional[Client]) -> str:
    """Resolve a customer greeting name without leaking internal sentinels."""
    for raw in (
        getattr(booking, "client_name", None),
        getattr(client, "name", None) if client is not None else None,
    ):
        candidate = (raw or "").strip()
        if candidate and candidate.lower() != "name not recorded":
            return candidate
    return "there"


def _build_template_variables(
    db: Session,
    *,
    booking: Booking,
    client: Client,
    tenant: Optional[Tenant],
    arrival_link: Optional[str],
    now_utc: datetime,
) -> Dict[str, str]:
    service_obj = (
        db.query(Service)
        .filter(Service.id == booking.service_id, Service.tenant_id == booking.tenant_id)
        .first()
        if booking.service_id is not None
        else None
    )
    provider_obj = (
        db.query(Provider)
        .filter(Provider.id == booking.provider_id, Provider.tenant_id == booking.tenant_id)
        .first()
        if booking.provider_id is not None
        else None
    )
    time_tokens = build_booking_time_tokens(
        booking.start_time,
        tz_name=tenant.timezone if tenant else "UTC",
        now_utc=now_utc,
    )
    return {
        "name": _resolve_greeting_name(booking, client),
        "service": (service_obj.name if service_obj else "your appointment"),
        "provider": (provider_obj.name if provider_obj else "our team"),
        **time_tokens,
        "arrival_link": arrival_link or "",
    }


def _parse_min_lead_time_minutes(rule: ReminderRule) -> int:
    raw = rule.conditions_json
    if not raw:
        return DEFAULT_MIN_LEAD_TIME_MINUTES
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(parsed, dict) and "min_lead_time_minutes" in parsed:
            val = int(parsed["min_lead_time_minutes"])
            return max(0, val)
    except (ValueError, TypeError):
        logger.warning("Invalid conditions_json on ReminderRule %s; using default min_lead_time_minutes.", rule.id)
    return DEFAULT_MIN_LEAD_TIME_MINUTES


def enqueue_booking_confirmation_sms(
    db: Session,
    booking: Booking,
    base_url: Optional[str] = None,
    *,
    now: Optional[datetime] = None,
    commit: bool = True,
    raise_on_error: bool = False,
) -> Dict[str, Any]:
    """Enqueue an opt-in confirmation SMS with an encrypted `/a/{code}` arrival short link."""
    from ...core.clock import tenant_now

    now_utc = _as_utc(now or tenant_now(booking.tenant_id, db))

    if _booking_status_value(booking) != "confirmed":
        return {"enqueued": False, "reason": "booking_not_confirmed"}

    rule = (
        db.query(ReminderRule)
        .filter(
            ReminderRule.tenant_id == booking.tenant_id,
            ReminderRule.channel == "sms",
            ReminderRule.event_type == "booking.confirmed",
            ReminderRule.active.is_(True),
        )
        .order_by(ReminderRule.id.asc())
        .first()
    )
    if rule is None:
        return {"enqueued": False, "reason": "no_active_rule"}

    dedupe_key = f"t:{booking.tenant_id}:confirm:{rule.id}:booking:{booking.id}"
    existing_log = (
        db.query(NotificationLog.id)
        .filter(NotificationLog.dedupe_key == dedupe_key)
        .first()
    )
    if existing_log is not None:
        return {"enqueued": False, "reason": "already_sent", "dedupe_key": dedupe_key}

    client = (
        db.query(Client)
        .filter(Client.id == booking.client_id, Client.tenant_id == booking.tenant_id)
        .first()
    )
    if client is None or not client.phone:
        return {"enqueued": False, "reason": "missing_client_phone"}

    normalized_phone = normalize_sms_destination(client.phone)
    if not normalized_phone:
        return {"enqueued": False, "reason": "invalid_client_phone"}

    account = select_sms_account_for_booking(db, booking)
    if account is None:
        return {"enqueued": False, "reason": "no_enabled_sms_account"}

    tenant = db.query(Tenant).filter(Tenant.id == booking.tenant_id).first()
    template_obj, template_body = _resolve_rule_template(
        db,
        rule=rule,
        default_body=DEFAULT_CONFIRMATION_TEMPLATE,
    )

    log_entry: Optional[NotificationLog] = None
    try:
        conversation = _resolve_or_create_conversation(
            db,
            account=account,
            client=client,
            normalized_phone=normalized_phone,
            now_utc=now_utc,
        )
        if getattr(conversation, "is_blocked", False):
            return {"enqueued": False, "reason": "conversation_blocked"}

        arrival_link = _ensure_arrival_short_link_for_booking(
            db,
            booking=booking,
            conversation=conversation,
            account=account,
            base_url=base_url,
            now_utc=now_utc,
        )
        variables = _build_template_variables(
            db,
            booking=booking,
            client=client,
            tenant=tenant,
            arrival_link=arrival_link,
            now_utc=now_utc,
        )
        rendered_body = render_booking_sms_template(template_body, variables)

        log_entry = NotificationLog(
            rule_id=rule.id,
            template_id=template_obj.id if template_obj else None,
            booking_id=booking.id,
            client_id=booking.client_id,
            channel="sms",
            recipient=normalized_phone,
            body=rendered_body,
            status="queued",
            provider=account.transport_type,
            dedupe_key=dedupe_key,
        )
        try:
            with db.begin_nested():
                db.add(log_entry)
                db.flush()
        except IntegrityError:
            return {"enqueued": False, "reason": "already_sent", "dedupe_key": dedupe_key}

        sms_message = enqueue_outbound_message_transactional(
            db=db,
            account=account,
            conversation=conversation,
            body=rendered_body,
            author_type="system",
            status="queued",
            client_request_id=dedupe_key,
            commit_metering=False,
            intent_type="booking_confirmation",
            expected_booking_id=booking.id,
            expected_booking_version=booking.version,
            expected_booking_status=_booking_status_value(booking).upper(),
            expected_booking_start_at=booking.start_time,
            ai_metadata={
                "notification_type": "booking_confirmation",
                "booking_id": booking.id,
                "rule_id": rule.id,
            },
        )
    except Exception as exc:
        if commit:
            db.rollback()
        elif log_entry is not None and log_entry.id is not None:
            db.query(NotificationLog).filter(NotificationLog.id == log_entry.id).delete(
                synchronize_session=False
            )
            db.flush()
        if raise_on_error:
            raise
        logger.warning(
            "Failed to enqueue booking confirmation SMS for booking %s: %s",
            booking.id,
            exc,
        )
        return {"enqueued": False, "reason": str(exc)}

    if commit:
        db.commit()

    return {
        "enqueued": True,
        "message_id": sms_message.id,
        "notification_log_id": log_entry.id,
        "arrival_link": arrival_link,
        "dedupe_key": dedupe_key,
    }


def process_due_booking_reminders(
    db: Session,
    *,
    now: Optional[datetime] = None,
    base_url: Optional[str] = None,
    tenant_id: Optional[int] = None,
    exclude_sandbox: bool = False,
) -> Dict[str, int]:
    """Scan active `booking.start` SMS reminder rules and enqueue due reminders."""
    from ...core.clock import tenant_now

    now_utc = _as_utc(now or tenant_now(tenant_id, db))
    summary = {"enqueued": 0, "skipped": 0, "deferred_quiet_hours": 0}

    rules_query = db.query(ReminderRule).filter(
        ReminderRule.channel == "sms",
        ReminderRule.event_type == "booking.start",
        ReminderRule.timing == "before",
        ReminderRule.active.is_(True),
    )
    if tenant_id is not None:
        rules_query = rules_query.filter(ReminderRule.tenant_id == tenant_id)
    elif exclude_sandbox:
        rules_query = rules_query.join(Tenant, Tenant.id == ReminderRule.tenant_id).filter(
            Tenant.is_sandbox.is_(False)
        )
    rules = rules_query.order_by(ReminderRule.id.asc()).all()
    if not rules:
        return summary

    for rule in rules:
        offset_minutes = max(1, int(rule.offset_minutes or 60))
        min_lead_time_minutes = _parse_min_lead_time_minutes(rule)
        window_end = now_utc + timedelta(minutes=offset_minutes)

        tenant = db.query(Tenant).filter(Tenant.id == rule.tenant_id).first()
        template_obj, template_body = _resolve_rule_template(
            db,
            rule=rule,
            default_body=DEFAULT_REMINDER_TEMPLATE,
        )

        # Fetch confirmed bookings for this tenant and enforce exact UTC window in Python
        # (safe across both PostgreSQL timestamptz and SQLite naive timestamps).
        candidate_bookings = (
            db.query(Booking)
            .filter(
                Booking.tenant_id == rule.tenant_id,
                Booking.status == BookingStatus.CONFIRMED,
            )
            .order_by(Booking.start_time.asc())
            .all()
        )

        for booking in candidate_bookings:
            if booking.start_time is None:
                continue
            start_utc = _as_utc(booking.start_time)
            if not (now_utc < start_utc <= window_end):
                continue

            # Anti-spam lead-time guard
            created_utc = _as_utc(booking.created_at) if booking.created_at else now_utc
            if (start_utc - created_utc) < timedelta(minutes=min_lead_time_minutes):
                summary["skipped"] += 1
                continue

            # Reschedule-aware tenant-prefixed idempotency key
            dedupe_key = (
                f"t:{booking.tenant_id}:reminder:{rule.id}:"
                f"booking:{booking.id}:{int(start_utc.timestamp())}"
            )
            existing_log = (
                db.query(NotificationLog.id)
                .filter(NotificationLog.dedupe_key == dedupe_key)
                .first()
            )
            if existing_log is not None:
                summary["skipped"] += 1
                continue

            account = select_sms_account_for_booking(db, booking)
            if account is None:
                summary["skipped"] += 1
                continue

            # Quiet hours: defer WITHOUT writing NotificationLog so it sends once quiet hours end
            if is_account_in_quiet_hours(
                account,
                tenant_timezone=tenant.timezone if tenant else None,
                now_utc=now_utc,
            ):
                summary["deferred_quiet_hours"] += 1
                continue

            client = (
                db.query(Client)
                .filter(Client.id == booking.client_id, Client.tenant_id == booking.tenant_id)
                .first()
            )
            if client is None or not client.phone:
                summary["skipped"] += 1
                continue

            normalized_phone = normalize_sms_destination(client.phone)
            if not normalized_phone:
                summary["skipped"] += 1
                continue

            try:
                conversation = _resolve_or_create_conversation(
                    db,
                    account=account,
                    client=client,
                    normalized_phone=normalized_phone,
                    now_utc=now_utc,
                )
                if getattr(conversation, "is_blocked", False):
                    summary["skipped"] += 1
                    continue

                arrival_link = _ensure_arrival_short_link_for_booking(
                    db,
                    booking=booking,
                    conversation=conversation,
                    account=account,
                    base_url=base_url,
                    now_utc=now_utc,
                )
                variables = _build_template_variables(
                    db,
                    booking=booking,
                    client=client,
                    tenant=tenant,
                    arrival_link=arrival_link,
                    now_utc=now_utc,
                )
                rendered_body = render_booking_sms_template(template_body, variables)

                log_entry = NotificationLog(
                    rule_id=rule.id,
                    template_id=template_obj.id if template_obj else None,
                    booking_id=booking.id,
                    client_id=booking.client_id,
                    channel="sms",
                    recipient=normalized_phone,
                    body=rendered_body,
                    status="queued",
                    provider=account.transport_type,
                    dedupe_key=dedupe_key,
                )
                with db.begin_nested():
                    db.add(log_entry)
                    db.flush()

                enqueue_outbound_message_transactional(
                    db=db,
                    account=account,
                    conversation=conversation,
                    body=rendered_body,
                    author_type="system",
                    status="queued",
                    client_request_id=dedupe_key,
                    intent_type="booking_reminder",
                    expected_booking_id=booking.id,
                    expected_booking_version=booking.version,
                    expected_booking_status=_booking_status_value(booking).upper(),
                    expected_booking_start_at=booking.start_time,
                    ai_metadata={
                        "notification_type": "booking_reminder",
                        "booking_id": booking.id,
                        "rule_id": rule.id,
                    },
                )
                db.commit()
                summary["enqueued"] += 1
            except IntegrityError:
                db.rollback()
                summary["skipped"] += 1
            except Exception as exc:
                db.rollback()
                logger.warning(
                    "Failed to enqueue booking reminder SMS for booking %s (rule %s): %s",
                    booking.id,
                    rule.id,
                    exc,
                )
                summary["skipped"] += 1

    return summary
