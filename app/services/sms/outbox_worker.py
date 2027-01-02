import base64
import logging
import os
import traceback
import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional
from sqlalchemy.orm import Session
from ...db.database import SessionLocal
from ...models.sms_outbox import SmsConversationEvent, SmsOutboundJob
from ...models.sms_account import SmsAccount
from ...models.sms_message import SmsMessage
from ...models.sms_conversation import SmsConversation
from .communication_arbiter import evaluate_outbound_dispatch
from .operations_service import (
    MMS_DELIVERY_MAX_BYTES,
    MmsImageOptimizationError,
    load_mms_image_bytes,
    optimize_mms_image_attachment,
)
from .transports import get_transport_adapter
from .transports.base import OutboundSmsCommand
from .quota_reservations import UNCONFIRMED, queued_key, reserve_sms_usage, settle_sms_usage
from ..platform_billing.entitlement_guard import EntitlementRequiredError, QuotaExceededError

logger = logging.getLogger(__name__)

_RETRY_BACKOFF_SECONDS = (15, 45, 120, 300)
_WORKER_LEASE_OWNER = f"sms-outbox:{os.getpid()}"
_DELIVERY_RECONCILE_POLL_INTERVAL_SECONDS = 30
_ANDROID_GATEWAY_STALL_SECONDS = 120
_last_delivery_reconcile_check_at: datetime | None = None
_BOOKING_REMINDER_POLL_INTERVAL_SECONDS = 30
_last_booking_reminder_check_at: datetime | None = None
_APPOINTMENT_WORKFLOW_POLL_INTERVAL_SECONDS = 15
_last_appointment_workflow_check_at: datetime | None = None
_SCHEDULED_ACTION_POLL_INTERVAL_SECONDS = 15
_last_scheduled_action_check_at: datetime | None = None


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def reconcile_workflow_confirmation_notice(
    db: Session,
    message: SmsMessage,
    *,
    status: str,
    reason: Optional[str] = None,
    now: Optional[datetime] = None,
):
    """Update a linked reschedule_confirmation_pending notice on delivery, failure, or suppression."""
    meta = message.ai_metadata if isinstance(message.ai_metadata, dict) else {}
    notice_id = meta.get("workflow_confirmation_notice_id")
    if not notice_id:
        return None

    from ...models.appointment_workflow import AppointmentAssistantMessage

    notice = (
        db.query(AppointmentAssistantMessage)
        .filter(
            AppointmentAssistantMessage.id == notice_id,
            AppointmentAssistantMessage.tenant_id == message.tenant_id,
        )
        .first()
    )
    if notice is None:
        return None

    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    notice_meta = dict(notice.metadata_json) if isinstance(notice.metadata_json, dict) else {}
    booking_label = f"Booking #{notice.booking_id}" if notice.booking_id else "Booking"
    normalized_status = (status or "").strip().lower()

    if normalized_status in {"sent", "delivered"}:
        notice.requires_alert = False
        notice.alert_acked_at = now_utc
        notice_meta["delivery_status"] = normalized_status
        notice_meta["delivery_confirmed_at"] = now_utc.isoformat()
        notice.metadata_json = notice_meta
        notice.text = f"{booking_label} reschedule confirmation SMS {normalized_status}."
    elif normalized_status == "suppressed":
        notice.requires_alert = False
        notice.alert_acked_at = now_utc
        notice_meta["delivery_status"] = "suppressed"
        if reason:
            notice_meta["suppression_reason"] = reason
        notice.metadata_json = notice_meta
        notice.text = (
            f"{booking_label} reschedule confirmation SMS was suppressed "
            f"({reason or 'superseded'})."
        )
    elif normalized_status in {"failed", "stalled"}:
        notice.requires_alert = True
        notice.alert_acked_at = None
        notice_meta["delivery_status"] = normalized_status
        if reason:
            notice_meta["delivery_error"] = reason
        notice.metadata_json = notice_meta
        notice.text = (
            f"{booking_label} reschedule confirmation SMS {normalized_status} "
            f"({reason or 'delivery_error'}). Please follow up manually."
        )

    db.flush()
    return notice


def _finish_unsent(
    job: SmsOutboundJob,
    message: SmsMessage,
    reason: str,
    *,
    db: Optional[Session] = None,
    now: Optional[datetime] = None,
) -> None:
    job.status = "FAILED"
    job.lease_token = None
    job.lease_owner = None
    job.lease_expires_at = None
    job.error_log = reason
    message.status = "failed"
    message.ai_metadata = {**(message.ai_metadata or {}), "delivery_error": reason}
    if db is not None:
        reconcile_workflow_confirmation_notice(
            db, message, status="failed", reason=reason, now=now
        )


def _owned_send_job(db: Session, job_id: int, lease_token: str) -> SmsOutboundJob | None:
    return db.query(SmsOutboundJob).filter_by(
        id=job_id, lease_token=lease_token, status="PROCESSING"
    ).populate_existing().with_for_update().one_or_none()


async def reconcile_pending_android_gateway_messages(
    db: Session,
    *,
    now: datetime | None = None,
) -> int:
    """Poll android-sms-gateway for pending outbound messages and reconcile delivery states.

    Network calls run strictly outside DB write transactions; DB commits occur before SSE broadcasts.
    """
    check_now = _as_utc(now) or datetime.now(timezone.utc)
    rows = (
        db.query(SmsMessage, SmsAccount)
        .join(SmsAccount, SmsAccount.id == SmsMessage.sms_account_id)
        .filter(
            SmsMessage.direction == "outbound",
            SmsMessage.status == "pending",
            SmsMessage.provider_message_id.isnot(None),
            SmsAccount.transport_type == "android_gateway",
            SmsAccount.is_enabled.is_(True),
        )
        .order_by(SmsMessage.id.asc())
        .limit(50)
        .all()
    )
    if not rows:
        return 0

    snapshots = [
        (
            msg.id,
            msg.tenant_id,
            msg.conversation_id,
            str(msg.provider_message_id),
            _as_utc(msg.occurred_at or msg.received_at),
            account,
        )
        for msg, account in rows
    ]

    adapter = get_transport_adapter("android_gateway")
    poll_results: list[tuple[int, int, int, str, datetime | None, object]] = []
    for msg_id, tenant_id, conv_id, provider_msg_id, occurred_at, account in snapshots:
        update = None
        if hasattr(adapter, "fetch_message_status"):
            update = await adapter.fetch_message_status(account, provider_msg_id)
        poll_results.append((msg_id, tenant_id, conv_id, provider_msg_id, occurred_at, update))

    updated_count = 0
    sse_notifications: list[tuple[int, str, dict]] = []
    for msg_id, tenant_id, conv_id, provider_msg_id, occurred_at, update in poll_results:
        msg = db.query(SmsMessage).filter(SmsMessage.id == msg_id).first()
        if msg is None or msg.status != "pending":
            continue

        if update is not None and getattr(update, "status", None) in {"delivered", "sent"}:
            msg.status = update.status
            reconcile_workflow_confirmation_notice(
                db, msg, status=update.status, now=check_now
            )
            updated_count += 1
        elif update is not None and getattr(update, "status", None) == "failed":
            err_text = (
                getattr(update, "error_message", None)
                or "Android SMS Gateway reported delivery failure."
            )
            msg.status = "failed"
            meta_copy = dict(msg.ai_metadata) if isinstance(msg.ai_metadata, dict) else {}
            meta_copy["delivery_error"] = err_text
            msg.ai_metadata = meta_copy
            reconcile_workflow_confirmation_notice(
                db, msg, status="failed", reason=err_text, now=check_now
            )
            db.add(
                SmsConversationEvent(
                    tenant_id=tenant_id,
                    conversation_id=conv_id,
                    type="sms_delivery_failed",
                    meta={
                        "message_id": msg_id,
                        "provider_message_id": provider_msg_id,
                        "reason": err_text,
                    },
                )
            )
            sse_notifications.append(
                (
                    tenant_id,
                    "sms_delivery_failed",
                    {
                        "messageId": msg_id,
                        "conversationId": conv_id,
                        "status": "failed",
                        "reason": err_text,
                    },
                )
            )
            updated_count += 1
        elif occurred_at is not None and (check_now - occurred_at).total_seconds() >= _ANDROID_GATEWAY_STALL_SECONDS:
            stall_reason = (
                f"Android SMS Gateway has not confirmed delivery after {_ANDROID_GATEWAY_STALL_SECONDS}s."
            )
            msg.status = "stalled"
            meta_copy = dict(msg.ai_metadata) if isinstance(msg.ai_metadata, dict) else {}
            meta_copy["delivery_error"] = stall_reason
            msg.ai_metadata = meta_copy
            reconcile_workflow_confirmation_notice(
                db, msg, status="stalled", reason=stall_reason, now=check_now
            )
            db.add(
                SmsConversationEvent(
                    tenant_id=tenant_id,
                    conversation_id=conv_id,
                    type="sms_delivery_stalled",
                    meta={
                        "message_id": msg_id,
                        "provider_message_id": provider_msg_id,
                        "reason": stall_reason,
                    },
                )
            )
            sse_notifications.append(
                (
                    tenant_id,
                    "sms_delivery_stalled",
                    {
                        "messageId": msg_id,
                        "conversationId": conv_id,
                        "status": "stalled",
                        "reason": stall_reason,
                    },
                )
            )
            updated_count += 1

    if updated_count > 0:
        db.commit()

    if sse_notifications:
        from .arrival_event_broker import arrival_event_broker

        for tenant_id, event_type, payload in sse_notifications:
            arrival_event_broker.publish_tenant_event(tenant_id, event_type, payload)

    return updated_count

async def process_pending_sms_outbound_jobs(
    db: Session = None,
    *,
    tenant_id: Optional[int] = None,
    exclude_sandbox: bool = True,
    run_subticks: bool = True,
    now: Optional[datetime] = None,
) -> None:
    """Fetch and process enqueued SMS outbound jobs with lease locking."""
    from ...core.clock import tenant_now
    from ...models.tenant import Tenant

    should_close = False
    if db is None:
        db = SessionLocal()
        should_close = True

    try:
        effective_exclude_sandbox = exclude_sandbox if tenant_id is None else False
        now = now or tenant_now(tenant_id, db)

        # 1. Fetch eligible jobs: PENDING (due next_attempt_at and no active lease) or stale PROCESSING (expired lease)
        query = db.query(SmsOutboundJob).filter(
            SmsOutboundJob.status.in_(["PENDING", "PROCESSING"]),
            SmsOutboundJob.retry_count < SmsOutboundJob.max_attempts,
            (
                (
                    (SmsOutboundJob.status == "PENDING")
                    & ((SmsOutboundJob.next_attempt_at.is_(None)) | (SmsOutboundJob.next_attempt_at <= now))
                    & ((SmsOutboundJob.lease_expires_at.is_(None)) | (SmsOutboundJob.lease_expires_at <= now))
                )
                | ((SmsOutboundJob.status == "PROCESSING") & (SmsOutboundJob.lease_expires_at <= now))
            ),
        )
        if tenant_id is not None:
            query = query.filter(SmsOutboundJob.tenant_id == tenant_id)
        elif effective_exclude_sandbox:
            query = query.join(Tenant, Tenant.id == SmsOutboundJob.tenant_id).filter(
                Tenant.is_sandbox.is_(False)
            )
        query = query.order_by(SmsOutboundJob.id.asc()).limit(10)

        is_pg = (db.get_bind().dialect.name == "postgresql") if db.get_bind() else False
        if is_pg:
            query = query.with_for_update(skip_locked=True)

        jobs = query.all()

        # 2. Acquire leases for processing (lock database rows atomically)
        leased_jobs = []
        for job in jobs:
            try:
                lease_token = str(uuid.uuid4())
                lease_expires = now + timedelta(minutes=2)
                # Atomically try to update status from PENDING/stale to PROCESSING
                rows_updated = db.query(SmsOutboundJob).filter(
                    SmsOutboundJob.id == job.id,
                    SmsOutboundJob.retry_count < SmsOutboundJob.max_attempts,
                    (
                        (
                            (SmsOutboundJob.status == "PENDING")
                            & ((SmsOutboundJob.next_attempt_at.is_(None)) | (SmsOutboundJob.next_attempt_at <= now))
                            & ((SmsOutboundJob.lease_expires_at.is_(None)) | (SmsOutboundJob.lease_expires_at <= now))
                        )
                        | ((SmsOutboundJob.status == "PROCESSING") & (SmsOutboundJob.lease_expires_at <= now))
                    ),
                ).update({
                    "status": "PROCESSING",
                    "lease_owner": _WORKER_LEASE_OWNER,
                    "lease_token": lease_token,
                    "lease_expires_at": lease_expires,
                }, synchronize_session=False)
                
                db.commit()
                if rows_updated > 0:
                    leased_jobs.append((job.id, lease_token))
            except Exception as e:
                db.rollback()
                logger.error(f"Failed to acquire lease on SmsOutboundJob {job.id}: {e}")

        # 3. Process each leased job in its own transaction
        for job_id, lease_token in leased_jobs:
            # Re-fetch job in a fresh session block or transaction
            job = db.query(SmsOutboundJob).filter(
                SmsOutboundJob.id == job_id,
                SmsOutboundJob.lease_token == lease_token,
            ).first()
            if not job or job.status != "PROCESSING":
                continue

            message = db.query(SmsMessage).filter(SmsMessage.id == job.message_id).first()
            if not message:
                logger.error(f"SmsOutboundJob {job.id} refers to non-existent message.")
                job.status = "FAILED"
                job.error_log = "Message record missing."
                db.commit()
                continue

            retry_gen = int((message.ai_metadata or {}).get("retry_generation") or 0)
            usage_key = queued_key(message.tenant_id, message.id, retry_gen)
            # A crash after marking the message sending may have occurred
            # after carrier acceptance. Do not send a new copy on recovery.
            if message.status == "sending":
                settle_sms_usage(db, message.tenant_id, usage_key, "unknown")
                _finish_unsent(job, message, UNCONFIRMED, db=db, now=now)
                db.commit()
                continue

            conversation = db.query(SmsConversation).filter(SmsConversation.id == message.conversation_id).first()
            if not conversation:
                logger.error(f"SmsOutboundJob {job.id} message refers to non-existent conversation.")
                job.status = "FAILED"
                job.error_log = "Conversation record missing."
                settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                db.commit()
                continue

            # SMS specific flow requires account
            account = db.query(SmsAccount).filter(SmsAccount.id == job.sms_account_id).first()
            if not account:
                logger.error(f"SmsOutboundJob {job.id} refers to non-existent account.")
                settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                _finish_unsent(job, message, "Account record missing.", db=db, now=now)
                db.commit()
                continue

            if (
                account.tenant_id != message.tenant_id
                or account.provider_id != message.provider_id
                or conversation.tenant_id != message.tenant_id
                or conversation.provider_id != message.provider_id
                or conversation.sms_account_id != account.id
                or (message.sms_account_id is not None and message.sms_account_id != account.id)
                or (job.tenant_id is not None and job.tenant_id != message.tenant_id)
            ):
                settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                _finish_unsent(job, message, "SMS_SCOPE_MISMATCH", db=db, now=now)
                db.commit()
                continue

            if conversation.is_blocked:
                settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                _finish_unsent(job, message, "CONVERSATION_BLOCKED", db=db, now=now)
                db.commit()
                continue

            # Check if account is enabled
            if not account.is_enabled:
                logger.warning(f"SMS Account {account.id} is disabled. Skipping outbound job {job.id}.")
                settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                _finish_unsent(job, message, "SMS Account is disabled.", db=db, now=now)
                db.commit()
                continue

            # Check rate limits & quiet hours
            from .rate_limit_service import check_rate_limit_and_quiet_hours
            if not check_rate_limit_and_quiet_hours(db, account):
                job.status = "PENDING"
                job.lease_token = None
                job.lease_owner = None
                job.lease_expires_at = None
                job.next_attempt_at = now + timedelta(minutes=1)
                job.dispatch_disposition = "deferred"
                db.commit()
                continue

            attempted = False
            try:
                # Resolve transport adapter
                adapter = get_transport_adapter(account.transport_type)
                
                # Normalize target address
                clean_to = adapter.normalise_address(conversation.customer_address)
                if not clean_to:
                    raise ValueError("Invalid customer phone number")

                # Prepare command (including optional MMS attachments compressed to <= 850 KB)
                raw_attachments = (message.ai_metadata or {}).get("attachments") or []
                attachments = []
                if isinstance(raw_attachments, list) and raw_attachments:
                    valid_dicts = [att for att in raw_attachments if isinstance(att, dict)]
                    per_attachment_budget = max(
                        64 * 1024,
                        MMS_DELIVERY_MAX_BYTES // max(1, len(valid_dicts)),
                    )
                    total_attachment_bytes = 0
                    for att in valid_dicts:
                        content_type = str(att.get("content_type") or att.get("contentType") or "image/jpeg")
                        att_name = str(att.get("filename") or att.get("name") or att.get("media_rel_path") or "attachment.jpg")
                        if att.get("media_rel_path"):
                            raw_bytes = load_mms_image_bytes(str(att["media_rel_path"]))
                            optimized = optimize_mms_image_attachment(
                                raw_bytes,
                                content_type=content_type,
                                filename=att_name,
                                max_bytes=per_attachment_budget,
                            )
                            total_attachment_bytes += optimized["size_bytes"]
                            attachments.append(
                                {
                                    "contentType": optimized["contentType"],
                                    "name": optimized["name"],
                                    "data": base64.b64encode(optimized["bytes"]).decode("ascii"),
                                }
                            )
                        elif att.get("data"):
                            if content_type.lower().startswith("image/"):
                                try:
                                    raw_bytes = base64.b64decode(str(att["data"]), validate=True)
                                except Exception as b64_exc:
                                    raise MmsImageOptimizationError("Invalid base64 MMS image attachment.") from b64_exc
                                optimized = optimize_mms_image_attachment(
                                    raw_bytes,
                                    content_type=content_type,
                                    filename=att_name,
                                    max_bytes=per_attachment_budget,
                                )
                                total_attachment_bytes += optimized["size_bytes"]
                                attachments.append(
                                    {
                                        "contentType": optimized["contentType"],
                                        "name": optimized["name"],
                                        "data": base64.b64encode(optimized["bytes"]).decode("ascii"),
                                    }
                                )
                            else:
                                attachments.append(att)
                    if total_attachment_bytes > MMS_DELIVERY_MAX_BYTES:
                        raise MmsImageOptimizationError(
                            f"Total MMS attachments ({total_attachment_bytes} bytes) exceed {MMS_DELIVERY_MAX_BYTES} byte limit."
                        )

                idempotency_key = (
                    f"outbound-{message.id}-r{retry_gen}"
                    if retry_gen > 0
                    else f"outbound-{message.id}"
                )
                command = OutboundSmsCommand(
                    to=clean_to,
                    body=message.body,
                    idempotency_key=idempotency_key,
                    attachments=attachments,
                )

                # Final gate covers legacy queue rows and code paths that did
                # not reserve at enqueue, without double-counting reservations.
                locked_job = _owned_send_job(db, job_id, lease_token)
                if locked_job is None:
                    db.rollback()
                    continue
                job = locked_job

                fresh_conversation = (
                    db.query(SmsConversation)
                    .populate_existing()
                    .filter(SmsConversation.id == conversation.id)
                    .first()
                )
                if fresh_conversation is None:
                    settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                    _finish_unsent(job, message, "Conversation record missing.", db=db, now=now)
                    db.commit()
                    continue

                decision = evaluate_outbound_dispatch(
                    db, job, message, fresh_conversation, now=now
                )
                if decision.disposition == "suppress":
                    job.status = "SUPPRESSED"
                    job.dispatch_disposition = "suppressed"
                    job.suppression_reason = decision.reason
                    job.lease_token = None
                    job.lease_owner = None
                    job.lease_expires_at = None
                    job.processed_at = now
                    message.status = "suppressed"
                    if message.client_request_id:
                        from ...models.notification import NotificationLog

                        db.query(NotificationLog).filter(
                            NotificationLog.dedupe_key == message.client_request_id,
                            NotificationLog.status == "queued",
                        ).update(
                            {NotificationLog.status: "suppressed"},
                            synchronize_session=False,
                        )
                    settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                    reconcile_workflow_confirmation_notice(
                        db,
                        message,
                        status="suppressed",
                        reason=decision.reason,
                        now=now,
                    )
                    db.add(
                        SmsConversationEvent(
                            tenant_id=message.tenant_id,
                            conversation_id=fresh_conversation.id,
                            type="outbound_suppressed",
                            meta={
                                "message_id": message.id,
                                "job_id": job.id,
                                "reason": decision.reason,
                                "intent_type": job.intent_type,
                                "correlation_id": job.correlation_id,
                            },
                        )
                    )
                    db.commit()
                    continue
                if decision.disposition == "defer":
                    job.status = "PENDING"
                    job.lease_token = None
                    job.lease_owner = None
                    job.lease_expires_at = None
                    job.next_attempt_at = decision.defer_until or (now + timedelta(seconds=60))
                    job.dispatch_disposition = "deferred"
                    db.commit()
                    continue

                job.dispatch_disposition = "approved"
                usage, _ = reserve_sms_usage(
                    db, message.tenant_id, usage_key, "queued", refresh_held_period=True,
                )
                if usage.sms_source == "queued" and usage.delivery_state != "held":
                    _finish_unsent(job, message, UNCONFIRMED, db=db, now=now)
                    db.commit()
                    continue
                message.status = "sending"
                db.commit()

                attempted = True
                result = await adapter.send(account, command)
                job = _owned_send_job(db, job_id, lease_token)
                if job is None:
                    db.rollback()
                    continue

                if result.status == "success":
                    settle_sms_usage(db, message.tenant_id, usage_key, "accepted")
                    job.status = "SUCCESS"
                    dispatched_now = tenant_now(message.tenant_id, db)
                    job.processed_at = dispatched_now
                    job.lease_token = None
                    job.lease_owner = None
                    job.lease_expires_at = None
                    message.status = result.delivery_status or "sent"
                    message.provider_message_id = result.provider_message_id
                    if message.status in {"sent", "delivered"}:
                        if message.client_request_id:
                            from ...models.notification import NotificationLog

                            db.query(NotificationLog).filter(
                                NotificationLog.dedupe_key == message.client_request_id,
                                NotificationLog.status == "queued",
                            ).update(
                                {
                                    NotificationLog.status: "sent",
                                    NotificationLog.dispatched_at: dispatched_now,
                                },
                                synchronize_session=False,
                            )
                        reconcile_workflow_confirmation_notice(
                            db, message, status=message.status, now=dispatched_now
                        )
                    logger.info(
                        "Dispatched outbound SMS (id=%s, status=%s) via %s",
                        message.id,
                        message.status,
                        account.transport_type,
                    )
                elif not result.retryable:
                    settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                    _finish_unsent(job, message, "SEND_REJECTED", db=db, now=now)
                else:
                    settle_sms_usage(db, message.tenant_id, usage_key, "unknown")
                    _finish_unsent(job, message, UNCONFIRMED, db=db, now=now)

            except (QuotaExceededError, EntitlementRequiredError) as exc:
                db.rollback()
                job = _owned_send_job(db, job_id, lease_token)
                if job is None:
                    db.rollback()
                    continue
                settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                _finish_unsent(
                    job,
                    message,
                    "QUOTA_EXCEEDED" if isinstance(exc, QuotaExceededError) else "ENTITLEMENT_REQUIRED",
                    db=db,
                    now=now,
                )

            except MmsImageOptimizationError as opt_ex:
                db.rollback()
                job = _owned_send_job(db, job_id, lease_token)
                if job is None:
                    db.rollback()
                    continue
                settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                _finish_unsent(job, message, "MmsImageOptimizationError", db=db, now=now)
                logger.error("Non-retryable MMS image optimization failure for SmsOutboundJob %s", job.id)

            except Exception as ex:
                db.rollback()
                job = _owned_send_job(db, job_id, lease_token)
                if job is None:
                    db.rollback()
                    continue
                if attempted:
                    settle_sms_usage(db, message.tenant_id, usage_key, "unknown")
                    _finish_unsent(job, message, UNCONFIRMED, db=db, now=now)
                    db.commit()
                    continue
                job.retry_count += 1
                job.error_log = type(ex).__name__
                job.lease_token = None
                job.lease_owner = None

                if job.retry_count >= (job.max_attempts or 5):
                    settle_sms_usage(db, message.tenant_id, usage_key, "rejected")
                    _finish_unsent(job, message, job.error_log, db=db, now=now)
                    logger.error("Outbound SMS local preparation retries exhausted (job_id=%s)", job.id)
                else:
                    # Return to PENDING with exponential backoff via next_attempt_at
                    backoff_seconds = _RETRY_BACKOFF_SECONDS[
                        min(job.retry_count - 1, len(_RETRY_BACKOFF_SECONDS) - 1)
                    ]
                    job.status = "PENDING"
                    job.lease_expires_at = None
                    job.next_attempt_at = now + timedelta(seconds=backoff_seconds)
                    message.status = "queued"
                    logger.warning(
                        "Temporary failure for SmsOutboundJob %s (attempt %s, backoff %ss): %s",
                        job.id,
                        job.retry_count,
                        backoff_seconds,
                        type(ex).__name__,
                    )

            db.commit()

        if not run_subticks:
            return

        # Reconcile pending android-sms-gateway outbound messages (throttled to ~30s)
        try:
            global _last_delivery_reconcile_check_at
            rec_now = tenant_now(tenant_id, db)
            if (
                _last_delivery_reconcile_check_at is None
                or (rec_now - _last_delivery_reconcile_check_at).total_seconds()
                >= _DELIVERY_RECONCILE_POLL_INTERVAL_SECONDS
            ):
                _last_delivery_reconcile_check_at = rec_now
                await reconcile_pending_android_gateway_messages(db, now=rec_now)
        except Exception as rec_ex:
            logger.error(f"Error in Android gateway delivery reconciliation: {rec_ex}")

        # Run AI jobs processing turn
        try:
            from .ai_orchestrator import process_pending_sms_ai_jobs
            await process_pending_sms_ai_jobs(
                db,
                tenant_id=tenant_id,
                exclude_sandbox=effective_exclude_sandbox,
            )
        except Exception as ai_ex:
            logger.error(f"Error in background AI job execution: {ai_ex}")

        # Run Arrivals v2 lifecycle tick (repeats, follow-ups, end warnings, deferred alarms,
        # debounced waiting concierge, call timeouts, and voice-guard expiry)
        try:
            from .arrival_service import process_arrival_lifecycle_tick
            await process_arrival_lifecycle_tick(
                db,
                tenant_id=tenant_id,
                exclude_sandbox=effective_exclude_sandbox,
            )
        except Exception as arrival_ex:
            logger.error(f"Error in arrival lifecycle tick execution: {arrival_ex}")

        # Run bulk SMS campaign dispatch tick
        try:
            from .bulk_campaign_service import process_bulk_sms_campaigns
            await process_bulk_sms_campaigns(
                db,
                tenant_id=tenant_id,
                exclude_sandbox=effective_exclude_sandbox,
            )
        except Exception as bulk_ex:
            logger.error(f"Error in bulk SMS campaign processing: {bulk_ex}")

        # Run due booking reminder SMS scan (throttled to ~30s)
        try:
            global _last_booking_reminder_check_at
            tick_now = tenant_now(tenant_id, db)
            if (
                _last_booking_reminder_check_at is None
                or (tick_now - _last_booking_reminder_check_at).total_seconds()
                >= _BOOKING_REMINDER_POLL_INTERVAL_SECONDS
            ):
                _last_booking_reminder_check_at = tick_now
                from .booking_notification_service import process_due_booking_reminders
                process_due_booking_reminders(
                    db,
                    now=tick_now,
                    tenant_id=tenant_id,
                    exclude_sandbox=effective_exclude_sandbox,
                )
        except Exception as reminder_ex:
            logger.error(f"Error in booking reminder SMS processing: {reminder_ex}")

        # Run Late-Client Appointment Monitor tick (throttled to ~15s)
        try:
            global _last_appointment_workflow_check_at
            wf_now = tenant_now(tenant_id, db)
            if (
                _last_appointment_workflow_check_at is None
                or (wf_now - _last_appointment_workflow_check_at).total_seconds()
                >= _APPOINTMENT_WORKFLOW_POLL_INTERVAL_SECONDS
            ):
                _last_appointment_workflow_check_at = wf_now
                from ..booking.appointment_workflow_service import (
                    process_appointment_workflow_tick,
                )
                await process_appointment_workflow_tick(
                    db,
                    now=wf_now,
                    tenant_id=tenant_id,
                    exclude_sandbox=effective_exclude_sandbox,
                )
        except Exception as wf_ex:
            logger.error(f"Error in appointment workflow tick execution: {wf_ex}")

        # Run Durable Scheduled Actions tick (throttled to ~15s)
        try:
            global _last_scheduled_action_check_at
            sa_now = tenant_now(tenant_id, db)
            if (
                _last_scheduled_action_check_at is None
                or (sa_now - _last_scheduled_action_check_at).total_seconds()
                >= _SCHEDULED_ACTION_POLL_INTERVAL_SECONDS
            ):
                _last_scheduled_action_check_at = sa_now
                from ..booking.scheduled_action_service import (
                    process_due_scheduled_actions,
                )
                process_due_scheduled_actions(
                    db,
                    now=sa_now,
                    worker_id=_WORKER_LEASE_OWNER,
                    tenant_id=tenant_id,
                    exclude_sandbox=effective_exclude_sandbox,
                )
        except Exception as sa_ex:
            logger.error(f"Error in scheduled action tick execution: {sa_ex}")

    finally:
        if should_close:
            db.close()
