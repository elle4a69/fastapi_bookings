"""Mobile / Android User App endpoints (/api/mobile/* + zero-APK-rebuild aliases)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import itertools
import logging
import os
import threading
from typing import Any, Optional

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..deps import DatabaseId, get_current_tenant, get_db
from ...core.config import settings
from ...core.redis import format_key, get_async_redis_client
from ...core.security import create_access_token, decode_access_token, verify_password
from ...models.booking import Booking
from ...models.sms_account import SmsAccount
from ...models.sms_arrival import SmsArrivalCallSession, SmsArrivalSession
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.sms_arrival import ArrivalAcknowledgeResponse
from ...services.sms.arrival_event_broker import (
    arrival_event_broker,
    format_sse_event,
    format_sse_keepalive,
)
from ...services.sms.arrival_service import (
    ArrivalNotFoundError,
    ArrivalStateError,
    acknowledge_arrival as acknowledge_arrival_service,
    acknowledge_booking_end_warning,
    get_active_voice_guard,
)
from ...services.sms.operational_settings_service import (
    DEFAULT_ARRIVAL_SMS_KEYWORDS,
    build_webrtc_ice_servers,
    evaluate_audio_quiet_rules,
    get_or_create_operational_settings,
    normalize_quick_replies,
    redact_phone_numbers,
    sanitize_mobile_payload,
    save_voice_trigger_settings,
)
from ...services.sms.user_presence_service import (
    UserPresenceStorageError,
    record_session_event,
    register_connection,
    unregister_connection,
)

router = APIRouter(tags=["mobile-app"])
logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "assistant_ui_admin_session"
_SSE_KEEPALIVE_SECONDS = 15.0

_local_sse_seq_lock = threading.Lock()
_local_sse_seq_counters: dict[int, itertools.count[int]] = {}


async def _next_sse_event_id(tenant_id: int) -> int:
    """Return a strictly monotonic integer SSE event ID for ``tenant_id``.

    Uses Redis atomic ``INCR`` on ``format_key("mobile_sse_seq", tenant_id=tenant_id)``
    whenever ``settings.REDIS_URL`` is configured (fail-closed if Redis is configured
    and unreachable). Uses a process-local monotonic ``itertools.count(1)`` counter
    only when ``settings.REDIS_URL`` is unset/empty (isolated unit tests).
    """
    redis_url = (getattr(settings, "REDIS_URL", None) or "").strip()
    if redis_url:
        client = get_async_redis_client()
        key = format_key("mobile_sse_seq", tenant_id=tenant_id)
        seq = await client.incr(key)
        return int(seq)

    with _local_sse_seq_lock:
        counter = _local_sse_seq_counters.get(tenant_id)
        if counter is None:
            counter = itertools.count(1)
            _local_sse_seq_counters[tenant_id] = counter
        return next(counter)


class MobileLoginRequest(BaseModel):
    username: Optional[str] = None
    login: Optional[str] = None
    password: str


class MobileLoginResponse(BaseModel):
    authenticated: bool
    access_token: str
    token_type: str = "bearer"


class MobileLogoutResponse(BaseModel):
    ok: bool = True


class VoiceTriggerSettingsRequest(BaseModel):
    voiceTriggerEnabled: bool
    voiceTriggerPhrase: str = ""
    voiceTriggerMessage1: str
    voiceTriggerMessage2: str


class VoiceTriggerSettingsResponse(BaseModel):
    voiceTriggerEnabled: bool
    voiceTriggerPhrase: str
    voiceTriggerMessage1: str
    voiceTriggerMessage2: str
    configVersion: int


class MobileAppConfigResponse(BaseModel):
    configVersion: int
    frontendBuildId: str
    arrivalTriggerSmsNumbers: list[str]
    arrivalTriggerSmsKeywords: list[str]
    newBookingChimeCount: int
    arrivalWindowBeforeMinutes: int
    arrivalWindowAfterMinutes: int
    voiceCallEnabled: bool
    arrivalChatEnabled: bool
    allowCallBeforeCheckin: bool
    requireCheckinForChatAndCall: bool
    webrtcIceServers: list[dict[str, Any]]
    webrtcForceRelay: bool
    arrivalQuickReplies: list[dict[str, Any]]
    voiceTriggerEnabled: bool
    voiceTriggerPhrase: str
    voiceTriggerMessage1: str
    voiceTriggerMessage2: str
    voiceGuardActive: bool = False
    voiceGuardUntil: Optional[str] = None
    userAssistantAiEnabled: bool = True
    notifyOnlyDuringScheduledHours: bool = True
    audioNotifyBeforeShiftMinutes: int = 30
    muteAudioDuringActiveBooking: bool = True
    showMessageAvatars: bool = True
    defaultStartPath: str
    androidLatestVersionCode: int
    androidLatestVersionName: str
    androidApkUrl: str
    androidReleaseNotes: str = ""
    androidApkSha256: str


class EndWarningAckResponse(BaseModel):
    status: str
    arrival_id: int
    acknowledged_at: datetime


def _extract_raw_token(
    request: Request,
    x_token: Optional[str],
    authorization: Optional[str],
) -> Optional[str]:
    if isinstance(authorization, str) and authorization.strip():
        parts = authorization.strip().split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return authorization.strip()
    if isinstance(x_token, str) and x_token.strip():
        return x_token.strip()
    cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
    if isinstance(cookie_token, str) and cookie_token.strip():
        return cookie_token.strip()
    return None


async def get_current_mobile_user(
    request: Request,
    x_token: Optional[str] = Header(None, alias="X-Token"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> User:
    """Authenticate a mobile/Android user strictly within the resolved tenant.

    Accepts Authorization Bearer, X-Token, or HttpOnly cookie ``assistant_ui_admin_session``.
    Fails closed (401/403) on missing, invalid, expired, inactive, or cross-tenant tokens.
    """
    raw_token = _extract_raw_token(request, x_token, authorization)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )

    payload = decode_access_token(raw_token)
    if not payload or "sub" not in payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session token.",
        )

    try:
        user_id = int(payload["sub"])
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid session token subject.",
        ) from None

    token_tenant_id = payload.get("tenant_id")
    if token_tenant_id is None or int(token_tenant_id) != tenant.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Session token is not valid for the active tenant.",
        )

    user = (
        db.query(User)
        .filter(User.id == user_id, User.tenant_id == tenant.id)
        .first()
    )
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User not found in active tenant.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated.",
        )

    return user


def _is_https_request(request: Request) -> bool:
    forwarded_proto = (
        (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    )
    if forwarded_proto == "https":
        return True
    return request.url.scheme == "https"


def _resolve_frontend_build_id() -> str:
    return (
        os.getenv("FRONTEND_BUILD_ID", "").strip()
        or getattr(settings, "APP_ENV", "production")
    )


def build_declarative_alert_envelope(
    event_type: str,
    data: dict[str, Any],
) -> dict[str, Any]:
    """Convert an arrival/operational broker event into an exact
    ``DeclarativeAlertEnvelope.kt`` wire-compatible payload with phone redaction.
    """
    clean_data = sanitize_mobile_payload(dict(data or {}))
    norm_type = (event_type or "alert").strip().lower()

    raw_session_id = (
        clean_data.get("sessionId")
        if clean_data.get("sessionId") is not None
        else clean_data.get("arrival_session_id")
        if clean_data.get("arrival_session_id") is not None
        else clean_data.get("arrival_id")
    )
    session_id_str = str(raw_session_id) if raw_session_id is not None else None
    booking_id = (
        clean_data.get("bookingId")
        if clean_data.get("bookingId") is not None
        else clean_data.get("booking_id")
    )
    case_id = (
        clean_data.get("caseId")
        if clean_data.get("caseId") is not None
        else clean_data.get("case_id")
    )
    case_id_str = str(case_id) if case_id is not None else None
    call_id = clean_data.get("callId") or clean_data.get("call_id")
    call_id_str = str(call_id) if call_id is not None else None
    status_val = clean_data.get("status")
    config_version = (
        clean_data.get("configVersion")
        if clean_data.get("configVersion") is not None
        else clean_data.get("config_version")
    )

    # System / non-alert control events handled directly by UserEventDecoder.decode()
    if norm_type == "config_updated":
        return {
            "eventType": "config_updated",
            "category": "system",
            "configVersion": int(config_version) if config_version is not None else None,
            "voiceTriggerEnabled": clean_data.get("voiceTriggerEnabled"),
            "globalAiEnabled": clean_data.get("globalAiEnabled"),
            "trainingModeEnabled": clean_data.get("trainingModeEnabled"),
            "userAssistantAiEnabled": clean_data.get("userAssistantAiEnabled"),
            "notifyOnlyDuringScheduledHours": clean_data.get(
                "notifyOnlyDuringScheduledHours"
            ),
            "audioNotifyBeforeShiftMinutes": clean_data.get(
                "audioNotifyBeforeShiftMinutes"
            ),
            "muteAudioDuringActiveBooking": clean_data.get(
                "muteAudioDuringActiveBooking"
            ),
            "showMessageAvatars": clean_data.get("showMessageAvatars"),
            "frontendBuildId": clean_data.get("frontendBuildId")
            or _resolve_frontend_build_id(),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    if norm_type == "calendar_refresh":
        return {
            "eventType": "calendar_refresh",
            "category": "system",
            "bookingId": booking_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    if norm_type == "ui_reload":
        return {
            "eventType": "ui_reload",
            "frontendBuildId": clean_data.get("frontendBuildId")
            or _resolve_frontend_build_id(),
            "reason": str(clean_data.get("reason") or "server_deploy"),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

    # Resolve canonical eventType for Android UserEventDecoder
    wire_event_type = (
        "arrival_activated" if norm_type == "arrival_checked_in" else norm_type
    )

    # Determine behavior & category
    explicit_behavior = str(clean_data.get("behavior") or "").strip().lower()
    if explicit_behavior in ("continuous_until_ack", "burst", "silence"):
        behavior = explicit_behavior
    elif wire_event_type in (
        "arrival_activated",
        "arrival_repeat",
        "arrival",
        "incoming_call",
        "booking_end_warning",
        "manual_user_alarm",
    ):
        behavior = "continuous_until_ack"
    elif wire_event_type == "call_signal":
        sig_type = str(clean_data.get("signal_type") or "").strip().lower()
        if sig_type == "offer":
            behavior = "continuous_until_ack"
        elif sig_type in ("hangup", "reject"):
            behavior = "silence"
        else:
            behavior = "burst"
    elif wire_event_type == "call_updated":
        norm_status = str(status_val or "").strip().lower()
        if norm_status in ("connected", "declined", "ended", "missed", "closed"):
            behavior = "silence"
        elif norm_status == "ringing":
            behavior = "continuous_until_ack"
        else:
            behavior = "silence"
    elif wire_event_type == "appointment_workflow_alert":
        sev = str(clean_data.get("severity") or "").strip().lower()
        behavior = "continuous_until_ack" if sev == "urgent" else "burst"
    elif wire_event_type in (
        "arrival_acknowledged",
        "arrival_closed",
        "booking_end_warning_acked",
        "appointment_workflow_alert_acked",
        "manual_user_alarm_silenced",
        "silence",
    ):
        behavior = "silence"
    elif wire_event_type in ("arrival_message", "new_booking", "booking_created", "sms_delivery_failed", "sms_delivery_stalled"):
        behavior = "burst"
    else:
        behavior = "burst"

    category = str(clean_data.get("category") or "").strip()
    if not category:
        if wire_event_type in ("incoming_call", "call_signal", "call_updated"):
            category = "incoming_call"
        elif wire_event_type == "arrival_message":
            category = "arrival_message"
        elif wire_event_type in ("new_booking", "booking_created"):
            category = "new_booking"
        elif wire_event_type in ("booking_end_warning", "booking_end_warning_acked"):
            category = "booking_end_warning"
        elif wire_event_type in ("manual_user_alarm", "manual_user_alarm_silenced"):
            category = "manual_user_alarm"
        elif wire_event_type in (
            "appointment_workflow_alert",
            "appointment_workflow_alert_acked",
        ):
            category = "appointment_workflow"
        elif wire_event_type in ("sms_delivery_failed", "sms_delivery_stalled"):
            category = "sms_delivery"
        elif wire_event_type in (
            "arrival_activated",
            "arrival_repeat",
            "arrival",
            "arrival_acknowledged",
            "arrival_closed",
        ):
            category = "arrival"
        else:
            category = "general"

    # Build targetAlertId & alertId
    if clean_data.get("targetAlertId"):
        target_alert_id: Optional[str] = redact_phone_numbers(
            str(clean_data["targetAlertId"]).strip()
        )
    elif category == "incoming_call" and call_id_str:
        target_alert_id = f"call:{call_id_str}"
    elif category == "booking_end_warning" and session_id_str:
        target_alert_id = f"end_warning:{session_id_str}"
    elif category == "appointment_workflow" and case_id_str:
        target_alert_id = f"workflow:{case_id_str}"
    elif category == "sms_delivery" and clean_data.get("messageId") is not None:
        target_alert_id = f"sms_delivery:{clean_data['messageId']}"
    elif session_id_str:
        target_alert_id = f"arrival:{session_id_str}"
    else:
        target_alert_id = None

    if clean_data.get("alertId"):
        alert_id = redact_phone_numbers(str(clean_data["alertId"]).strip())
    elif target_alert_id:
        alert_id = target_alert_id
    else:
        alert_id = f"{wire_event_type}:{int(datetime.now(timezone.utc).timestamp())}"

    # Alert mode, allowAck, explicit ackEndpoint, maxDurationMs
    alert_mode = (
        str(clean_data["alertMode"]).strip()
        if clean_data.get("alertMode")
        else None
    )
    if clean_data.get("allowAck") is not None:
        allow_ack = bool(clean_data["allowAck"])
    else:
        allow_ack = alert_mode != "require_message"

    if clean_data.get("ackEndpoint") is not None:
        raw_ack = str(clean_data["ackEndpoint"]).strip()
        ack_endpoint: Optional[str] = raw_ack if raw_ack.startswith("/") else None
    elif not allow_ack or behavior == "silence":
        ack_endpoint = None
    elif category == "booking_end_warning" and session_id_str:
        ack_endpoint = f"/api/mobile/arrivals/{session_id_str}/ack-end-warning"
    elif category == "arrival" and session_id_str:
        ack_endpoint = f"/api/mobile/arrivals/{session_id_str}/acknowledge"
    elif category == "appointment_workflow":
        ack_endpoint = (
            f"/api/mobile/appointment-workflows/{case_id_str}/ack"
            if case_id_str
            else "/api/mobile/appointment-workflows/alerts/ack"
        )
    else:
        ack_endpoint = None

    max_duration_ms: Optional[int] = None
    if clean_data.get("maxDurationMs") is not None:
        try:
            parsed_max = int(clean_data["maxDurationMs"])
            if parsed_max > 0:
                max_duration_ms = parsed_max
        except (TypeError, ValueError):
            max_duration_ms = None
    elif category == "booking_end_warning" and behavior == "continuous_until_ack":
        max_duration_ms = 30_000

    # Titles & bodyLines (always phone-redacted)
    default_titles = {
        "arrival": "Customer Has Arrived",
        "arrival_message": "New Arrival Message",
        "new_booking": "New Booking Confirmed",
        "incoming_call": "Incoming Customer Call",
        "booking_end_warning": "Booking Ending Soon",
        "manual_user_alarm": "Admin Attention Alert",
        "appointment_workflow": "Appointment Assistant Alert",
        "sms_delivery": (
            "SMS Delivery Stalled"
            if wire_event_type == "sms_delivery_stalled"
            else "SMS Delivery Failed"
        ),
    }
    raw_title = str(clean_data.get("title") or "").strip() or default_titles.get(
        category, "Operational Alert"
    )
    title = redact_phone_numbers(raw_title)

    body_lines: list[str] = []
    raw_lines = clean_data.get("bodyLines")
    if isinstance(raw_lines, list):
        for item in raw_lines:
            text = redact_phone_numbers(str(item or "").strip())
            if text:
                body_lines.append(text)
    else:
        fallback_body = (
            str(
                clean_data.get("body")
                or clean_data.get("message")
                or clean_data.get("reason")
                or ""
            ).strip()
        )
        if fallback_body:
            body_lines.append(redact_phone_numbers(fallback_body))
        elif behavior != "silence":
            default_bodies = {
                "arrival": "A customer has checked in for their appointment.",
                "arrival_message": "New message on an active arrival session.",
                "new_booking": "A new booking has been confirmed.",
                "incoming_call": "Incoming voice call on an active arrival session.",
                "booking_end_warning": "Appointment is ending soon.",
                "appointment_workflow": "An appointment workflow case requires your attention.",
                "sms_delivery": (
                    "An outbound SMS has stalled in the Android gateway and may need retry."
                    if wire_event_type == "sms_delivery_stalled"
                    else "An outbound SMS failed to deliver via the Android gateway."
                ),
            }
            default_line = default_bodies.get(category)
            if default_line:
                body_lines.append(default_line)

    # burstCount & forceMaxAlarmVolume
    if clean_data.get("burstCount") is not None:
        burst_count = max(0, min(10, int(clean_data["burstCount"])))
    elif behavior == "burst":
        burst_count = 1 if category == "arrival_message" else 2
    else:
        burst_count = 0

    if clean_data.get("forceMaxAlarmVolume") is not None:
        force_max_volume = bool(clean_data["forceMaxAlarmVolume"])
    elif category == "sms_delivery":
        force_max_volume = False
    else:
        force_max_volume = behavior in ("continuous_until_ack", "burst")

    # deepLinkPath
    default_deep_link = (
        "/admin/sms-assistant"
        if category == "sms_delivery"
        else "/admin/sms-assistant?tab=workflows"
        if category == "appointment_workflow"
        else f"/admin/sms-assistant?tab=arrivals&session={session_id_str}"
        if session_id_str
        else "/admin/calendar"
        if category == "new_booking"
        else "/admin/sms-assistant?tab=arrivals"
    )
    raw_deep_link = str(clean_data.get("deepLinkPath") or "").strip()
    deep_link_path = (
        raw_deep_link if raw_deep_link.startswith("/") else default_deep_link
    )

    envelope: dict[str, Any] = {
        "alertId": alert_id,
        "eventType": wire_event_type,
        "category": category,
        "behavior": behavior,
        "burstCount": burst_count,
        "forceMaxAlarmVolume": force_max_volume,
        "title": title,
        "bodyLines": body_lines,
        "ackEndpoint": ack_endpoint,
        "deepLinkPath": deep_link_path,
        "targetAlertId": target_alert_id,
        "alertMode": alert_mode,
        "allowAck": allow_ack,
        "maxDurationMs": max_duration_ms,
        "sessionId": session_id_str,
        "arrivalId": raw_session_id,
        "bookingId": booking_id,
        "callId": call_id_str,
        "status": str(status_val).strip().lower() if status_val is not None else None,
        "configVersion": int(config_version) if config_version is not None else None,
        "tone": str(clean_data["tone"]).strip().lower()
        if clean_data.get("tone")
        else None,
        "audioSuppressed": bool(clean_data.get("audioSuppressed", False)),
        "audioSuppressReason": clean_data.get("audioSuppressReason"),
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return envelope


def _build_tenant_snapshot(db: Session, tenant_id: int) -> dict[str, Any]:
    """Build initial W3C SSE ``snapshot`` payload for a connecting mobile/browser client."""
    cfg = get_or_create_operational_settings(db, tenant_id)
    unacked_rows = (
        db.query(SmsArrivalSession, Booking)
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .filter(
            Booking.tenant_id == tenant_id,
            SmsArrivalSession.arrived_at.isnot(None),
            SmsArrivalSession.acknowledged_at.is_(None),
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
            SmsArrivalSession.deferred_loud_alert_at.is_(None),
        )
        .order_by(SmsArrivalSession.arrived_at.asc())
        .limit(50)
        .all()
    )
    active_arrivals: list[dict[str, Any]] = []
    for sess, booking in unacked_rows:
        active_arrivals.append(
            build_declarative_alert_envelope(
                "arrival_activated",
                {
                    "arrival_session_id": sess.id,
                    "booking_id": booking.id,
                    "title": "Customer Has Arrived",
                    "bodyLines": ["Customer is waiting."],
                    "alertMode": "ack_or_message",
                    "allowAck": True,
                },
            )
        )

    end_warning_rows = (
        db.query(SmsArrivalSession, Booking)
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .filter(
            Booking.tenant_id == tenant_id,
            SmsArrivalSession.booking_end_alarm_active.is_(True),
            SmsArrivalSession.booking_end_alarm_acked_at.is_(None),
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
        )
        .order_by(SmsArrivalSession.booking_end_alarm_at.asc())
        .limit(50)
        .all()
    )
    active_end_warnings: list[dict[str, Any]] = []
    for sess, booking in end_warning_rows:
        active_end_warnings.append(
            build_declarative_alert_envelope(
                "booking_end_warning",
                {
                    "arrival_session_id": sess.id,
                    "booking_id": booking.id,
                    "category": "booking_end_warning",
                    "behavior": "continuous_until_ack",
                    "targetAlertId": f"end_warning:{sess.id}",
                    "ackEndpoint": f"/api/mobile/arrivals/{sess.id}/ack-end-warning",
                    "maxDurationMs": 30_000,
                    "title": "Appointment Ending Soon",
                    "bodyLines": ["Appointment is ending soon."],
                },
            )
        )

    ringing_call_rows = (
        db.query(SmsArrivalCallSession, SmsArrivalSession, Booking)
        .join(
            SmsArrivalSession,
            SmsArrivalSession.id == SmsArrivalCallSession.arrival_session_id,
        )
        .join(Booking, Booking.id == SmsArrivalSession.booking_id)
        .filter(
            SmsArrivalCallSession.tenant_id == tenant_id,
            Booking.tenant_id == tenant_id,
            SmsArrivalCallSession.status == "ringing",
            SmsArrivalCallSession.ended_at.is_(None),
            SmsArrivalSession.status.notin_(["closed", "expired"]),
            SmsArrivalSession.closed_at.is_(None),
        )
        .order_by(SmsArrivalCallSession.created_at.asc())
        .limit(20)
        .all()
    )
    active_calls: list[dict[str, Any]] = []
    for call, sess, booking in ringing_call_rows:
        active_calls.append(
            build_declarative_alert_envelope(
                "incoming_call",
                {
                    "callId": str(call.id),
                    "arrival_session_id": sess.id,
                    "booking_id": booking.id,
                    "caller": call.caller,
                    "status": call.status,
                    "targetAlertId": f"call:{call.id}",
                    "title": "Incoming Customer Call",
                    "bodyLines": ["Guest is calling on their arrival link."],
                },
            )
        )

    return {
        "eventType": "snapshot",
        "configVersion": int(cfg.config_version),
        "frontendBuildId": _resolve_frontend_build_id(),
        "activeArrivals": active_arrivals,
        "activeEndWarnings": active_end_warnings,
        "activeCalls": active_calls,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/api/mobile/auth/login", response_model=MobileLoginResponse)
@router.post("/api/auth/login", response_model=MobileLoginResponse)
async def mobile_login(
    body: MobileLoginRequest,
    request: Request,
    response: Response,
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> MobileLoginResponse:
    """Authenticate an active user in the resolved tenant and issue HttpOnly cookie + JWT."""
    identifier = (body.username or body.login or "").strip()
    if not identifier or not body.password:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
        )

    user = (
        db.query(User)
        .filter(
            User.tenant_id == tenant.id,
            or_(User.login == identifier, User.email == identifier),
        )
        .first()
    )
    if not user or not verify_password(body.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect credentials.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is deactivated.",
        )

    token = create_access_token(
        {
            "sub": str(user.id),
            "role": user.role,
            "provider_id": user.provider_id,
            "tenant_id": user.tenant_id,
        }
    )

    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )

    try:
        record_session_event(
            tenant.id,
            "login",
            user_id=user.id,
            username=user.login or user.email,
            client_type="mobile",
        )
    except UserPresenceStorageError as exc:
        logger.warning(
            "Presence login event recording failed for tenant %s: %s",
            tenant.id,
            exc,
        )

    return MobileLoginResponse(
        authenticated=True,
        access_token=token,
        token_type="bearer",
    )


@router.post("/api/mobile/auth/logout", response_model=MobileLogoutResponse)
@router.post("/api/auth/logout", response_model=MobileLogoutResponse)
async def mobile_logout(
    request: Request,
    response: Response,
) -> MobileLogoutResponse:
    """Clear the mobile session cookie and record logout presence activity if authenticated."""
    raw_token = _extract_raw_token(
        request,
        request.headers.get("X-Token"),
        request.headers.get("Authorization"),
    )
    if raw_token:
        payload = decode_access_token(raw_token)
        if payload and payload.get("tenant_id") is not None:
            try:
                uid = int(payload["sub"]) if payload.get("sub") is not None else None
                record_session_event(
                    int(payload["tenant_id"]),
                    "logout",
                    user_id=uid,
                    client_type="mobile",
                )
            except (TypeError, ValueError, UserPresenceStorageError) as exc:
                logger.warning("Presence logout event recording failed: %s", exc)

    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        samesite="lax",
    )
    return MobileLogoutResponse(ok=True)


@router.get("/api/mobile/app-config", response_model=MobileAppConfigResponse)
@router.get("/api/user/app-config", response_model=MobileAppConfigResponse)
async def get_mobile_app_config(
    tenant: Tenant = Depends(get_current_tenant),
    _user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> MobileAppConfigResponse:
    """Return tenant-scoped runtime configuration for the Android user app."""
    cfg = get_or_create_operational_settings(db, tenant.id)
    db.commit()

    rows = (
        db.query(SmsAccount.sender_address)
        .filter(
            SmsAccount.tenant_id == tenant.id,
            SmsAccount.is_enabled.is_(True),
        )
        .order_by(SmsAccount.id.asc())
        .all()
    )
    account_sender_numbers = sorted(
        {
            addr.strip()
            for (addr,) in rows
            if isinstance(addr, str) and addr.strip()
        }
    )
    configured_numbers = [
        str(n).strip()
        for n in (cfg.arrival_trigger_sms_numbers_json or [])
        if str(n or "").strip()
    ]
    trigger_numbers = configured_numbers if configured_numbers else account_sender_numbers

    configured_keywords = [
        str(k).strip()
        for k in (cfg.arrival_trigger_sms_keywords_json or [])
        if str(k or "").strip()
    ]
    trigger_keywords = (
        configured_keywords
        if cfg.arrival_trigger_sms_keywords_json is not None
        else list(DEFAULT_ARRIVAL_SMS_KEYWORDS)
    )

    quick_replies = [
        {
            "slot": item["slot"],
            "label": item["label"],
            "message": item["message"],
        }
        for item in normalize_quick_replies(cfg.arrival_quick_replies_json)
    ]

    voice_guard_until = get_active_voice_guard(db, tenant.id)

    return MobileAppConfigResponse(
        configVersion=int(cfg.config_version),
        frontendBuildId=_resolve_frontend_build_id(),
        arrivalTriggerSmsNumbers=trigger_numbers,
        arrivalTriggerSmsKeywords=trigger_keywords,
        newBookingChimeCount=int(cfg.new_booking_chime_count),
        arrivalWindowBeforeMinutes=int(cfg.arrival_window_before_minutes),
        arrivalWindowAfterMinutes=int(cfg.arrival_window_after_minutes),
        voiceCallEnabled=bool(cfg.voice_call_enabled),
        arrivalChatEnabled=bool(cfg.arrival_chat_enabled),
        allowCallBeforeCheckin=bool(cfg.allow_call_before_checkin),
        requireCheckinForChatAndCall=bool(cfg.require_checkin_for_chat_and_call),
        webrtcIceServers=build_webrtc_ice_servers(cfg),
        webrtcForceRelay=bool(cfg.webrtc_force_relay),
        arrivalQuickReplies=quick_replies,
        voiceTriggerEnabled=bool(cfg.voice_trigger_enabled),
        voiceTriggerPhrase=cfg.voice_trigger_phrase,
        voiceTriggerMessage1=cfg.voice_trigger_message_1,
        voiceTriggerMessage2=cfg.voice_trigger_message_2,
        voiceGuardActive=voice_guard_until is not None,
        voiceGuardUntil=voice_guard_until.isoformat() if voice_guard_until else None,
        userAssistantAiEnabled=bool(
            True if cfg.user_assistant_ai_enabled is None else cfg.user_assistant_ai_enabled
        ),
        notifyOnlyDuringScheduledHours=bool(
            True
            if cfg.notify_only_during_scheduled_hours is None
            else cfg.notify_only_during_scheduled_hours
        ),
        audioNotifyBeforeShiftMinutes=int(
            30
            if cfg.audio_notify_before_shift_minutes is None
            else cfg.audio_notify_before_shift_minutes
        ),
        muteAudioDuringActiveBooking=bool(
            True
            if cfg.mute_audio_during_active_booking is None
            else cfg.mute_audio_during_active_booking
        ),
        showMessageAvatars=bool(
            True if cfg.show_message_avatars is None else cfg.show_message_avatars
        ),
        defaultStartPath="/admin/calendar",
        androidLatestVersionCode=int(settings.ANDROID_APP_VERSION_CODE),
        androidLatestVersionName=str(settings.ANDROID_APP_VERSION_NAME),
        androidApkUrl=str(settings.ANDROID_APP_DOWNLOAD_URL),
        androidReleaseNotes=str(settings.ANDROID_APP_RELEASE_NOTES),
        androidApkSha256=str(settings.ANDROID_APP_SHA256),
    )


@router.get(
    "/api/mobile/voice-trigger-settings",
    response_model=VoiceTriggerSettingsResponse,
)
@router.get(
    "/api/user/voice-trigger-settings",
    response_model=VoiceTriggerSettingsResponse,
)
async def get_mobile_voice_trigger_settings(
    tenant: Tenant = Depends(get_current_tenant),
    _user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> VoiceTriggerSettingsResponse:
    """Return tenant-scoped voice-activated offline deterrence settings."""
    cfg = get_or_create_operational_settings(db, tenant.id)
    db.commit()
    return VoiceTriggerSettingsResponse(
        voiceTriggerEnabled=bool(cfg.voice_trigger_enabled),
        voiceTriggerPhrase=cfg.voice_trigger_phrase,
        voiceTriggerMessage1=cfg.voice_trigger_message_1,
        voiceTriggerMessage2=cfg.voice_trigger_message_2,
        configVersion=int(cfg.config_version),
    )


@router.put(
    "/api/mobile/voice-trigger-settings",
    response_model=VoiceTriggerSettingsResponse,
)
@router.put(
    "/api/user/voice-trigger-settings",
    response_model=VoiceTriggerSettingsResponse,
)
async def update_mobile_voice_trigger_settings(
    payload: VoiceTriggerSettingsRequest,
    tenant: Tenant = Depends(get_current_tenant),
    _user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> VoiceTriggerSettingsResponse:
    """Persist tenant-scoped voice-trigger settings and emit config_updated SSE."""
    try:
        saved = save_voice_trigger_settings(
            db,
            tenant.id,
            enabled=payload.voiceTriggerEnabled,
            phrase=payload.voiceTriggerPhrase,
            message1=payload.voiceTriggerMessage1,
            message2=payload.voiceTriggerMessage2,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from None
    db.commit()
    return VoiceTriggerSettingsResponse(**saved)


@router.get("/api/mobile/events")
@router.get("/api/user/events")
async def stream_mobile_events(
    request: Request,
    tenant: Tenant = Depends(get_current_tenant),
    _user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> StreamingResponse:
    """Tenant-scoped W3C SSE stream emitting an initial ``snapshot`` frame followed by
    ``DeclarativeAlertEnvelope.kt``-compatible frames.
    """
    tenant_id = tenant.id
    db_bind = db.get_bind()
    user_id = _user.id
    username = _user.login or _user.email or f"user-{_user.id}"
    client_type = "android" if "android" in (request.headers.get("user-agent") or "").lower() else "web"
    snapshot_payload = _build_tenant_snapshot(db, tenant_id)
    db.commit()

    try:
        snapshot_seq = await _next_sse_event_id(tenant_id)
    except Exception as exc:
        logger.error(
            "Failed to allocate mobile SSE sequence ID from Redis for tenant %s: %s",
            tenant_id,
            exc,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Mobile event stream sequence store is unavailable.",
        ) from None

    replay_envelopes: list[dict[str, Any]] = [
        *list(snapshot_payload.get("activeArrivals") or []),
        *list(snapshot_payload.get("activeEndWarnings") or []),
        *list(snapshot_payload.get("activeCalls") or []),
    ]

    async def event_generator():
        conn_id: Optional[str] = None
        try:
            conn_id = register_connection(
                tenant_id,
                user_id=user_id,
                username=username,
                client_type=client_type,
            )
        except UserPresenceStorageError as exc:
            logger.warning(
                "Presence register failed for tenant %s SSE stream: %s",
                tenant_id,
                exc,
            )

        try:
            async with arrival_event_broker.subscribe_tenant(tenant_id) as queue:
                yield format_sse_event(
                    "snapshot",
                    snapshot_payload,
                    event_id=str(snapshot_seq),
                )
                for replay_envelope in replay_envelopes:
                    replay_event = replay_envelope.get("eventType") or "alert"
                    replay_seq = await _next_sse_event_id(tenant_id)
                    yield format_sse_event(
                        replay_event,
                        replay_envelope,
                        event_id=str(replay_seq),
                    )

                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event_type, data = await asyncio.wait_for(
                            queue.get(), timeout=_SSE_KEEPALIVE_SECONDS
                        )
                    except asyncio.TimeoutError:
                        yield format_sse_keepalive()
                        continue

                    envelope = build_declarative_alert_envelope(event_type, data)
                    wire_event = envelope.get("eventType") or event_type
                    if (
                        wire_event not in ("config_updated", "calendar_refresh", "ui_reload")
                        and envelope.get("behavior") != "silence"
                    ):
                        with Session(bind=db_bind) as alert_db:
                            quiet = evaluate_audio_quiet_rules(
                                alert_db,
                                tenant_id,
                                str(envelope.get("category") or ""),
                            )
                        envelope["audioSuppressed"] = bool(quiet["suppressed"])
                        envelope["audioSuppressReason"] = quiet["reason"]
                    seq = await _next_sse_event_id(tenant_id)
                    yield format_sse_event(
                        wire_event,
                        envelope,
                        event_id=str(seq),
                    )
        finally:
            if conn_id:
                try:
                    unregister_connection(
                        tenant_id,
                        conn_id,
                        user_id=user_id,
                        username=username,
                        client_type=client_type,
                    )
                except UserPresenceStorageError as exc:
                    logger.warning(
                        "Presence unregister failed for tenant %s SSE stream: %s",
                        tenant_id,
                        exc,
                    )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/api/mobile/arrivals/{arrival_id}/acknowledge",
    response_model=ArrivalAcknowledgeResponse,
    status_code=status.HTTP_200_OK,
)
async def mobile_acknowledge_arrival(
    arrival_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> ArrivalAcknowledgeResponse:
    """Acknowledge an arrived session for the active tenant from the mobile app."""
    try:
        mutation = acknowledge_arrival_service(
            db,
            tenant_id=tenant.id,
            arrival_id=arrival_id,
            actor_user_id=user.id,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None
    except ArrivalStateError:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Arrival must be recorded before acknowledgement.",
        ) from None
    db.commit()
    return ArrivalAcknowledgeResponse(
        status="acknowledged" if mutation.changed else "already_acknowledged",
        acknowledged_at=mutation.scoped.session.acknowledged_at,
    )


@router.post(
    "/api/mobile/arrivals/{arrival_id}/ack-end-warning",
    response_model=EndWarningAckResponse,
    status_code=status.HTTP_200_OK,
)
async def mobile_ack_end_warning(
    arrival_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> EndWarningAckResponse:
    """Acknowledge a booking-end warning alert for a tenant-owned arrival session and
    broadcast a ``silence`` event to all connected mobile/browser clients.
    """
    try:
        mutation = acknowledge_booking_end_warning(
            db,
            tenant_id=tenant.id,
            arrival_id=arrival_id,
            actor_user_id=user.id,
        )
    except ArrivalNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Arrival session not found.",
        ) from None

    db.commit()
    return EndWarningAckResponse(
        status="acknowledged" if mutation.changed else "already_acknowledged",
        arrival_id=mutation.scoped.session.id,
        acknowledged_at=mutation.scoped.session.booking_end_alarm_acked_at,
    )


_WORKFLOW_ACK_ALLOWED_ROLES = frozenset({"owner", "admin", "staff", "provider"})


def _resolve_mobile_workflow_provider_scope(user: User) -> Optional[int]:
    role = (user.role or "").strip().lower()
    if role not in _WORKFLOW_ACK_ALLOWED_ROLES:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Insufficient role to acknowledge appointment workflow alerts.",
        )
    if role == "provider":
        if user.provider_id is None:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Provider account is not linked to a provider profile.",
            )
        return user.provider_id
    return None


@router.post(
    "/api/mobile/appointment-workflows/alerts/ack",
    status_code=status.HTTP_200_OK,
)
async def mobile_ack_workflow_alerts(
    payload: Optional[dict[str, Any]] = Body(default=None),
    tenant: Tenant = Depends(get_current_tenant),
    user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Acknowledge Appointment Assistant alerts via mobile cookie or Bearer auth."""
    provider_id = _resolve_mobile_workflow_provider_scope(user)
    body = payload if isinstance(payload, dict) else {}
    raw_case_id = body.get("case_id") if body.get("case_id") is not None else body.get("caseId")
    case_id = int(raw_case_id) if raw_case_id is not None else None
    raw_msg_ids = body.get("message_ids") if body.get("message_ids") is not None else body.get("messageIds")
    message_ids = [int(mid) for mid in raw_msg_ids] if isinstance(raw_msg_ids, list) else None

    from ...services.booking.appointment_workflow_service import acknowledge_assistant_alerts

    result = acknowledge_assistant_alerts(
        db,
        tenant_id=tenant.id,
        provider_id=provider_id,
        case_id=case_id,
        message_ids=message_ids,
    )
    db.commit()
    return {
        "status": "acknowledged",
        "acked_messages": result["acked_messages"],
        "acked_cases": result["acked_cases"],
        "acknowledged_at": result["acknowledged_at"].isoformat(),
    }


@router.post(
    "/api/mobile/appointment-workflows/{case_id}/ack",
    status_code=status.HTTP_200_OK,
)
async def mobile_ack_workflow_case(
    case_id: DatabaseId,
    tenant: Tenant = Depends(get_current_tenant),
    user: User = Depends(get_current_mobile_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Acknowledge a specific Appointment Assistant case alert via mobile cookie or Bearer auth."""
    provider_id = _resolve_mobile_workflow_provider_scope(user)

    from ...services.booking.appointment_workflow_service import acknowledge_assistant_alerts

    result = acknowledge_assistant_alerts(
        db,
        tenant_id=tenant.id,
        provider_id=provider_id,
        case_id=case_id,
    )
    db.commit()
    return {
        "status": "acknowledged",
        "case_id": case_id,
        "acked_messages": result["acked_messages"],
        "acked_cases": result["acked_cases"],
        "acknowledged_at": result["acknowledged_at"].isoformat(),
    }
