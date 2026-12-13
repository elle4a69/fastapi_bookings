import base64
import logging
import traceback
import uuid
from datetime import datetime, timezone, timedelta
from sqlalchemy.orm import Session
from ...db.database import SessionLocal
from ...models.sms_outbox import SmsOutboundJob
from ...models.sms_account import SmsAccount
from ...models.sms_message import SmsMessage
from ...models.sms_conversation import SmsConversation
from .transports import get_transport_adapter
from .transports.base import OutboundSmsCommand

logger = logging.getLogger(__name__)

_BOOKING_REMINDER_POLL_INTERVAL_SECONDS = 30
_last_booking_reminder_check_at: datetime | None = None
_APPOINTMENT_WORKFLOW_POLL_INTERVAL_SECONDS = 15
_last_appointment_workflow_check_at: datetime | None = None

async def process_pending_sms_outbound_jobs(db: Session = None) -> None:
    """Fetch and process enqueued SMS outbound jobs with lease locking."""
    should_close = False
    if db is None:
        db = SessionLocal()
        should_close = True

    try:
        now = datetime.now(timezone.utc)
        
        # 1. Fetch eligible jobs: PENDING (with no lease or expired lease) or stale PROCESSING (expired lease)
        query = db.query(SmsOutboundJob).filter(
            SmsOutboundJob.status.in_(["PENDING", "PROCESSING"]),
            SmsOutboundJob.retry_count < 5,
            (
                ((SmsOutboundJob.status == "PENDING") & ((SmsOutboundJob.lease_expires_at.is_(None)) | (SmsOutboundJob.lease_expires_at < now))) |
                ((SmsOutboundJob.status == "PROCESSING") & (SmsOutboundJob.lease_expires_at < now))
            )
        ).order_by(SmsOutboundJob.id.asc()).limit(10)

        is_pg = (db.get_bind().dialect.name == "postgresql") if db.get_bind() else False
        if is_pg:
            query = query.with_for_update(skip_locked=True)

        jobs = query.all()

        # 2. Acquire leases for processing (lock database rows atomically)
        leased_jobs = []
        for job in jobs:
            try:
                lease_token = str(uuid.uuid4())
                lease_expires = datetime.now(timezone.utc) + timedelta(minutes=2)
                # Atomically try to update status from PENDING/stale to PROCESSING
                rows_updated = db.query(SmsOutboundJob).filter(
                    SmsOutboundJob.id == job.id,
                    (
                        ((SmsOutboundJob.status == "PENDING") & ((SmsOutboundJob.lease_expires_at.is_(None)) | (SmsOutboundJob.lease_expires_at < now))) |
                        ((SmsOutboundJob.status == "PROCESSING") & (SmsOutboundJob.lease_expires_at < now))
                    )
                ).update({
                    "status": "PROCESSING",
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

            conversation = db.query(SmsConversation).filter(SmsConversation.id == message.conversation_id).first()
            if not conversation:
                logger.error(f"SmsOutboundJob {job.id} message refers to non-existent conversation.")
                job.status = "FAILED"
                job.error_log = "Conversation record missing."
                db.commit()
                continue

            # SMS specific flow requires account
            account = db.query(SmsAccount).filter(SmsAccount.id == job.sms_account_id).first()
            if not account:
                logger.error(f"SmsOutboundJob {job.id} refers to non-existent account.")
                job.status = "FAILED"
                job.lease_token = None
                job.lease_expires_at = None
                job.error_log = "Account record missing."
                db.commit()
                continue

            # Check if account is enabled
            if not account.is_enabled:
                logger.warning(f"SMS Account {account.id} is disabled. Skipping outbound job {job.id}.")
                job.status = "FAILED"
                job.lease_token = None
                job.lease_expires_at = None
                job.error_log = "SMS Account is disabled."
                message.status = "failed"
                db.commit()
                continue

            # Dispatch-time opt-out defense-in-depth re-check (except single statutory STOP confirmation)
            is_opt_out_confirmation = bool(
                message.author_type == "system"
                and (message.ai_metadata or {}).get("opt_out_confirmation")
            )
            if not is_opt_out_confirmation:
                from .bulk_campaign_service import is_phone_opted_out

                if is_phone_opted_out(
                    db,
                    conversation.tenant_id,
                    account.id,
                    conversation.customer_address,
                ):
                    logger.info(
                        "Skipping SmsOutboundJob %s: recipient opted out on account %s.",
                        job.id,
                        account.id,
                    )
                    job.status = "FAILED"
                    job.lease_token = None
                    job.lease_expires_at = None
                    job.error_log = "Recipient opted out of SMS on this account."
                    message.status = "cancelled"
                    db.commit()
                    continue

            # Check rate limits & quiet hours
            from .rate_limit_service import check_rate_limit_and_quiet_hours
            if not check_rate_limit_and_quiet_hours(db, account):
                job.status = "PENDING"
                job.lease_token = None
                job.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=1)
                db.commit()
                continue

            try:
                # Resolve transport adapter
                adapter = get_transport_adapter(account.transport_type)
                
                # Normalize target address
                clean_to = adapter.normalise_address(conversation.customer_address)
                if not clean_to:
                    raise ValueError(f"Invalid customer phone number: {conversation.customer_address}")

                # Prepare command (including optional MMS attachments from ai_metadata)
                raw_attachments = (message.ai_metadata or {}).get("attachments") or []
                attachments = []
                if isinstance(raw_attachments, list):
                    from .operations_service import load_mms_image_bytes

                    for att in raw_attachments:
                        if not isinstance(att, dict):
                            continue
                        if att.get("media_rel_path"):
                            raw_bytes = load_mms_image_bytes(str(att["media_rel_path"]))
                            attachments.append(
                                {
                                    "contentType": str(att.get("content_type") or att.get("contentType") or "image/jpeg"),
                                    "name": str(att.get("filename") or att.get("name") or att["media_rel_path"]),
                                    "data": base64.b64encode(raw_bytes).decode("ascii"),
                                }
                            )
                        elif att.get("data"):
                            attachments.append(att)
                command = OutboundSmsCommand(
                    to=clean_to,
                    body=message.body,
                    # Stable idempotency key across retries
                    idempotency_key=f"outbound-{message.id}",
                    attachments=attachments,
                )

                # Send via transport adapter
                message.status = "sending"
                db.commit()

                result = await adapter.send(account, command)

                if result.status == "success":
                    job.status = "SUCCESS"
                    job.processed_at = datetime.now(timezone.utc)
                    job.lease_token = None
                    job.lease_expires_at = None
                    message.status = "sent"
                    message.provider_message_id = result.provider_message_id
                    logger.info(f"Successfully sent outbound SMS (id={message.id}) via {account.transport_type}")
                elif not result.retryable:
                    job.status = "FAILED"
                    job.lease_token = None
                    job.lease_expires_at = None
                    job.error_log = f"NonRetryableTransportError: {result.error_message} ({result.error_code})"[:200]
                    message.status = "failed"
                    logger.error(
                        "Permanent non-retryable failure for SmsOutboundJob %s (%s): %s",
                        job.id,
                        result.error_code,
                        result.error_message,
                    )
                else:
                    raise RuntimeError(f"Transport send failure: {result.error_message} ({result.error_code})")

            except Exception as ex:
                db.rollback()
                job.retry_count += 1
                job.error_log = f"{type(ex).__name__}: {str(ex)[:200]}"
                job.lease_token = None
                
                if job.retry_count >= 5:
                    job.status = "FAILED"
                    job.lease_expires_at = None
                    message.status = "failed"
                    logger.error(f"Permanent failure for SmsOutboundJob {job.id} (retries exhausted): {ex}")
                else:
                    # Return to PENDING for retry
                    job.status = "PENDING"
                    job.lease_expires_at = None
                    message.status = "queued"
                    logger.warning(f"Temporary failure for SmsOutboundJob {job.id} (attempt {job.retry_count}): {ex}")

            db.commit()

        # Run AI jobs processing turn
        try:
            from .ai_orchestrator import process_pending_sms_ai_jobs
            await process_pending_sms_ai_jobs(db)
        except Exception as ai_ex:
            logger.error(f"Error in background AI job execution: {ai_ex}")

        # Run Arrivals v2 lifecycle tick (repeats, follow-ups, end warnings, deferred alarms,
        # debounced waiting concierge, call timeouts, and voice-guard expiry)
        try:
            from .arrival_service import process_arrival_lifecycle_tick
            await process_arrival_lifecycle_tick(db)
        except Exception as arrival_ex:
            logger.error(f"Error in arrival lifecycle tick execution: {arrival_ex}")

        # Run bulk SMS campaign dispatch tick
        try:
            from .bulk_campaign_service import process_bulk_sms_campaigns
            await process_bulk_sms_campaigns(db)
        except Exception as bulk_ex:
            logger.error(f"Error in bulk SMS campaign processing: {bulk_ex}")

        # Run due booking reminder SMS scan (throttled to ~30s)
        try:
            global _last_booking_reminder_check_at
            tick_now = datetime.now(timezone.utc)
            if (
                _last_booking_reminder_check_at is None
                or (tick_now - _last_booking_reminder_check_at).total_seconds()
                >= _BOOKING_REMINDER_POLL_INTERVAL_SECONDS
            ):
                _last_booking_reminder_check_at = tick_now
                from .booking_notification_service import process_due_booking_reminders
                process_due_booking_reminders(db, now=tick_now)
        except Exception as reminder_ex:
            logger.error(f"Error in booking reminder SMS processing: {reminder_ex}")

        # Run Late-Client Appointment Monitor tick (throttled to ~15s)
        try:
            global _last_appointment_workflow_check_at
            wf_now = datetime.now(timezone.utc)
            if (
                _last_appointment_workflow_check_at is None
                or (wf_now - _last_appointment_workflow_check_at).total_seconds()
                >= _APPOINTMENT_WORKFLOW_POLL_INTERVAL_SECONDS
            ):
                _last_appointment_workflow_check_at = wf_now
                from ..booking.appointment_workflow_service import (
                    process_appointment_workflow_tick,
                )
                await process_appointment_workflow_tick(db, now=wf_now)
        except Exception as wf_ex:
            logger.error(f"Error in appointment workflow tick execution: {wf_ex}")

    finally:
        if should_close:
            db.close()
