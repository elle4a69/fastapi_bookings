"""Authenticated, tenant-scoped Web Push (VAPID) subscription and delivery service.

Security & fail-closed invariants:
- Never auto-generates ephemeral VAPID keys on disk or in memory.
- Fails closed with ``WebPushUnavailableError`` whenever ``VAPID_PUBLIC_KEY`` or
  ``VAPID_PRIVATE_KEY`` is unset.
- Never includes customer PII (names, phones, emails, or chat content) in Web
  Push notification payloads.
- Auto-deactivates subscriptions returning HTTP 404 or 410 Gone from the push
  service and increments ``failed_count`` on transient errors.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
from typing import Iterable, Optional

from pywebpush import WebPushException, webpush
from sqlalchemy.orm import Session

from ...core.config import settings
from ...models.web_push import WebPushSubscription

logger = logging.getLogger(__name__)

_DEFAULT_VAPID_SUBJECT = "mailto:notifications@fastapibookings.local"
_DEFAULT_ARRIVAL_URL = "/admin/sms-assistant?tab=arrivals"


class WebPushUnavailableError(RuntimeError):
    """Raised when Web Push VAPID keys are not configured."""


@dataclass(frozen=True)
class WebPushDeliveryResult:
    attempted: int
    sent: int
    deactivated: int
    failed: int


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def is_web_push_configured() -> bool:
    """Return True only when both VAPID public and private keys are configured."""

    return bool(
        (settings.VAPID_PUBLIC_KEY or "").strip()
        and (settings.VAPID_PRIVATE_KEY or "").strip()
    )


def get_vapid_public_key() -> str:
    """Return the configured VAPID public key or fail closed."""

    if not is_web_push_configured():
        raise WebPushUnavailableError("Web Push VAPID keys are not configured.")
    return settings.VAPID_PUBLIC_KEY.strip()


def _get_vapid_credentials() -> tuple[str, dict[str, str]]:
    if not is_web_push_configured():
        raise WebPushUnavailableError("Web Push VAPID keys are not configured.")
    subject = (settings.VAPID_SUBJECT or "").strip() or _DEFAULT_VAPID_SUBJECT
    return settings.VAPID_PRIVATE_KEY.strip(), {"sub": subject}


def hash_push_endpoint(endpoint: str) -> str:
    """Return a deterministic SHA-256 hex digest for a push endpoint URL."""

    normalized = (endpoint or "").strip()
    if not normalized:
        raise ValueError("Push subscription endpoint must not be empty.")
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _validate_endpoint(endpoint: str) -> str:
    cleaned = (endpoint or "").strip()
    if not cleaned.startswith("https://"):
        raise ValueError("Push subscription endpoint must use HTTPS.")
    if len(cleaned) > 2048:
        raise ValueError("Push subscription endpoint exceeds maximum length.")
    return cleaned


def upsert_subscription(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    endpoint: str,
    p256dh: str,
    auth: str,
    user_agent: Optional[str] = None,
) -> WebPushSubscription:
    """Create or reactivate a Web Push subscription scoped to (tenant_id, user_id)."""

    if not is_web_push_configured():
        raise WebPushUnavailableError("Web Push VAPID keys are not configured.")

    cleaned_endpoint = _validate_endpoint(endpoint)
    cleaned_p256dh = (p256dh or "").strip()
    cleaned_auth = (auth or "").strip()
    if not cleaned_p256dh or not cleaned_auth:
        raise ValueError("Push subscription keys (p256dh and auth) are required.")

    endpoint_hash = hash_push_endpoint(cleaned_endpoint)
    now = _utcnow()
    trimmed_ua = (user_agent or "").strip()[:255] or None

    existing = (
        db.query(WebPushSubscription)
        .filter(
            WebPushSubscription.tenant_id == tenant_id,
            WebPushSubscription.user_id == user_id,
            WebPushSubscription.endpoint_hash == endpoint_hash,
        )
        .first()
    )
    if existing is not None:
        existing.endpoint = cleaned_endpoint
        existing.p256dh = cleaned_p256dh
        existing.auth = cleaned_auth
        existing.user_agent = trimmed_ua
        existing.is_active = True
        existing.failed_count = 0
        existing.updated_at = now
        db.flush()
        return existing

    subscription = WebPushSubscription(
        tenant_id=tenant_id,
        user_id=user_id,
        endpoint=cleaned_endpoint,
        endpoint_hash=endpoint_hash,
        p256dh=cleaned_p256dh,
        auth=cleaned_auth,
        user_agent=trimmed_ua,
        is_active=True,
        failed_count=0,
        created_at=now,
        updated_at=now,
    )
    db.add(subscription)
    db.flush()
    return subscription


def revoke_subscription(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
    endpoint: str,
) -> bool:
    """Deactivate a subscription strictly owned by (tenant_id, user_id)."""

    endpoint_hash = hash_push_endpoint(endpoint)
    existing = (
        db.query(WebPushSubscription)
        .filter(
            WebPushSubscription.tenant_id == tenant_id,
            WebPushSubscription.user_id == user_id,
            WebPushSubscription.endpoint_hash == endpoint_hash,
            WebPushSubscription.is_active.is_(True),
        )
        .first()
    )
    if existing is None:
        return False
    existing.is_active = False
    existing.updated_at = _utcnow()
    db.flush()
    return True


def _extract_webpush_status_code(exc: WebPushException) -> Optional[int]:
    response = getattr(exc, "response", None)
    if response is None:
        return None
    status_code = getattr(response, "status_code", None)
    try:
        return int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        return None


async def _dispatch_to_subscriptions(
    db: Session,
    *,
    subscriptions: Iterable[WebPushSubscription],
    payload: dict,
) -> WebPushDeliveryResult:
    vapid_private_key, vapid_claims = _get_vapid_credentials()
    serialized = json.dumps(payload, separators=(",", ":"), sort_keys=True)

    attempted = 0
    sent = 0
    deactivated = 0
    failed = 0
    now = _utcnow()

    for sub in subscriptions:
        attempted += 1
        subscription_info = {
            "endpoint": sub.endpoint,
            "keys": {
                "p256dh": sub.p256dh,
                "auth": sub.auth,
            },
        }
        try:
            await asyncio.to_thread(
                webpush,
                subscription_info=subscription_info,
                data=serialized,
                vapid_private_key=vapid_private_key,
                vapid_claims=dict(vapid_claims),
                timeout=10,
            )
            sub.last_used_at = now
            sub.failed_count = 0
            sub.updated_at = now
            sent += 1
        except WebPushException as exc:
            status_code = _extract_webpush_status_code(exc)
            if status_code in (404, 410):
                sub.is_active = False
                sub.updated_at = now
                deactivated += 1
                logger.info(
                    "web_push_subscription_deactivated status_code=%s subscription_id=%s",
                    status_code,
                    sub.id,
                )
            else:
                sub.failed_count = (sub.failed_count or 0) + 1
                sub.updated_at = now
                failed += 1
                logger.warning(
                    "web_push_delivery_failed status_code=%s subscription_id=%s",
                    status_code,
                    sub.id,
                )
        except Exception:
            sub.failed_count = (sub.failed_count or 0) + 1
            sub.updated_at = now
            failed += 1
            logger.warning("web_push_delivery_error subscription_id=%s", sub.id)

    db.flush()
    return WebPushDeliveryResult(
        attempted=attempted,
        sent=sent,
        deactivated=deactivated,
        failed=failed,
    )


async def send_tenant_arrival_push(
    db: Session,
    *,
    tenant_id: int,
    arrival_session_id: int,
    booking_id: int,
    alert_sequence: int = 1,
) -> WebPushDeliveryResult:
    """Dispatch a PII-free structural arrival alert to all active tenant staff subscriptions."""

    if not is_web_push_configured():
        raise WebPushUnavailableError("Web Push VAPID keys are not configured.")

    subscriptions = (
        db.query(WebPushSubscription)
        .filter(
            WebPushSubscription.tenant_id == tenant_id,
            WebPushSubscription.is_active.is_(True),
        )
        .all()
    )
    if not subscriptions:
        return WebPushDeliveryResult(attempted=0, sent=0, deactivated=0, failed=0)

    # Strictly structural PII-free notification payload.
    payload = {
        "type": "arrival_alert",
        "title": "Customer Arrival Alert",
        "body": f"A guest is waiting for Booking #{booking_id}.",
        "tag": f"arrival-{arrival_session_id}",
        "url": _DEFAULT_ARRIVAL_URL,
        "arrival_session_id": arrival_session_id,
        "booking_id": booking_id,
        "alert_sequence": alert_sequence,
    }
    return await _dispatch_to_subscriptions(
        db,
        subscriptions=subscriptions,
        payload=payload,
    )


async def send_user_test_push(
    db: Session,
    *,
    tenant_id: int,
    user_id: int,
) -> WebPushDeliveryResult:
    """Send a PII-free structural test notification to the current user's active subscriptions."""

    if not is_web_push_configured():
        raise WebPushUnavailableError("Web Push VAPID keys are not configured.")

    subscriptions = (
        db.query(WebPushSubscription)
        .filter(
            WebPushSubscription.tenant_id == tenant_id,
            WebPushSubscription.user_id == user_id,
            WebPushSubscription.is_active.is_(True),
        )
        .all()
    )
    if not subscriptions:
        raise LookupError("No active Web Push subscription found for this user.")

    payload = {
        "type": "push_test",
        "title": "Arrival Alerts Enabled",
        "body": "You will receive browser notifications when guests check in.",
        "tag": f"push-test-{user_id}",
        "url": _DEFAULT_ARRIVAL_URL,
    }
    return await _dispatch_to_subscriptions(
        db,
        subscriptions=subscriptions,
        payload=payload,
    )
