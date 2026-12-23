"""Tenant-safe staff operations for the native SMS workspace.

The functions in this module deliberately keep customer message content out of
structural audit events.  Message and note bodies remain in their authoritative
tables, while events record who performed an action and which record changed.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import os
from pathlib import Path
from typing import Any, Iterable, Optional, Tuple
import uuid

from sqlalchemy.orm import Session

from ...models.sms_account import SmsAccount
from ...models.sms_conversation import SmsConversation
from ...models.sms_message import SmsMessage
from ...models.sms_outbox import SmsAiJob, SmsConversationEvent, SmsNote, SmsOutboundJob


class SmsOperationConflict(ValueError):
    """Raised when an operation is valid syntactically but unsafe in state."""


class MmsImageOptimizationError(ValueError):
    """Raised when an outbound MMS image attachment is corrupt or cannot be compressed within carrier limits."""


def get_scoped_conversation(
    db: Session,
    *,
    tenant_id: int,
    conversation_id: int,
    include_deleted: bool = False,
) -> SmsConversation | None:
    """Return a tenant-owned conversation with a consistent line binding.

    Historical system conversations may have no SMS account.  When a line is
    present, its tenant and provider must match the conversation before staff
    actions are allowed.
    """

    query = db.query(SmsConversation).filter(
        SmsConversation.id == conversation_id,
        SmsConversation.tenant_id == tenant_id,
    )
    if not include_deleted:
        query = query.filter(SmsConversation.deleted_at.is_(None))
    conversation = query.first()
    if conversation is None or conversation.sms_account_id is None:
        return conversation

    account = (
        db.query(SmsAccount)
        .filter(
            SmsAccount.id == conversation.sms_account_id,
            SmsAccount.tenant_id == tenant_id,
            SmsAccount.provider_id == conversation.provider_id,
        )
        .first()
    )
    return conversation if account is not None else None


def get_scoped_account(
    db: Session,
    *,
    conversation: SmsConversation,
    require_enabled: bool = False,
) -> SmsAccount | None:
    if conversation.sms_account_id is None:
        return None
    query = db.query(SmsAccount).filter(
        SmsAccount.id == conversation.sms_account_id,
        SmsAccount.tenant_id == conversation.tenant_id,
        SmsAccount.provider_id == conversation.provider_id,
    )
    if require_enabled:
        query = query.filter(SmsAccount.is_enabled.is_(True))
    return query.first()


def cancel_pending_ai_jobs(db: Session, conversation_id: int) -> int:
    return (
        db.query(SmsAiJob)
        .filter(
            SmsAiJob.conversation_id == conversation_id,
            SmsAiJob.status == "PENDING",
        )
        .update({"status": "CANCELLED"}, synchronize_session=False)
    )


def record_event(
    db: Session,
    *,
    conversation_id: int,
    event_type: str,
    actor_id: int | None,
    metadata: dict[str, Any] | None = None,
    tenant_id: int | None = None,
) -> SmsConversationEvent:
    structural_meta: dict[str, Any] = {"actor_id": actor_id}
    if metadata:
        structural_meta.update(metadata)
    resolved_tenant_id = tenant_id
    if resolved_tenant_id is None:
        row = (
            db.query(SmsConversation.tenant_id)
            .filter(SmsConversation.id == conversation_id)
            .first()
        )
        if row is not None:
            resolved_tenant_id = row[0]
    event = SmsConversationEvent(
        tenant_id=resolved_tenant_id,
        conversation_id=conversation_id,
        type=event_type,
        meta=structural_meta,
    )
    db.add(event)
    return event


def transition_conversation(
    db: Session,
    *,
    conversation: SmsConversation,
    action: str,
    actor_id: int,
    reason: str | None = None,
) -> SmsConversation:
    """Apply a guarded lifecycle transition and append an audit event."""

    previous_state = conversation.state
    metadata: dict[str, Any] = {"from_state": previous_state}
    if reason:
        metadata["reason"] = reason.strip()

    if action == "takeover":
        conversation.state = "taken-over"
        conversation.ai_enabled = False
        cancel_pending_ai_jobs(db, conversation.id)
    elif action == "escalate":
        if not reason or not reason.strip():
            raise SmsOperationConflict("An escalation reason is required.")
        conversation.state = "escalated"
        conversation.ai_enabled = False
        cancel_pending_ai_jobs(db, conversation.id)
    elif action == "resolve":
        if not reason or not reason.strip():
            raise SmsOperationConflict("A resolution note is required.")
        conversation.state = "resolved"
        conversation.ai_enabled = False
        cancel_pending_ai_jobs(db, conversation.id)
    elif action == "release":
        if conversation.is_blocked:
            raise SmsOperationConflict("Blocked conversations cannot be released to automation.")
        if conversation.state not in {"taken-over", "paused"}:
            raise SmsOperationConflict(
                "Only paused or taken-over conversations can be released to automation."
            )
        account = get_scoped_account(db, conversation=conversation, require_enabled=True)
        if account is None or not account.ai_enabled or account.ai_mode not in {"draft", "autopilot"}:
            raise SmsOperationConflict("The bound SMS line is not enabled for AI handling.")
        conversation.state = "auto-reply"
        conversation.ai_enabled = True
    elif action == "clear_review":
        if conversation.state == "needs-review":
            conversation.state = "paused"
    else:
        raise SmsOperationConflict("Unsupported conversation transition.")

    metadata["to_state"] = conversation.state
    record_event(
        db,
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        event_type=f"conversation_{action}",
        actor_id=actor_id,
        metadata=metadata,
    )
    return conversation


def scoped_drafts(
    db: Session,
    *,
    tenant_id: int,
    message_ids: Iterable[int],
) -> list[SmsMessage]:
    ids = list(dict.fromkeys(message_ids))
    if not ids:
        return []
    return (
        db.query(SmsMessage)
        .join(SmsConversation, SmsConversation.id == SmsMessage.conversation_id)
        .filter(
            SmsMessage.id.in_(ids),
            SmsMessage.tenant_id == tenant_id,
            SmsConversation.tenant_id == tenant_id,
            SmsMessage.status == "draft",
        )
        .all()
    )


def timeline_items(db: Session, conversation: SmsConversation) -> list[dict[str, Any]]:
    """Build the staff timeline without returning unsafe event payload copies."""

    items: list[dict[str, Any]] = []
    messages = (
        db.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conversation.id,
            SmsMessage.tenant_id == conversation.tenant_id,
            SmsMessage.provider_id == conversation.provider_id,
            SmsMessage.sms_account_id == conversation.sms_account_id,
        )
        .all()
    )
    outbound_ids = [m.id for m in messages if m.direction == "outbound"]
    latest_job_by_msg: dict[int, SmsOutboundJob] = {}
    if outbound_ids:
        jobs = (
            db.query(SmsOutboundJob)
            .filter(SmsOutboundJob.message_id.in_(outbound_ids))
            .order_by(SmsOutboundJob.id.desc())
            .all()
        )
        for job in jobs:
            if job.message_id not in latest_job_by_msg:
                latest_job_by_msg[job.message_id] = job

    for message in messages:
        raw_meta = message.ai_metadata if isinstance(message.ai_metadata, dict) else {}
        attachments_meta = []
        raw_attachments = raw_meta.get("attachments")
        if isinstance(raw_attachments, list):
            for att in raw_attachments:
                if isinstance(att, dict):
                    attachments_meta.append(
                        {
                            "content_type": att.get("content_type") or att.get("contentType"),
                            "filename": att.get("filename") or att.get("name"),
                            "size_bytes": att.get("size_bytes"),
                            "media_url": f"/api/admin/sms/conversations/{conversation.id}/messages/{message.id}/media",
                        }
                    )
        latest_job = latest_job_by_msg.get(message.id)
        error_message = raw_meta.get("delivery_error")
        if not error_message and latest_job and message.status in {"failed", "stalled"}:
            error_message = latest_job.error_log
        items.append(
            {
                "kind": "message",
                "id": message.id,
                "occurred_at": message.occurred_at,
                "body": message.body,
                "direction": message.direction,
                "author_type": message.author_type,
                "status": message.status,
                "error_message": error_message,
                "outbound_job_id": latest_job.id if latest_job else None,
                "attachments": attachments_meta if attachments_meta else None,
            }
        )

    notes = db.query(SmsNote).filter(SmsNote.conversation_id == conversation.id).all()
    for note in notes:
        items.append(
            {
                "kind": "internal_note",
                "id": note.id,
                "occurred_at": note.created_at,
                "body": note.text,
                "author_id": note.author_id,
            }
        )

    safe_meta_keys = {
        "actor_id",
        "message_id",
        "note_id",
        "from_state",
        "to_state",
        "trigger",
        "reason",
        "corrected_wording",
        "contains_dynamic_facts",
        "discarded_count",
        "ai_mode",
        "requires_review",
        "ai_enabled",
        "is_pinned",
        "is_blocked",
        "state",
    }
    events = (
        db.query(SmsConversationEvent)
        .filter(SmsConversationEvent.conversation_id == conversation.id)
        .all()
    )
    for event in events:
        raw_meta = event.meta if isinstance(event.meta, dict) else {}
        items.append(
            {
                "kind": "event",
                "id": event.id,
                "occurred_at": event.created_at,
                "event_type": event.type,
                "meta": {key: raw_meta[key] for key in safe_meta_keys if key in raw_meta},
            }
        )

    floor = datetime.min.replace(tzinfo=timezone.utc)
    items.sort(key=lambda item: (item.get("occurred_at") or floor, item["kind"], item["id"]))
    return items


# ===========================================================================
# Soft-Delete, Catch-Up & MMS Media Storage Helpers (Port 1A)
# ===========================================================================

MMS_MAX_BYTES = 5 * 1024 * 1024  # 5 MB upload limit
MMS_DELIVERY_MAX_BYTES = 850 * 1024  # 850 KB carrier delivery ceiling
DEFAULT_CATCH_UP_LOOKBACK_DAYS = 30


def soft_delete_conversation(
    db: Session,
    *,
    conversation: SmsConversation,
    actor_id: int,
) -> SmsConversation:
    """Soft-delete a conversation, cancel pending AI jobs, and record audit event."""
    now = datetime.now(timezone.utc)
    conversation.deleted_at = now
    cancel_pending_ai_jobs(db, conversation.id)
    record_event(
        db,
        tenant_id=conversation.tenant_id,
        conversation_id=conversation.id,
        event_type="conversation_soft_deleted",
        actor_id=actor_id,
        metadata={"deleted_at": now.isoformat()},
    )
    return conversation


def list_catch_up_candidates(
    db: Session,
    *,
    tenant_id: int,
    sms_account_id: Optional[int] = None,
) -> list[tuple[SmsConversation, SmsMessage, SmsAccount]]:
    """Return unanswered recent conversations eligible for Catch-up, ordered oldest-first."""
    now = datetime.now(timezone.utc)
    query = (
        db.query(SmsConversation, SmsAccount)
        .join(SmsAccount, SmsAccount.id == SmsConversation.sms_account_id)
        .filter(
            SmsConversation.tenant_id == tenant_id,
            SmsConversation.deleted_at.is_(None),
            SmsConversation.is_blocked.is_(False),
            SmsConversation.ai_enabled.is_(True),
            SmsConversation.state == "auto-reply",
            SmsAccount.tenant_id == tenant_id,
            SmsAccount.is_enabled.is_(True),
            SmsAccount.ai_enabled.is_(True),
            SmsAccount.ai_mode == "autopilot",
        )
    )
    if sms_account_id is not None:
        query = query.filter(SmsConversation.sms_account_id == sms_account_id)

    candidates: list[tuple[SmsConversation, SmsMessage, SmsAccount]] = []
    for conv, account in query.all():
        cutoff_days = max(1, int(getattr(account, "catchup_cutoff_days", None) or DEFAULT_CATCH_UP_LOOKBACK_DAYS))
        cutoff = now - timedelta(days=cutoff_days)

        latest_msg = (
            db.query(SmsMessage)
            .filter(
                SmsMessage.conversation_id == conv.id,
                SmsMessage.tenant_id == tenant_id,
                SmsMessage.status.notin_(("failed", "discarded", "cancelled")),
            )
            .order_by(SmsMessage.occurred_at.desc(), SmsMessage.id.desc())
            .first()
        )
        if latest_msg is None or latest_msg.direction != "inbound":
            continue

        msg_time = latest_msg.occurred_at or latest_msg.received_at
        if msg_time is not None:
            if msg_time.tzinfo is None:
                msg_time = msg_time.replace(tzinfo=timezone.utc)
            if msg_time < cutoff:
                continue

        candidates.append((conv, latest_msg, account))

    floor = datetime.min.replace(tzinfo=timezone.utc)
    candidates.sort(
        key=lambda item: (
            (item[1].occurred_at.replace(tzinfo=timezone.utc) if item[1].occurred_at and item[1].occurred_at.tzinfo is None else (item[1].occurred_at or floor)),
            item[1].id,
        )
    )
    return candidates


def find_oldest_catch_up_candidate(
    db: Session,
    *,
    tenant_id: int,
    sms_account_id: Optional[int] = None,
) -> Optional[tuple[SmsConversation, SmsMessage, SmsAccount]]:
    candidates = list_catch_up_candidates(
        db, tenant_id=tenant_id, sms_account_id=sms_account_id
    )
    return candidates[0] if candidates else None


def get_mms_media_dir() -> Path:
    """Return the configured persistent directory for validated MMS images."""
    configured = (os.getenv("MMS_MEDIA_DIR") or "").strip()
    if configured:
        base = Path(configured)
    else:
        base = Path("data") / "mms_media"
    base.mkdir(parents=True, exist_ok=True)
    return base.resolve()


def detect_mms_image_type(data: bytes) -> Optional[Tuple[str, str]]:
    """Validate image magic bytes and return (content_type, ext) or None."""
    if not data or len(data) < 12:
        return None
    if data[:3] == b"\xff\xd8\xff":
        return ("image/jpeg", "jpg")
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ("image/png", "png")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("image/webp", "webp")
    return None


def validate_and_save_mms_image(
    data: bytes,
    *,
    max_bytes: Optional[int] = None,
) -> dict[str, Any]:
    """Validate MMS image size (<=max_bytes, default 5MB) and magic bytes, persist under UUID filename."""
    limit = int(max_bytes) if max_bytes is not None else MMS_MAX_BYTES
    if not data:
        raise ValueError("MMS image file is empty.")
    if len(data) > limit:
        mb_label = f"{limit / (1024 * 1024):.1f}".rstrip("0").rstrip(".")
        raise OverflowError(f"MMS image must be no larger than {mb_label} MB.")
    detected = detect_mms_image_type(data)
    if detected is None:
        raise ValueError("Unsupported MMS image format. Only JPEG, PNG, and WebP images are allowed.")

    content_type, ext = detected
    base_dir = get_mms_media_dir()
    filename = f"{uuid.uuid4().hex}.{ext}"
    target_path = (base_dir / filename).resolve()
    if not target_path.is_relative_to(base_dir):
        raise ValueError("Invalid MMS media path.")

    target_path.write_bytes(data)
    return {
        "media_rel_path": filename,
        "content_type": content_type,
        "filename": filename,
        "size_bytes": len(data),
    }


def resolve_mms_media_path(media_rel_path: str) -> Path:
    """Safely resolve a stored relative MMS filename within get_mms_media_dir()."""
    rel = (media_rel_path or "").strip()
    if not rel or "/" in rel or "\\" in rel or ".." in rel:
        raise ValueError("Invalid MMS media filename.")
    base_dir = get_mms_media_dir()
    target_path = (base_dir / rel).resolve()
    if not target_path.is_relative_to(base_dir):
        raise ValueError("MMS media path escapes storage root.")
    return target_path


def load_mms_image_bytes(media_rel_path: str) -> bytes:
    """Read validated MMS image bytes from the persistent media directory."""
    target_path = resolve_mms_media_path(media_rel_path)
    if not target_path.is_file():
        raise FileNotFoundError(f"MMS media file not found: {media_rel_path}")
    return target_path.read_bytes()


def optimize_mms_image_attachment(
    raw_bytes: bytes,
    *,
    content_type: str = "image/jpeg",
    filename: str = "attachment.jpg",
    max_bytes: int = MMS_DELIVERY_MAX_BYTES,
) -> dict[str, Any]:
    """Validate and compress an outbound MMS image to <= max_bytes (default 850 KB).

    Fails closed with MmsImageOptimizationError if the image is corrupt or cannot fit
    within max_bytes — never returns an oversized uncompressed payload.
    """
    if not raw_bytes:
        raise MmsImageOptimizationError("MMS image attachment is empty.")

    from PIL import Image, ImageOps

    try:
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            opened.load()
            img = ImageOps.exif_transpose(opened)
            img.load()
    except Exception as exc:
        raise MmsImageOptimizationError(
            f"Invalid or corrupt MMS image attachment: {type(exc).__name__}"
        ) from exc

    stem = Path(filename or "attachment").stem or "attachment"

    if len(raw_bytes) <= max_bytes:
        return {
            "contentType": content_type or "image/jpeg",
            "name": filename or f"{stem}.jpg",
            "bytes": raw_bytes,
            "size_bytes": len(raw_bytes),
        }

    # Normalize to RGB (compositing alpha over white background for JPEG compatibility)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        rgb_img = bg
    elif img.mode != "RGB":
        rgb_img = img.convert("RGB")
    else:
        rgb_img = img

    # JPEG dimension + quality cascade
    for max_dim in (1600, 1280, 1024, 800, 640, 480):
        candidate = rgb_img.copy()
        if max(candidate.size) > max_dim:
            candidate.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        for quality in (82, 72, 62, 52, 42, 32):
            buf = io.BytesIO()
            candidate.save(buf, format="JPEG", quality=quality, optimize=True, progressive=True)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return {
                    "contentType": "image/jpeg",
                    "name": f"{stem}.jpg",
                    "bytes": data,
                    "size_bytes": len(data),
                }

    # WebP fallback cascade for high-entropy images
    for max_dim in (800, 640, 480, 360):
        candidate = rgb_img.copy()
        if max(candidate.size) > max_dim:
            candidate.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        for quality in (70, 55, 40, 28):
            buf = io.BytesIO()
            candidate.save(buf, format="WEBP", quality=quality, method=4)
            data = buf.getvalue()
            if len(data) <= max_bytes:
                return {
                    "contentType": "image/webp",
                    "name": f"{stem}.webp",
                    "bytes": data,
                    "size_bytes": len(data),
                }

    raise MmsImageOptimizationError(
        f"Unable to compress MMS image within {max_bytes} bytes."
    )
