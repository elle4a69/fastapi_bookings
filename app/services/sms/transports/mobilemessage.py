import hashlib
import hmac
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

import httpx
from fastapi import HTTPException, Request

from .base import (
    DeliveryUpdate,
    NormalizedInboundMessage,
    OutboundSmsCommand,
    SmsTransportAdapter,
    TransportSendResult,
    normalize_sms_destination,
)
from ....models.sms_account import SmsAccount

logger = logging.getLogger(__name__)

API_BASE_URL = "https://api.mobilemessage.com.au/v1"

_FAILED_DELIVERY_STATUSES = {"failed", "undelivered", "expired", "rejected", "error"}


def _extract_bearer_token(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header:
        return None
    parts = auth_header.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def _parse_iso_timestamp(value: Any) -> datetime:
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


class MobileMessageAdapter(SmsTransportAdapter):
    transport_type: str = "mobilemessage"

    async def verify_webhook(self, request: Request, account: SmsAccount) -> None:
        """Verify MobileMessage webhook shared secret using constant-time comparison."""
        creds = account.credentials or {}
        signing_secret = str(creds.get("mobilemessage_signing_secret") or "").strip()
        if signing_secret:
            # Mobile Message signs the exact request bytes, not re-encoded JSON.
            # Signed mode is exclusive: legacy shared-token headers never bypass it.
            timestamp = request.headers.get("X-MM-Timestamp", "")
            signature = request.headers.get("X-MM-Signature", "")
            if (not timestamp.isascii() or not timestamp.isdecimal() or len(timestamp) > 12
                    or not re.fullmatch(r"[0-9a-f]{64}", signature)
                    or abs(time.time() - int(timestamp)) > 300):
                raise HTTPException(status_code=403, detail="Invalid webhook signature.")
            raw = await request.body()
            expected = hmac.new(signing_secret.encode("utf-8"),
                timestamp.encode("ascii") + b"." + raw, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, signature):
                raise HTTPException(status_code=403, detail="Invalid webhook signature.")
            return
        expected_secret = str(creds.get("webhook_secret") or "").strip()
        if not expected_secret:
            logger.warning("MobileMessage webhook rejected: webhook_secret not configured for account_id=%s", account.id)
            raise HTTPException(
                status_code=401,
                detail="Webhook secret is not configured for this SMS account.",
            )

        candidates = [
            request.headers.get("X-Webhook-Secret"),
            _extract_bearer_token(request.headers.get("Authorization")),
            request.query_params.get("secret"),
        ]
        for candidate in candidates:
            if candidate and hmac.compare_digest(candidate.strip(), expected_secret):
                return

        logger.warning("MobileMessage webhook rejected: invalid secret for account_id=%s", account.id)
        raise HTTPException(status_code=403, detail="Invalid webhook secret.")

    async def parse_inbound(self, request: Request, account: SmsAccount) -> NormalizedInboundMessage:
        """Parse and validate an inbound MobileMessage SMS webhook payload."""
        body_bytes = await request.body()
        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.") from exc

        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object.")

        raw_sender = payload.get("sender") or payload.get("from") or ""
        sender = self.normalise_address(str(raw_sender))
        if not sender:
            raise HTTPException(status_code=422, detail="Invalid or missing inbound sender phone number.")

        raw_to = payload.get("to") or payload.get("recipient") or ""
        expected_to = self.normalise_address(account.sender_address) if account.sender_address else None
        if raw_to:
            normalized_to = self.normalise_address(str(raw_to))
            if not normalized_to or (expected_to and normalized_to != expected_to):
                logger.warning(
                    "MobileMessage inbound webhook rejected: destination mismatch for account_id=%s",
                    account.id,
                )
                raise HTTPException(
                    status_code=403,
                    detail="Inbound webhook destination does not match configured SMS account.",
                )
        else:
            normalized_to = expected_to or ""

        raw_body = payload.get("message") if payload.get("message") is not None else payload.get("body", "")
        event_key = str(payload.get("message_id") or payload.get("id") or "").strip()
        if not event_key:
            event_key = hashlib.sha256(body_bytes).hexdigest()

        received_at = _parse_iso_timestamp(payload.get("received_at") or payload.get("timestamp"))

        return NormalizedInboundMessage(
            event_key=event_key,
            sender=sender,
            to=normalized_to,
            body=str(raw_body),
            received_at=received_at,
            media_urls=[],
            raw_payload=json.dumps(payload),
        )

    async def send(self, account: SmsAccount, command: OutboundSmsCommand) -> TransportSendResult:
        """Deliver an outbound SMS via MobileMessage.com.au (SMS-only; fails closed on MMS)."""
        if command.attachments:
            return TransportSendResult(
                status="error",
                error_code="MMS_NOT_SUPPORTED",
                error_message="MobileMessage transport supports SMS only; MMS attachments are not supported.",
                retryable=False,
            )

        normalized_to = self.normalise_address(command.to)
        if not normalized_to:
            return TransportSendResult(
                status="error",
                error_code="INVALID_DESTINATION",
                error_message="Invalid destination phone number.",
                retryable=False,
            )

        creds = account.credentials or {}
        username = str(creds.get("username") or "").strip()
        password = str(creds.get("password") or "").strip()
        if not username or not password:
            return TransportSendResult(
                status="error",
                error_code="MISSING_CREDENTIALS",
                error_message="MobileMessage username and password credentials are required.",
                retryable=False,
            )

        sender = str(creds.get("sender") or account.sender_address or "").strip()
        if not sender:
            return TransportSendResult(
                status="error",
                error_code="MISSING_SENDER",
                error_message="MobileMessage sender address is required.",
                retryable=False,
            )

        url = f"{API_BASE_URL}/messages"
        headers: Dict[str, str] = {
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if command.idempotency_key:
            headers["Idempotency-Key"] = command.idempotency_key

        request_payload = {
            "messages": [
                {
                    "to": normalized_to,
                    "message": command.body,
                    "sender": sender,
                }
            ]
        }

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(
                    url,
                    json=request_payload,
                    headers=headers,
                    auth=(username, password),
                )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            logger.warning("MobileMessage network error for account_id=%s: %s", account.id, type(exc).__name__)
            return TransportSendResult(
                status="error",
                error_code="NETWORK_ERROR",
                error_message=f"MobileMessage network error: {type(exc).__name__}",
                retryable=True,
            )

        raw_text = response.text[:1000]
        if response.status_code >= 400:
            retryable = response.status_code == 429 or response.status_code >= 500
            return TransportSendResult(
                status="error",
                error_code=f"HTTP_{response.status_code}",
                error_message=f"MobileMessage API returned HTTP {response.status_code}.",
                raw_response=raw_text,
                retryable=retryable,
            )

        try:
            data = response.json()
        except Exception:
            return TransportSendResult(
                status="error",
                error_code="INVALID_RESPONSE",
                error_message="MobileMessage API returned non-JSON response.",
                raw_response=raw_text,
                retryable=True,
            )

        if not isinstance(data, dict):
            return TransportSendResult(
                status="error",
                error_code="INVALID_RESPONSE",
                error_message="MobileMessage API response must be a JSON object.",
                raw_response=raw_text,
                retryable=False,
            )

        top_status = str(data.get("status") or "").strip().lower()
        if top_status in {"error", "failed"} or data.get("error"):
            return TransportSendResult(
                status="error",
                error_code="CARRIER_ERROR",
                error_message=str(data.get("error") or data.get("message") or "MobileMessage rejected the message."),
                raw_response=raw_text,
                retryable=False,
            )

        items = data.get("results") or data.get("messages")
        first_item = items[0] if isinstance(items, list) and items and isinstance(items[0], dict) else None
        if first_item is not None:
            item_status = str(first_item.get("status") or "").strip().lower()
            if item_status in {"error", "failed"} or first_item.get("error"):
                return TransportSendResult(
                    status="error",
                    error_code="CARRIER_ERROR",
                    error_message=str(
                        first_item.get("error")
                        or first_item.get("message")
                        or "MobileMessage rejected the recipient message."
                    ),
                    raw_response=raw_text,
                    retryable=False,
                )

        provider_message_id = (
            (first_item.get("message_id") or first_item.get("id")) if first_item else None
        ) or data.get("message_id") or data.get("id")

        if not provider_message_id:
            return TransportSendResult(
                status="error",
                error_code="MISSING_MESSAGE_ID",
                error_message="MobileMessage response did not include a message_id.",
                raw_response=raw_text,
                retryable=False,
            )

        return TransportSendResult(
            status="success",
            provider_message_id=str(provider_message_id),
            raw_response=raw_text,
            retryable=False,
        )

    async def parse_delivery_receipt(self, request: Request, account: SmsAccount) -> DeliveryUpdate:
        """Parse a MobileMessage delivery receipt webhook payload."""
        body_bytes = await request.body()
        try:
            payload = json.loads(body_bytes.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON delivery receipt payload.") from exc

        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Delivery receipt payload must be a JSON object.")

        provider_message_id = str(payload.get("message_id") or payload.get("id") or "").strip()
        if not provider_message_id:
            raise HTTPException(status_code=422, detail="Delivery receipt missing message_id.")

        raw_status = str(payload.get("status") or "").strip().lower()
        if not raw_status:
            raise HTTPException(status_code=422, detail="Delivery receipt missing status.")

        normalized_status = "failed" if raw_status in _FAILED_DELIVERY_STATUSES else raw_status

        return DeliveryUpdate(
            provider_message_id=provider_message_id,
            status=normalized_status,
            error_code=payload.get("error_code"),
            error_message=payload.get("error_message") or payload.get("error"),
            raw_payload=json.dumps(payload),
        )

    def normalise_address(self, value: str) -> Optional[str]:
        return normalize_sms_destination(value)
