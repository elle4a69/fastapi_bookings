"""Tenant-scoped operational settings, WebRTC ICE builder, phone redaction, and blocked contacts."""

from __future__ import annotations

from datetime import datetime, time as dt_time, timedelta, timezone
import json
import logging
import re
from typing import Any, Optional
from urllib.parse import urlparse
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...core.config import settings
from ...models.booking import Booking
from ...models.bulk_sms import SmsOptOut
from ...models.client import Client
from ...models.operational_settings import AiPhotoAsset, TenantOperationalSettings
from ...models.schedule import ProviderSpecialDay, ProviderWorkDay
from ...models.sms_conversation import SmsConversation
from ...models.tenant import Tenant
from .arrival_event_broker import arrival_event_broker
from .operations_service import (
    resolve_mms_media_path,
    validate_and_save_mms_image,
)

logger = logging.getLogger(__name__)

DEFAULT_STUN_URLS: list[str] = [
    "stun:stun.l.google.com:19302",
    "stun:stun.cloudflare.com:3478",
]

DEFAULT_ARRIVAL_SMS_KEYWORDS: list[str] = ["arrived", "here", "outside", "lobby"]

DEFAULT_VOICE_TRIGGER_PHRASE = "emergency"
DEFAULT_VOICE_TRIGGER_MESSAGE_1 = (
    "Your current location and request for assistance has been sent to Police."
)
DEFAULT_VOICE_TRIGGER_MESSAGE_2 = "Monitoring continues. Help is on the way."

DEFAULT_ARRIVAL_WELCOME_MESSAGE = (
    "You'll receive instructions to find my apartment. "
    "I'll send instructions here, so don't close this window."
)

DEFAULT_ARRIVAL_QUICK_REPLIES: list[dict[str, Any]] = [
    {"slot": 0, "label": "5min", "message": "Give me 5 mins, won't be long!"},
    {"slot": 1, "label": "10min", "message": "Give me 10 mins, won't be long!"},
    {
        "slot": 2,
        "label": "15min",
        "message": "Running 15 mins behind, thanks for waiting!",
    },
    {"slot": 3, "label": "I'm ready", "message": "I'm ready for you now, come on up!"},
    {"slot": 4, "label": "Door", "message": "Come to the front door and head inside."},
    {
        "slot": 5,
        "label": "Call me",
        "message": "All set, tap Call or message me when you're at the door.",
    },
]

# Non-phone tokens preserved before phone scrubbing (UUIDs, ISO dates/datetimes, arrival shortlinks)
_PRESERVE_TOKEN_RE = re.compile(
    r"(?:"
    r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"
    r"|\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?\b"
    r"|/[ac]/[0-9A-Za-z]{6,17}\b"
    r")"
)

# Phone patterns: E.164 (+...), 00-prefixed intl, AU 61..., AU 02/03/04/07/08..., and 8-15 digit sequences
_PHONE_PATTERNS = (
    re.compile(r"(?<![A-Za-z0-9_])\+[1-9](?:[\s().-]*\d){6,14}(?![A-Za-z0-9_])"),
    re.compile(r"(?<![A-Za-z0-9_])00[1-9](?:[\s().-]*\d){6,14}(?![A-Za-z0-9_])"),
    re.compile(
        r"(?<![A-Za-z0-9_])61[\s().-]*0?[23478](?:[\s().-]*\d){8}(?![A-Za-z0-9_])"
    ),
    re.compile(
        r"(?<![A-Za-z0-9_])\(?0[23478]\)?(?:[\s().-]*\d){8}(?![A-Za-z0-9_])"
    ),
    re.compile(
        r"(?<![A-Za-z0-9+/=_-])(?:\(\d{2,4}\)[\s.-]*)?\d(?:[\s.-]?\d){7,14}(?![A-Za-z0-9+/=_-])"
    ),
)

_FORBIDDEN_MOBILE_KEYS = frozenset(
    {
        "customerPhone",
        "customer_phone",
        "customer_address",
        "phone",
        "notes",
        "threadId",
        "thread_id",
        "smsAccountKey",
        "sms_account_key",
    }
)


def redact_phone_numbers(text: Optional[str]) -> str:
    """Scrub Australian, E.164, and international phone patterns from text."""
    if not text:
        return ""
    raw = str(text)
    preserved: list[str] = []

    def _keep(match: re.Match[str]) -> str:
        idx = len(preserved)
        preserved.append(match.group(0))
        return f"\x00KEEP{idx}\x00"

    masked = _PRESERVE_TOKEN_RE.sub(_keep, raw)
    for pattern in _PHONE_PATTERNS:
        masked = pattern.sub("[redacted-phone]", masked)

    for idx, token in enumerate(preserved):
        masked = masked.replace(f"\x00KEEP{idx}\x00", token)
    return masked


def sanitize_mobile_payload(value: Any) -> Any:
    """Recursively strip forbidden PII keys and scrub phone numbers from all strings."""
    if isinstance(value, str):
        return redact_phone_numbers(value)
    if isinstance(value, list):
        return [sanitize_mobile_payload(item) for item in value]
    if isinstance(value, tuple):
        return [sanitize_mobile_payload(item) for item in value]
    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            if str(k) in _FORBIDDEN_MOBILE_KEYS:
                continue
            cleaned[str(k)] = sanitize_mobile_payload(v)
        return cleaned
    return value


def _split_csv_urls(raw: Optional[str]) -> list[str]:
    if not raw:
        return []
    return [item.strip() for item in str(raw).split(",") if item.strip()]


def _clean_string_list(values: Any, *, max_items: int = 50) -> list[str]:
    if not isinstance(values, list):
        return []
    seen: dict[str, None] = {}
    for item in values:
        text = str(item or "").strip()
        if text and text not in seen:
            seen[text] = None
            if len(seen) >= max_items:
                break
    return list(seen.keys())


def validate_voice_trigger_settings(
    enabled: Any,
    phrase: Any,
    message1: Any,
    message2: Any,
) -> tuple[bool, str, str, str]:
    """Validate and normalize voice-activated deterrence alert settings."""
    enabled_bool = bool(enabled)
    clean_phrase = str(phrase if phrase is not None else "").strip()
    clean_msg1 = str(message1 if message1 is not None else "").strip()
    clean_msg2 = str(message2 if message2 is not None else "").strip()

    if enabled_bool:
        if len(clean_phrase) < 3 or len(clean_phrase) > 100:
            raise ValueError(
                "voiceTriggerPhrase must be between 3 and 100 characters when voice trigger is enabled."
            )
    else:
        if not clean_phrase:
            clean_phrase = DEFAULT_VOICE_TRIGGER_PHRASE
        elif len(clean_phrase) > 100:
            raise ValueError("voiceTriggerPhrase must be 100 characters or fewer.")

    if not clean_msg1 or len(clean_msg1) > 300:
        raise ValueError("voiceTriggerMessage1 must be between 1 and 300 characters.")
    if not clean_msg2 or len(clean_msg2) > 300:
        raise ValueError("voiceTriggerMessage2 must be between 1 and 300 characters.")

    return enabled_bool, clean_phrase, clean_msg1, clean_msg2


def normalize_quick_replies(raw: Any) -> list[dict[str, Any]]:
    """Normalize arrival quick replies to 6 canonical slots (0..5)."""
    slots: dict[int, dict[str, Any]] = {
        item["slot"]: dict(item) for item in DEFAULT_ARRIVAL_QUICK_REPLIES
    }
    if isinstance(raw, list):
        for idx, entry in enumerate(raw):
            if not isinstance(entry, dict):
                continue
            raw_slot = entry.get("slot", idx)
            if (
                isinstance(raw_slot, bool)
                or not isinstance(raw_slot, int)
                or not (0 <= raw_slot < 6)
            ):
                continue
            raw_label = entry.get("label")
            raw_message = entry.get("message")
            if not isinstance(raw_label, str) or not isinstance(raw_message, str):
                continue
            label = raw_label.strip()
            message = raw_message.strip()
            if not label or len(label) > 20 or not message or len(message) > 2000:
                continue
            normalized_entry: dict[str, Any] = {
                "slot": raw_slot,
                "label": label,
                "message": message,
            }
            img_rel = entry.get("image_rel_path")
            if isinstance(img_rel, str) and img_rel.strip():
                normalized_entry["image_rel_path"] = img_rel.strip()
            slots[raw_slot] = normalized_entry

    return [dict(slots[i]) for i in range(6)]


def validate_quick_replies_strict(
    items: Any, *, existing: Optional[list[dict[str, Any]]] = None
) -> list[dict[str, Any]]:
    """Strictly validate a 6-slot arrival quick-reply update, preserving existing image_rel_path."""
    if not isinstance(items, list) or len(items) != 6:
        raise ValueError("arrival_quick_replies must be a list of exactly 6 items.")

    existing_by_slot: dict[int, dict[str, Any]] = {}
    if existing:
        for item in normalize_quick_replies(existing):
            existing_by_slot[item["slot"]] = item

    slots: dict[int, dict[str, Any]] = {}
    for idx, entry in enumerate(items):
        if not isinstance(entry, dict):
            raise ValueError(f"Quick reply at index {idx} must be an object.")
        raw_slot = entry.get("slot", idx)
        if (
            isinstance(raw_slot, bool)
            or not isinstance(raw_slot, int)
            or not (0 <= raw_slot < 6)
        ):
            raise ValueError(
                f"Quick reply slot must be an integer between 0 and 5 (got {raw_slot!r})."
            )
        if raw_slot in slots:
            raise ValueError(f"Duplicate quick reply slot {raw_slot}.")

        raw_label = entry.get("label")
        raw_message = entry.get("message")
        if not isinstance(raw_label, str) or not isinstance(raw_message, str):
            raise ValueError(
                f"Quick reply slot {raw_slot} requires string label and message."
            )
        label = raw_label.strip()
        message = raw_message.strip()
        if not label:
            raise ValueError(f"Quick reply slot {raw_slot} label cannot be empty.")
        if len(label) > 20:
            raise ValueError(
                f"Quick reply slot {raw_slot} label must be 20 characters or fewer."
            )
        if not message:
            raise ValueError(f"Quick reply slot {raw_slot} message cannot be empty.")
        if len(message) > 2000:
            raise ValueError(
                f"Quick reply slot {raw_slot} message must be 2000 characters or fewer."
            )

        out: dict[str, Any] = {"slot": raw_slot, "label": label, "message": message}
        prev = existing_by_slot.get(raw_slot)
        if prev and prev.get("image_rel_path"):
            out["image_rel_path"] = prev["image_rel_path"]
        slots[raw_slot] = out

    return [dict(slots[i]) for i in range(6)]


def get_or_create_operational_settings(
    db: Session, tenant_id: int
) -> TenantOperationalSettings:
    """Lazy-create and return the authoritative TenantOperationalSettings row for a tenant."""
    row = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == tenant_id)
        .first()
    )
    if row is not None:
        return row

    row = TenantOperationalSettings(
        tenant_id=tenant_id,
        arrival_quick_replies_json=[dict(item) for item in DEFAULT_ARRIVAL_QUICK_REPLIES],
        arrival_trigger_sms_numbers_json=[],
        arrival_trigger_sms_keywords_json=list(DEFAULT_ARRIVAL_SMS_KEYWORDS),
        webrtc_stun_urls_json=_split_csv_urls(settings.WEBRTC_STUN_URLS)
        or list(DEFAULT_STUN_URLS),
        webrtc_turn_urls_json=_split_csv_urls(settings.WEBRTC_TURN_URLS),
        webrtc_turn_username=settings.WEBRTC_TURN_USERNAME.strip(),
        webrtc_turn_password="",
        webrtc_force_relay=bool(settings.WEBRTC_FORCE_RELAY),
        config_version=1,
    )
    try:
        with db.begin_nested():
            db.add(row)
            db.flush()
    except IntegrityError:
        row = (
            db.query(TenantOperationalSettings)
            .filter(TenantOperationalSettings.tenant_id == tenant_id)
            .first()
        )
        if row is None:
            raise
    return row


def build_webrtc_ice_servers(
    cfg: Optional[TenantOperationalSettings] = None,
) -> list[dict[str, Any]]:
    """Build standard RTCIceServer entries from tenant settings and WEBRTC_* env vars,
    falling back to ARRIVAL_WEBRTC_ICE_SERVERS_JSON when configured.
    """
    tenant_stun = (
        _clean_string_list(cfg.webrtc_stun_urls_json, max_items=20)
        if cfg is not None
        else []
    )
    tenant_turn = (
        _clean_string_list(cfg.webrtc_turn_urls_json, max_items=20)
        if cfg is not None
        else []
    )
    env_stun = _split_csv_urls(settings.WEBRTC_STUN_URLS)
    env_turn = _split_csv_urls(settings.WEBRTC_TURN_URLS)

    turn_urls = tenant_turn or env_turn
    turn_username = (
        (cfg.webrtc_turn_username.strip() if cfg and cfg.webrtc_turn_username else "")
        or settings.WEBRTC_TURN_USERNAME.strip()
    )
    turn_password = (
        (cfg.webrtc_turn_password.strip() if cfg and cfg.webrtc_turn_password else "")
        or settings.WEBRTC_TURN_PASSWORD.strip()
    )

    # If no TURN is configured via tenant/WEBRTC_* env and ARRIVAL_WEBRTC_ICE_SERVERS_JSON is provided,
    # honour the legacy JSON array fallback.
    raw_json = (settings.ARRIVAL_WEBRTC_ICE_SERVERS_JSON or "").strip()
    if not turn_urls and not env_stun and raw_json:
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                valid_entries = [
                    item for item in parsed if isinstance(item, dict) and item.get("urls")
                ]
                if valid_entries:
                    return valid_entries
        except ValueError:
            logger.error("Invalid ARRIVAL_WEBRTC_ICE_SERVERS_JSON configuration")

    stun_urls = tenant_stun or env_stun or list(DEFAULT_STUN_URLS)
    servers: list[dict[str, Any]] = []
    if stun_urls:
        servers.append({"urls": stun_urls})
    if turn_urls:
        turn_entry: dict[str, Any] = {"urls": turn_urls}
        if turn_username:
            turn_entry["username"] = turn_username
        if turn_password:
            turn_entry["credential"] = turn_password
        servers.append(turn_entry)
    return servers


def _public_quick_reply_view(item: dict[str, Any]) -> dict[str, Any]:
    slot = int(item["slot"])
    rel_path = item.get("image_rel_path")
    has_image = False
    image_url: Optional[str] = None
    if isinstance(rel_path, str) and rel_path.strip():
        try:
            if resolve_mms_media_path(rel_path).is_file():
                has_image = True
                image_url = f"/api/admin/operational-settings/quick-replies/{slot}/image"
        except ValueError:
            has_image = False
    result: dict[str, Any] = {
        "slot": slot,
        "label": item["label"],
        "message": item["message"],
        "has_image": has_image,
        "image_url": image_url,
    }
    return result


def serialize_operational_settings(row: TenantOperationalSettings) -> dict[str, Any]:
    """Return an admin-safe view of TenantOperationalSettings (NEVER exposes TURN password)."""
    stun_urls = (
        _clean_string_list(row.webrtc_stun_urls_json, max_items=20)
        or _split_csv_urls(settings.WEBRTC_STUN_URLS)
        or list(DEFAULT_STUN_URLS)
    )
    turn_urls = _clean_string_list(row.webrtc_turn_urls_json, max_items=20) or _split_csv_urls(
        settings.WEBRTC_TURN_URLS
    )
    turn_username = (row.webrtc_turn_username or "").strip() or settings.WEBRTC_TURN_USERNAME.strip()
    has_turn_password = bool(
        (row.webrtc_turn_password or "").strip() or settings.WEBRTC_TURN_PASSWORD.strip()
    )

    has_parking_image = False
    parking_image_url: Optional[str] = None
    if row.arrival_parking_image_rel_path:
        try:
            if resolve_mms_media_path(row.arrival_parking_image_rel_path).is_file():
                has_parking_image = True
                parking_image_url = "/api/admin/operational-settings/parking-image"
        except ValueError:
            has_parking_image = False

    normalized_replies = normalize_quick_replies(row.arrival_quick_replies_json)
    return {
        "tenant_id": row.tenant_id,
        "arrival_window_before_minutes": int(row.arrival_window_before_minutes),
        "arrival_window_after_minutes": int(row.arrival_window_after_minutes),
        "client_manage_cutoff_minutes": int(row.client_manage_cutoff_minutes),
        "voice_call_enabled": bool(row.voice_call_enabled),
        "arrival_chat_enabled": bool(row.arrival_chat_enabled),
        "allow_call_before_checkin": bool(row.allow_call_before_checkin),
        "require_checkin_for_chat_and_call": bool(row.require_checkin_for_chat_and_call),
        "arrival_address": row.arrival_address or "",
        "arrival_parking_instructions": row.arrival_parking_instructions or "",
        "has_parking_image": has_parking_image,
        "parking_image_url": parking_image_url,
        "arrival_google_maps_url": row.arrival_google_maps_url or "",
        "arrival_welcome_message": row.arrival_welcome_message or "",
        "arrival_quick_replies": [_public_quick_reply_view(item) for item in normalized_replies],
        "arrival_trigger_sms_numbers": _clean_string_list(row.arrival_trigger_sms_numbers_json),
        "arrival_trigger_sms_keywords": _clean_string_list(row.arrival_trigger_sms_keywords_json),
        "new_booking_chime_count": int(row.new_booking_chime_count),
        "webrtc_stun_urls": stun_urls,
        "webrtc_turn_urls": turn_urls,
        "webrtc_turn_username": turn_username,
        "has_webrtc_turn_password": has_turn_password,
        "webrtc_force_relay": bool(row.webrtc_force_relay),
        "voice_trigger_enabled": bool(row.voice_trigger_enabled),
        "voice_trigger_phrase": row.voice_trigger_phrase or DEFAULT_VOICE_TRIGGER_PHRASE,
        "voice_trigger_message_1": row.voice_trigger_message_1 or DEFAULT_VOICE_TRIGGER_MESSAGE_1,
        "voice_trigger_message_2": row.voice_trigger_message_2 or DEFAULT_VOICE_TRIGGER_MESSAGE_2,
        "browser_alarm_enabled": bool(row.browser_alarm_enabled),
        "browser_alarm_volume": int(row.browser_alarm_volume),
        "appointment_workflow_enabled": bool(row.appointment_workflow_enabled),
        "appointment_grace_minutes": int(row.appointment_grace_minutes),
        "appointment_followup_interval_minutes": int(row.appointment_followup_interval_minutes),
        "appointment_max_followups": int(row.appointment_max_followups),
        "appointment_no_show_threshold_minutes": int(row.appointment_no_show_threshold_minutes),
        "appointment_ignore_buffer_on_late_reschedule": bool(
            row.appointment_ignore_buffer_on_late_reschedule
        ),
        "appointment_auto_reschedule_enabled": bool(row.appointment_auto_reschedule_enabled),
        "appointment_escalate_on_conflict": bool(row.appointment_escalate_on_conflict),
        "global_ai_enabled": bool(row.global_ai_enabled),
        "training_mode_enabled": bool(row.training_mode_enabled),
        "user_assistant_ai_enabled": bool(
            True if row.user_assistant_ai_enabled is None else row.user_assistant_ai_enabled
        ),
        "notify_only_during_scheduled_hours": bool(
            True
            if row.notify_only_during_scheduled_hours is None
            else row.notify_only_during_scheduled_hours
        ),
        "audio_notify_before_shift_minutes": int(
            30
            if row.audio_notify_before_shift_minutes is None
            else row.audio_notify_before_shift_minutes
        ),
        "mute_audio_during_active_booking": bool(
            True
            if row.mute_audio_during_active_booking is None
            else row.mute_audio_during_active_booking
        ),
        "min_booking_notice_minutes": int(
            30
            if row.min_booking_notice_minutes is None
            else row.min_booking_notice_minutes
        ),
        "show_message_avatars": bool(
            True if row.show_message_avatars is None else row.show_message_avatars
        ),
        "daily_agent_note": serialize_daily_agent_note(row),
        "custom_variables": normalize_custom_variables(row.custom_variables_json),
        "custom_qa_rules": normalize_custom_qa_rules(row.custom_qa_rules_json),
        "config_version": int(row.config_version),
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


def _emit_config_updated(row: TenantOperationalSettings) -> None:
    arrival_event_broker.publish_tenant_event(
        row.tenant_id,
        "config_updated",
        {
            "configVersion": int(row.config_version),
            "voiceTriggerEnabled": bool(row.voice_trigger_enabled),
            "globalAiEnabled": bool(row.global_ai_enabled),
            "trainingModeEnabled": bool(row.training_mode_enabled),
            "userAssistantAiEnabled": bool(
                True
                if row.user_assistant_ai_enabled is None
                else row.user_assistant_ai_enabled
            ),
            "notifyOnlyDuringScheduledHours": bool(
                True
                if row.notify_only_during_scheduled_hours is None
                else row.notify_only_during_scheduled_hours
            ),
            "audioNotifyBeforeShiftMinutes": int(
                30
                if row.audio_notify_before_shift_minutes is None
                else row.audio_notify_before_shift_minutes
            ),
            "muteAudioDuringActiveBooking": bool(
                True
                if row.mute_audio_during_active_booking is None
                else row.mute_audio_during_active_booking
            ),
            "showMessageAvatars": bool(
                True
                if row.show_message_avatars is None
                else row.show_message_avatars
            ),
        },
    )


def update_operational_settings(
    db: Session,
    tenant_id: int,
    updates: dict[str, Any],
) -> TenantOperationalSettings:
    """Validate, normalize, persist operational settings, increment config_version, and emit SSE."""
    row = get_or_create_operational_settings(db, tenant_id)

    if "arrival_window_before_minutes" in updates and updates["arrival_window_before_minutes"] is not None:
        row.arrival_window_before_minutes = max(
            0, min(240, int(updates["arrival_window_before_minutes"]))
        )
    if "arrival_window_after_minutes" in updates and updates["arrival_window_after_minutes"] is not None:
        row.arrival_window_after_minutes = max(
            0, min(240, int(updates["arrival_window_after_minutes"]))
        )
    if "client_manage_cutoff_minutes" in updates and updates["client_manage_cutoff_minutes"] is not None:
        row.client_manage_cutoff_minutes = max(
            0, min(1440, int(updates["client_manage_cutoff_minutes"]))
        )
    if "voice_call_enabled" in updates and updates["voice_call_enabled"] is not None:
        row.voice_call_enabled = bool(updates["voice_call_enabled"])
    if "arrival_chat_enabled" in updates and updates["arrival_chat_enabled"] is not None:
        row.arrival_chat_enabled = bool(updates["arrival_chat_enabled"])
    if "allow_call_before_checkin" in updates and updates["allow_call_before_checkin"] is not None:
        row.allow_call_before_checkin = bool(updates["allow_call_before_checkin"])
    if "require_checkin_for_chat_and_call" in updates and updates["require_checkin_for_chat_and_call"] is not None:
        row.require_checkin_for_chat_and_call = bool(updates["require_checkin_for_chat_and_call"])

    if "arrival_address" in updates and updates["arrival_address"] is not None:
        row.arrival_address = str(updates["arrival_address"]).strip()[:500]
    if "arrival_parking_instructions" in updates and updates["arrival_parking_instructions"] is not None:
        row.arrival_parking_instructions = str(updates["arrival_parking_instructions"]).strip()[:2000]
    if "arrival_google_maps_url" in updates and updates["arrival_google_maps_url"] is not None:
        maps_url = str(updates["arrival_google_maps_url"]).strip()[:2000]
        if maps_url:
            parsed = urlparse(maps_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError(
                    "arrival_google_maps_url must be a valid http:// or https:// URL."
                )
        row.arrival_google_maps_url = maps_url
    if "arrival_welcome_message" in updates and updates["arrival_welcome_message"] is not None:
        row.arrival_welcome_message = str(updates["arrival_welcome_message"]).strip()[:1000]

    if "arrival_quick_replies" in updates and updates["arrival_quick_replies"] is not None:
        row.arrival_quick_replies_json = validate_quick_replies_strict(
            updates["arrival_quick_replies"],
            existing=row.arrival_quick_replies_json,
        )

    if "arrival_trigger_sms_numbers" in updates and updates["arrival_trigger_sms_numbers"] is not None:
        row.arrival_trigger_sms_numbers_json = _clean_string_list(
            updates["arrival_trigger_sms_numbers"]
        )
    if "arrival_trigger_sms_keywords" in updates and updates["arrival_trigger_sms_keywords"] is not None:
        row.arrival_trigger_sms_keywords_json = _clean_string_list(
            updates["arrival_trigger_sms_keywords"]
        )
    if "new_booking_chime_count" in updates and updates["new_booking_chime_count"] is not None:
        row.new_booking_chime_count = max(
            0, min(10, int(updates["new_booking_chime_count"]))
        )

    if "webrtc_stun_urls" in updates and updates["webrtc_stun_urls"] is not None:
        stun_urls = _clean_string_list(updates["webrtc_stun_urls"], max_items=20)
        for url in stun_urls:
            if not url.lower().startswith(("stun:", "stuns:")):
                raise ValueError(
                    f"Invalid STUN URL '{url}'. Must start with stun: or stuns:."
                )
        row.webrtc_stun_urls_json = stun_urls

    if "webrtc_turn_urls" in updates and updates["webrtc_turn_urls"] is not None:
        turn_urls = _clean_string_list(updates["webrtc_turn_urls"], max_items=20)
        for url in turn_urls:
            if not url.lower().startswith(("turn:", "turns:")):
                raise ValueError(
                    f"Invalid TURN URL '{url}'. Must start with turn: or turns:."
                )
        row.webrtc_turn_urls_json = turn_urls

    if "webrtc_turn_username" in updates and updates["webrtc_turn_username"] is not None:
        row.webrtc_turn_username = str(updates["webrtc_turn_username"]).strip()[:255]

    if updates.get("clear_webrtc_turn_password"):
        row.webrtc_turn_password = ""
    elif "webrtc_turn_password" in updates and updates["webrtc_turn_password"]:
        row.webrtc_turn_password = str(updates["webrtc_turn_password"]).strip()[:255]

    if "webrtc_force_relay" in updates and updates["webrtc_force_relay"] is not None:
        row.webrtc_force_relay = bool(updates["webrtc_force_relay"])

    if any(
        k in updates
        for k in (
            "voice_trigger_enabled",
            "voice_trigger_phrase",
            "voice_trigger_message_1",
            "voice_trigger_message_2",
        )
    ):
        vt_enabled, vt_phrase, vt_msg1, vt_msg2 = validate_voice_trigger_settings(
            row.voice_trigger_enabled
            if updates.get("voice_trigger_enabled") is None
            else updates["voice_trigger_enabled"],
            row.voice_trigger_phrase
            if updates.get("voice_trigger_phrase") is None
            else updates["voice_trigger_phrase"],
            row.voice_trigger_message_1
            if updates.get("voice_trigger_message_1") is None
            else updates["voice_trigger_message_1"],
            row.voice_trigger_message_2
            if updates.get("voice_trigger_message_2") is None
            else updates["voice_trigger_message_2"],
        )
        row.voice_trigger_enabled = vt_enabled
        row.voice_trigger_phrase = vt_phrase
        row.voice_trigger_message_1 = vt_msg1
        row.voice_trigger_message_2 = vt_msg2

    if "browser_alarm_enabled" in updates and updates["browser_alarm_enabled"] is not None:
        row.browser_alarm_enabled = bool(updates["browser_alarm_enabled"])
    if "browser_alarm_volume" in updates and updates["browser_alarm_volume"] is not None:
        row.browser_alarm_volume = max(
            0, min(100, int(updates["browser_alarm_volume"]))
        )

    if (
        "appointment_workflow_enabled" in updates
        and updates["appointment_workflow_enabled"] is not None
    ):
        row.appointment_workflow_enabled = bool(updates["appointment_workflow_enabled"])
    if (
        "appointment_grace_minutes" in updates
        and updates["appointment_grace_minutes"] is not None
    ):
        row.appointment_grace_minutes = max(
            1, min(60, int(updates["appointment_grace_minutes"]))
        )
    if (
        "appointment_followup_interval_minutes" in updates
        and updates["appointment_followup_interval_minutes"] is not None
    ):
        row.appointment_followup_interval_minutes = max(
            1, min(60, int(updates["appointment_followup_interval_minutes"]))
        )
    if (
        "appointment_max_followups" in updates
        and updates["appointment_max_followups"] is not None
    ):
        row.appointment_max_followups = max(
            1, min(5, int(updates["appointment_max_followups"]))
        )
    if (
        "appointment_no_show_threshold_minutes" in updates
        and updates["appointment_no_show_threshold_minutes"] is not None
    ):
        row.appointment_no_show_threshold_minutes = max(
            5, min(120, int(updates["appointment_no_show_threshold_minutes"]))
        )
    if (
        "appointment_ignore_buffer_on_late_reschedule" in updates
        and updates["appointment_ignore_buffer_on_late_reschedule"] is not None
    ):
        row.appointment_ignore_buffer_on_late_reschedule = bool(
            updates["appointment_ignore_buffer_on_late_reschedule"]
        )
    if (
        "appointment_auto_reschedule_enabled" in updates
        and updates["appointment_auto_reschedule_enabled"] is not None
    ):
        row.appointment_auto_reschedule_enabled = bool(
            updates["appointment_auto_reschedule_enabled"]
        )
    if (
        "appointment_escalate_on_conflict" in updates
        and updates["appointment_escalate_on_conflict"] is not None
    ):
        row.appointment_escalate_on_conflict = bool(
            updates["appointment_escalate_on_conflict"]
        )
    if (
        "global_ai_enabled" in updates
        and updates["global_ai_enabled"] is not None
    ):
        row.global_ai_enabled = bool(updates["global_ai_enabled"])
    if (
        "training_mode_enabled" in updates
        and updates["training_mode_enabled"] is not None
    ):
        row.training_mode_enabled = bool(updates["training_mode_enabled"])
    if (
        "user_assistant_ai_enabled" in updates
        and updates["user_assistant_ai_enabled"] is not None
    ):
        row.user_assistant_ai_enabled = bool(updates["user_assistant_ai_enabled"])
    if (
        "notify_only_during_scheduled_hours" in updates
        and updates["notify_only_during_scheduled_hours"] is not None
    ):
        row.notify_only_during_scheduled_hours = bool(
            updates["notify_only_during_scheduled_hours"]
        )
    if (
        "audio_notify_before_shift_minutes" in updates
        and updates["audio_notify_before_shift_minutes"] is not None
    ):
        row.audio_notify_before_shift_minutes = max(
            0, min(240, int(updates["audio_notify_before_shift_minutes"]))
        )
    if (
        "mute_audio_during_active_booking" in updates
        and updates["mute_audio_during_active_booking"] is not None
    ):
        row.mute_audio_during_active_booking = bool(
            updates["mute_audio_during_active_booking"]
        )
    if (
        "min_booking_notice_minutes" in updates
        and updates["min_booking_notice_minutes"] is not None
    ):
        row.min_booking_notice_minutes = max(
            0, min(1440, int(updates["min_booking_notice_minutes"]))
        )
    if (
        "show_message_avatars" in updates
        and updates["show_message_avatars"] is not None
    ):
        row.show_message_avatars = bool(updates["show_message_avatars"])
    if "custom_qa_rules" in updates and updates["custom_qa_rules"] is not None:
        row.custom_qa_rules_json = validate_custom_qa_rules_strict(
            updates["custom_qa_rules"]
        )

    row.config_version = int(row.config_version or 1) + 1
    row.updated_at = datetime.now(timezone.utc)
    db.flush()
    _emit_config_updated(row)
    return row


def save_voice_trigger_settings(
    db: Session,
    tenant_id: int,
    *,
    enabled: bool,
    phrase: str,
    message1: str,
    message2: str,
) -> dict[str, Any]:
    """Persist voice-trigger deterrence settings for a tenant and emit config_updated SSE."""
    row = update_operational_settings(
        db,
        tenant_id,
        {
            "voice_trigger_enabled": enabled,
            "voice_trigger_phrase": phrase,
            "voice_trigger_message_1": message1,
            "voice_trigger_message_2": message2,
        },
    )
    return {
        "voiceTriggerEnabled": bool(row.voice_trigger_enabled),
        "voiceTriggerPhrase": row.voice_trigger_phrase,
        "voiceTriggerMessage1": row.voice_trigger_message_1,
        "voiceTriggerMessage2": row.voice_trigger_message_2,
        "configVersion": int(row.config_version),
    }


def _safe_unlink_media(rel_path: Optional[str]) -> None:
    if not rel_path:
        return
    try:
        target = resolve_mms_media_path(rel_path)
        if target.is_file():
            target.unlink(missing_ok=True)
    except (ValueError, OSError):
        pass


def save_quick_reply_image(
    db: Session, tenant_id: int, slot: int, data: bytes
) -> dict[str, Any]:
    """Validate and save an image attachment for one arrival quick-reply slot (0..5)."""
    if slot < 0 or slot > 5:
        raise ValueError("Quick reply slot must be between 0 and 5.")
    row = get_or_create_operational_settings(db, tenant_id)
    saved = validate_and_save_mms_image(data)

    replies = normalize_quick_replies(row.arrival_quick_replies_json)
    old_rel_path = replies[slot].get("image_rel_path")
    replies[slot] = {**replies[slot], "image_rel_path": saved["media_rel_path"]}
    row.arrival_quick_replies_json = replies
    row.config_version = int(row.config_version or 1) + 1
    row.updated_at = datetime.now(timezone.utc)
    db.flush()

    if old_rel_path and old_rel_path != saved["media_rel_path"]:
        _safe_unlink_media(old_rel_path)

    _emit_config_updated(row)
    return _public_quick_reply_view(replies[slot])


def delete_quick_reply_image(
    db: Session, tenant_id: int, slot: int
) -> dict[str, Any]:
    """Remove the image attachment from one arrival quick-reply slot (0..5)."""
    if slot < 0 or slot > 5:
        raise ValueError("Quick reply slot must be between 0 and 5.")
    row = get_or_create_operational_settings(db, tenant_id)
    replies = normalize_quick_replies(row.arrival_quick_replies_json)
    old_rel_path = replies[slot].pop("image_rel_path", None)
    row.arrival_quick_replies_json = [dict(item) for item in replies]
    row.config_version = int(row.config_version or 1) + 1
    row.updated_at = datetime.now(timezone.utc)
    db.flush()

    if old_rel_path:
        _safe_unlink_media(old_rel_path)

    _emit_config_updated(row)
    return _public_quick_reply_view(replies[slot])


def save_parking_image(
    db: Session, tenant_id: int, data: bytes
) -> dict[str, Any]:
    """Validate and save the arrival parking map / entrance photo for a tenant."""
    row = get_or_create_operational_settings(db, tenant_id)
    saved = validate_and_save_mms_image(data)
    old_rel_path = row.arrival_parking_image_rel_path
    row.arrival_parking_image_rel_path = saved["media_rel_path"]
    row.config_version = int(row.config_version or 1) + 1
    row.updated_at = datetime.now(timezone.utc)
    db.flush()

    if old_rel_path and old_rel_path != saved["media_rel_path"]:
        _safe_unlink_media(old_rel_path)

    _emit_config_updated(row)
    return {
        "has_parking_image": True,
        "parking_image_url": "/api/admin/operational-settings/parking-image",
        "config_version": int(row.config_version),
    }


def delete_parking_image(db: Session, tenant_id: int) -> dict[str, Any]:
    """Delete the arrival parking image for a tenant."""
    row = get_or_create_operational_settings(db, tenant_id)
    old_rel_path = row.arrival_parking_image_rel_path
    row.arrival_parking_image_rel_path = None
    row.config_version = int(row.config_version or 1) + 1
    row.updated_at = datetime.now(timezone.utc)
    db.flush()

    if old_rel_path:
        _safe_unlink_media(old_rel_path)

    _emit_config_updated(row)
    return {
        "has_parking_image": False,
        "parking_image_url": None,
        "config_version": int(row.config_version),
    }


def list_blocked_contacts(db: Session, tenant_id: int) -> list[dict[str, Any]]:
    """Return a merged, tenant-scoped list of blocked conversations and active SMS opt-outs."""
    merged: dict[str, dict[str, Any]] = {}

    blocked_convs = (
        db.query(SmsConversation, Client.name)
        .outerjoin(Client, Client.id == SmsConversation.client_id)
        .filter(
            SmsConversation.tenant_id == tenant_id,
            SmsConversation.is_blocked.is_(True),
            SmsConversation.deleted_at.is_(None),
        )
        .order_by(SmsConversation.updated_at.desc(), SmsConversation.id.desc())
        .all()
    )
    for conv, client_name in blocked_convs:
        phone = (conv.customer_address or "").strip()
        if not phone:
            continue
        entry = merged.setdefault(
            phone,
            {
                "phone_e164": phone,
                "client_name": client_name,
                "sources": [],
                "conversation_ids": [],
                "opt_out_ids": [],
                "opt_out_source": None,
                "last_keyword": None,
                "blocked_at": None,
            },
        )
        if not entry["client_name"] and client_name:
            entry["client_name"] = client_name
        if "conversation_block" not in entry["sources"]:
            entry["sources"].append("conversation_block")
        entry["conversation_ids"].append(conv.id)
        ts = conv.updated_at or conv.created_at
        if ts and (entry["blocked_at"] is None or ts.isoformat() > entry["blocked_at"]):
            entry["blocked_at"] = ts.isoformat()

    opt_outs = (
        db.query(SmsOptOut)
        .filter(
            SmsOptOut.tenant_id == tenant_id,
            SmsOptOut.opted_out.is_(True),
        )
        .order_by(SmsOptOut.updated_at.desc(), SmsOptOut.id.desc())
        .all()
    )
    for opt in opt_outs:
        phone = (opt.phone_e164 or "").strip()
        if not phone:
            continue
        entry = merged.setdefault(
            phone,
            {
                "phone_e164": phone,
                "client_name": None,
                "sources": [],
                "conversation_ids": [],
                "opt_out_ids": [],
                "opt_out_source": None,
                "last_keyword": None,
                "blocked_at": None,
            },
        )
        if "sms_opt_out" not in entry["sources"]:
            entry["sources"].append("sms_opt_out")
        entry["opt_out_ids"].append(opt.id)
        entry["opt_out_source"] = opt.source
        entry["last_keyword"] = opt.last_keyword
        ts = opt.opted_out_at or opt.updated_at or opt.created_at
        if ts and (entry["blocked_at"] is None or ts.isoformat() > entry["blocked_at"]):
            entry["blocked_at"] = ts.isoformat()

    items = list(merged.values())
    items.sort(key=lambda item: item.get("blocked_at") or "", reverse=True)
    return items


def unblock_contact(
    db: Session,
    tenant_id: int,
    *,
    phone_e164: Optional[str] = None,
    conversation_id: Optional[int] = None,
    opt_out_id: Optional[int] = None,
) -> dict[str, Any]:
    """Unblock a contact in the active tenant, preserving SmsOptOut STOP/UNSTOP audit history."""
    clean_phone = (phone_e164 or "").strip()
    if not clean_phone and conversation_id is None and opt_out_id is None:
        raise ValueError(
            "Provide phone_e164, conversation_id, or opt_out_id to unblock a contact."
        )

    now = datetime.now(timezone.utc)
    unblocked_conversations = 0
    cleared_opt_outs = 0

    conv_query = db.query(SmsConversation).filter(
        SmsConversation.tenant_id == tenant_id,
        SmsConversation.is_blocked.is_(True),
    )
    if conversation_id is not None:
        conv_query = conv_query.filter(SmsConversation.id == conversation_id)
    elif clean_phone:
        conv_query = conv_query.filter(SmsConversation.customer_address == clean_phone)
    else:
        conv_query = None

    if conv_query is not None:
        for conv in conv_query.all():
            conv.is_blocked = False
            conv.updated_at = now
            if not clean_phone and conv.customer_address:
                clean_phone = conv.customer_address.strip()
            unblocked_conversations += 1

    opt_query = db.query(SmsOptOut).filter(
        SmsOptOut.tenant_id == tenant_id,
        SmsOptOut.opted_out.is_(True),
    )
    if opt_out_id is not None:
        opt_query = opt_query.filter(SmsOptOut.id == opt_out_id)
    elif clean_phone:
        opt_query = opt_query.filter(SmsOptOut.phone_e164 == clean_phone)
    else:
        opt_query = None

    if opt_query is not None:
        for opt in opt_query.all():
            opt.opted_out = False
            opt.opted_in_at = now
            opt.source = "admin_manual"
            opt.updated_at = now
            cleared_opt_outs += 1

    db.flush()
    return {
        "ok": True,
        "phone_e164": clean_phone or None,
        "unblocked_conversations": unblocked_conversations,
        "cleared_opt_outs": cleared_opt_outs,
    }


# ---------------------------------------------------------------------------
# Batch D1 Helpers: Booking Notice, Daily Agent Note, Quiet Rules,
# Custom Business Variables, Custom Q&A Rules, and AI Photo Gallery
# ---------------------------------------------------------------------------

AI_PHOTO_MAX_BYTES = 1_572_864  # 1.5 MB
CUSTOM_VARIABLE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,48}$")
CUSTOM_VARIABLE_MAX_COUNT = 50
CUSTOM_VARIABLE_MAX_VALUE_LEN = 500
CUSTOM_QA_MAX_RULES = 50
QUIET_RULE_BYPASS_CATEGORIES = frozenset({"booking_end_warning", "manual_user_alarm"})
_INACTIVE_BOOKING_STATUSES = frozenset({"cancelled", "canceled", "rejected", "no_show"})


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _resolve_tenant_tz(db: Session, tenant_id: int) -> ZoneInfo:
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    tz_name = (getattr(tenant, "timezone", None) or "UTC").strip() or "UTC"
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo("UTC")


def normalize_custom_variables(raw: Any) -> dict[str, str]:
    """Normalize persisted custom business variables into a clean {key: value} dict."""
    if not isinstance(raw, dict):
        return {}
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if len(cleaned) >= CUSTOM_VARIABLE_MAX_COUNT:
            break
        key = str(k or "").strip().lower()
        if not CUSTOM_VARIABLE_KEY_RE.match(key):
            continue
        val = str("" if v is None else v).strip()[:CUSTOM_VARIABLE_MAX_VALUE_LEN]
        cleaned[key] = val
    return cleaned


def validate_custom_variables_strict(raw: Any) -> dict[str, str]:
    """Strictly validate custom business variables submitted via API."""
    if not isinstance(raw, dict):
        raise ValueError("custom_variables must be a JSON object mapping key -> value.")
    if len(raw) > CUSTOM_VARIABLE_MAX_COUNT:
        raise ValueError(
            f"At most {CUSTOM_VARIABLE_MAX_COUNT} custom variables are allowed."
        )
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        key = str(k or "").strip().lower()
        if not CUSTOM_VARIABLE_KEY_RE.match(key):
            raise ValueError(
                f"Invalid variable key '{k}'. Keys must match ^[a-z][a-z0-9_]{{1,48}}$."
            )
        val = str("" if v is None else v).strip()
        if len(val) > CUSTOM_VARIABLE_MAX_VALUE_LEN:
            raise ValueError(
                f"Value for variable '{key}' exceeds {CUSTOM_VARIABLE_MAX_VALUE_LEN} characters."
            )
        cleaned[key] = val
    return cleaned


def normalize_custom_qa_rules(raw: Any) -> list[dict[str, Any]]:
    """Normalize stored custom Q&A rules into a list of {id, trigger, reply, enabled}."""
    if not isinstance(raw, list):
        return []
    result: list[dict[str, Any]] = []
    for idx, item in enumerate(raw):
        if len(result) >= CUSTOM_QA_MAX_RULES:
            break
        if not isinstance(item, dict):
            continue
        trigger = str(item.get("trigger") or "").strip()[:200]
        reply = str(item.get("reply") or "").strip()[:1000]
        if not trigger or not reply:
            continue
        rule_id = str(item.get("id") or f"qa-{idx + 1}").strip()[:64]
        enabled = bool(True if item.get("enabled") is None else item.get("enabled"))
        result.append(
            {
                "id": rule_id,
                "trigger": trigger,
                "reply": reply,
                "enabled": enabled,
            }
        )
    return result


def validate_custom_qa_rules_strict(raw: Any) -> list[dict[str, Any]]:
    """Strictly validate custom Q&A rules submitted via operational settings PUT."""
    if not isinstance(raw, list):
        raise ValueError("custom_qa_rules must be a list.")
    if len(raw) > CUSTOM_QA_MAX_RULES:
        raise ValueError(f"At most {CUSTOM_QA_MAX_RULES} custom Q&A rules are allowed.")
    result: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Each custom Q&A rule must be an object.")
        trigger = str(item.get("trigger") or "").strip()
        reply = str(item.get("reply") or "").strip()
        if not trigger or len(trigger) > 200:
            raise ValueError("Custom Q&A rule trigger must be 1 to 200 characters.")
        if not reply or len(reply) > 1000:
            raise ValueError("Custom Q&A rule reply must be 1 to 1000 characters.")
        rule_id = str(item.get("id") or "").strip()[:64] or f"qa-{uuid.uuid4().hex[:10]}"
        if rule_id in seen_ids:
            rule_id = f"qa-{uuid.uuid4().hex[:10]}"
        seen_ids.add(rule_id)
        enabled = bool(True if item.get("enabled") is None else item.get("enabled"))
        result.append(
            {
                "id": rule_id,
                "trigger": trigger,
                "reply": reply,
                "enabled": enabled,
            }
        )
    return result


def get_min_booking_notice_minutes(db: Session, tenant_id: int) -> int:
    """Return tenant-configured minimum booking advance notice in minutes (default 30, >= 0)."""
    row = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == tenant_id)
        .first()
    )
    if row is None or row.min_booking_notice_minutes is None:
        return 30
    return max(0, int(row.min_booking_notice_minutes))


def serialize_daily_agent_note(
    row: TenantOperationalSettings,
    *,
    now_utc: Optional[datetime] = None,
) -> dict[str, Any]:
    """Serialize the tenant's Daily Agent Note with active/expired status."""
    now = _ensure_utc(now_utc or datetime.now(timezone.utc))
    raw_note = (row.daily_agent_note or "").strip()
    expires_at = _ensure_utc(row.daily_agent_note_expires_at) if row.daily_agent_note_expires_at else None
    updated_at = _ensure_utc(row.daily_agent_note_updated_at) if row.daily_agent_note_updated_at else None
    is_active = bool(raw_note) and (expires_at is None or expires_at > now)
    return {
        "note": raw_note if is_active else "",
        "raw_note": raw_note,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "updated_at": updated_at.isoformat() if updated_at else None,
        "is_active": is_active,
    }


def get_active_daily_agent_note(
    db: Session,
    tenant_id: int,
    *,
    now_utc: Optional[datetime] = None,
) -> Optional[str]:
    """Return the active (non-empty, non-expired) Daily Agent Note for a tenant, or None."""
    row = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == tenant_id)
        .first()
    )
    if row is None:
        return None
    raw_note = (row.daily_agent_note or "").strip()
    if not raw_note:
        return None
    if row.daily_agent_note_expires_at is not None:
        now = _ensure_utc(now_utc or datetime.now(timezone.utc))
        if _ensure_utc(row.daily_agent_note_expires_at) <= now:
            return None
    return raw_note


def save_daily_agent_note(
    db: Session,
    tenant_id: int,
    *,
    note: Optional[str] = None,
    expire_preset: Optional[str] = None,
    clear: bool = False,
    now_utc: Optional[datetime] = None,
) -> dict[str, Any]:
    """Persist or clear the tenant's Daily Agent Note with expiry presets."""
    row = get_or_create_operational_settings(db, tenant_id)
    now = _ensure_utc(now_utc or datetime.now(timezone.utc))

    if clear or not (note or "").strip():
        row.daily_agent_note = None
        row.daily_agent_note_expires_at = None
        row.daily_agent_note_updated_at = now
    else:
        clean_note = str(note).strip()
        if len(clean_note) > 2000:
            raise ValueError("Daily agent note must be at most 2000 characters.")
        preset = (expire_preset or "end_of_today").strip().lower()
        if preset == "end_of_today":
            tz = _resolve_tenant_tz(db, tenant_id)
            local_now = now.astimezone(tz)
            local_eod = datetime(
                local_now.year,
                local_now.month,
                local_now.day,
                23,
                59,
                59,
                tzinfo=tz,
            )
            expires_at: Optional[datetime] = local_eod.astimezone(timezone.utc)
        elif preset == "24h":
            expires_at = now + timedelta(hours=24)
        elif preset == "48h":
            expires_at = now + timedelta(hours=48)
        elif preset == "7d":
            expires_at = now + timedelta(days=7)
        elif preset == "never":
            expires_at = None
        else:
            raise ValueError(
                "Invalid expire_preset. Must be one of: end_of_today, 24h, 48h, 7d, never."
            )
        row.daily_agent_note = clean_note
        row.daily_agent_note_expires_at = expires_at
        row.daily_agent_note_updated_at = now

    row.config_version = int(row.config_version or 1) + 1
    row.updated_at = now
    db.flush()
    _emit_config_updated(row)
    return serialize_daily_agent_note(row, now_utc=now)


def _parse_hhmm(value: Optional[str], default_time: dt_time) -> dt_time:
    if not value:
        return default_time
    text = str(value).strip()
    parts = text.split(":")
    if len(parts) < 2:
        return default_time
    try:
        hour = int(parts[0])
        minute = int(parts[1])
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return dt_time(hour=hour, minute=minute)
    except (TypeError, ValueError):
        pass
    return default_time


def evaluate_audio_quiet_rules(
    db: Session,
    tenant_id: int,
    category: str,
    now_utc: Optional[datetime] = None,
) -> dict[str, Any]:
    """Evaluate tenant audio quiet rules for an alert category.

    Hard bypass: ``booking_end_warning`` and ``manual_user_alarm`` are NEVER suppressed.
    """
    norm_category = str(category or "").strip().lower()
    if norm_category in QUIET_RULE_BYPASS_CATEGORIES:
        return {"suppressed": False, "reason": None}

    row = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == tenant_id)
        .first()
    )
    if row is None:
        return {"suppressed": False, "reason": None}

    now = _ensure_utc(now_utc or datetime.now(timezone.utc))

    # 1. Mute audio while an active (in-progress) booking is underway
    mute_during_booking = bool(
        True
        if row.mute_audio_during_active_booking is None
        else row.mute_audio_during_active_booking
    )
    if mute_during_booking:
        candidate_bookings = (
            db.query(Booking)
            .filter(
                Booking.tenant_id == tenant_id,
                Booking.status.notin_(list(_INACTIVE_BOOKING_STATUSES)),
            )
            .all()
        )
        for booking in candidate_bookings:
            if booking.start_time is None or booking.end_time is None:
                continue
            b_start = _ensure_utc(booking.start_time)
            b_end = _ensure_utc(booking.end_time)
            if b_start <= now < b_end:
                return {"suppressed": True, "reason": "active_booking"}

    # 2. Notify only during scheduled hours (with configurable before-shift lead margin)
    notify_only_scheduled = bool(
        True
        if row.notify_only_during_scheduled_hours is None
        else row.notify_only_during_scheduled_hours
    )
    if notify_only_scheduled:
        tz = _resolve_tenant_tz(db, tenant_id)
        local_now = now.astimezone(tz)
        today_local = local_now.date()
        weekday = local_now.weekday()
        before_minutes = max(
            0,
            min(
                240,
                int(
                    30
                    if row.audio_notify_before_shift_minutes is None
                    else row.audio_notify_before_shift_minutes
                ),
            ),
        )

        special_days = (
            db.query(ProviderSpecialDay)
            .filter(
                ProviderSpecialDay.tenant_id == tenant_id,
                ProviderSpecialDay.date == today_local,
            )
            .all()
        )
        workdays = (
            db.query(ProviderWorkDay)
            .filter(
                ProviderWorkDay.tenant_id == tenant_id,
                ProviderWorkDay.weekday == weekday,
            )
            .all()
        )

        # Resolve effective windows per provider_id (None = company default)
        special_by_provider: dict[Optional[int], list[ProviderSpecialDay]] = {}
        for sd in special_days:
            special_by_provider.setdefault(sd.provider_id, []).append(sd)

        workdays_by_provider: dict[Optional[int], list[ProviderWorkDay]] = {}
        for wd in workdays:
            workdays_by_provider.setdefault(wd.provider_id, []).append(wd)

        provider_keys = set(special_by_provider.keys()) | set(workdays_by_provider.keys())
        windows: list[tuple[datetime, datetime]] = []

        for pid in provider_keys:
            if pid in special_by_provider:
                rules = special_by_provider[pid]
            elif None in special_by_provider and pid is not None:
                # Company-wide special day overrides weekly workdays if no provider-specific special day
                rules = special_by_provider[None]
            else:
                rules = workdays_by_provider.get(pid, [])

            for rule in rules:
                if not rule.is_working:
                    continue
                s_time = _parse_hhmm(rule.start_time, dt_time(0, 0))
                e_time = _parse_hhmm(rule.end_time, dt_time(23, 59, 59))
                w_start = datetime.combine(today_local, s_time, tzinfo=tz) - timedelta(
                    minutes=before_minutes
                )
                w_end = datetime.combine(today_local, e_time, tzinfo=tz)
                if w_end <= w_start:
                    w_end = w_end + timedelta(days=1)
                windows.append((w_start, w_end))

        in_window = any(w_start <= local_now <= w_end for w_start, w_end in windows)
        if not in_window:
            return {"suppressed": True, "reason": "outside_scheduled_hours"}

    return {"suppressed": False, "reason": None}


def serialize_ai_photo_asset(asset: AiPhotoAsset) -> dict[str, Any]:
    """Return an admin-safe view of an AiPhotoAsset (never exposes filesystem paths)."""
    return {
        "id": asset.id,
        "tenant_id": asset.tenant_id,
        "provider_id": asset.provider_id,
        "filename": asset.filename,
        "content_type": asset.content_type,
        "size_bytes": int(asset.size_bytes),
        "label": asset.label or "",
        "ok_to_share": bool(asset.ok_to_share),
        "image_url": f"/api/admin/operational-settings/ai-photos/{asset.id}/image",
        "created_at": asset.created_at.isoformat() if asset.created_at else None,
        "updated_at": asset.updated_at.isoformat() if asset.updated_at else None,
    }


def list_ai_photo_assets(db: Session, tenant_id: int) -> list[dict[str, Any]]:
    rows = (
        db.query(AiPhotoAsset)
        .filter(AiPhotoAsset.tenant_id == tenant_id)
        .order_by(AiPhotoAsset.created_at.desc(), AiPhotoAsset.id.desc())
        .all()
    )
    return [serialize_ai_photo_asset(r) for r in rows]


def create_ai_photo_asset(
    db: Session,
    tenant_id: int,
    *,
    data: bytes,
    original_filename: Optional[str] = None,
    label: Optional[str] = None,
    ok_to_share: bool = False,
    provider_id: Optional[int] = None,
) -> AiPhotoAsset:
    """Validate (JPG/PNG/WebP <= 1.5 MB), persist to persistent media dir, and create DB row."""
    saved = validate_and_save_mms_image(data, max_bytes=AI_PHOTO_MAX_BYTES)
    clean_orig = (original_filename or saved["filename"]).strip()
    # Strip any path separators from display filename
    clean_orig = clean_orig.replace("\\", "/").split("/")[-1][:255] or saved["filename"]
    clean_label = str(label or "").strip()[:120]
    now = datetime.now(timezone.utc)
    asset = AiPhotoAsset(
        tenant_id=tenant_id,
        provider_id=provider_id,
        filename=clean_orig,
        content_type=saved["content_type"],
        file_path=saved["media_rel_path"],
        size_bytes=int(saved["size_bytes"]),
        label=clean_label,
        ok_to_share=bool(ok_to_share),
        created_at=now,
        updated_at=now,
    )
    db.add(asset)
    db.flush()
    return asset


def update_ai_photo_asset(
    db: Session,
    tenant_id: int,
    photo_id: int,
    *,
    label: Optional[str] = None,
    ok_to_share: Optional[bool] = None,
) -> Optional[AiPhotoAsset]:
    asset = (
        db.query(AiPhotoAsset)
        .filter(AiPhotoAsset.id == photo_id, AiPhotoAsset.tenant_id == tenant_id)
        .first()
    )
    if asset is None:
        return None
    if label is not None:
        asset.label = str(label).strip()[:120]
    if ok_to_share is not None:
        asset.ok_to_share = bool(ok_to_share)
    asset.updated_at = datetime.now(timezone.utc)
    db.flush()
    return asset


def delete_ai_photo_asset(db: Session, tenant_id: int, photo_id: int) -> bool:
    asset = (
        db.query(AiPhotoAsset)
        .filter(AiPhotoAsset.id == photo_id, AiPhotoAsset.tenant_id == tenant_id)
        .first()
    )
    if asset is None:
        return False
    rel_path = asset.file_path
    db.delete(asset)
    db.flush()
    if rel_path:
        try:
            target = resolve_mms_media_path(rel_path)
            if target.is_file():
                target.unlink()
        except (ValueError, OSError):
            logger.warning("Failed to unlink AI photo file for tenant %s", tenant_id)
    return True
