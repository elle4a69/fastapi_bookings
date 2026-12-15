import base64
import hashlib
import hmac
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
from fastapi import HTTPException, Request

from .base import (
    DeliveryUpdate,
    IgnoredWebhookEvent,
    NormalizedInboundMessage,
    OutboundSmsCommand,
    SmsTransportAdapter,
    TransportSendResult,
    normalize_sms_destination,
)
from ....models.sms_account import SmsAccount

logger = logging.getLogger(__name__)

MESSAGE_ENDPOINT_SUFFIX = "/api/3rdparty/v1/message"

_STATUS_MAP = {
    "sms:delivered": "delivered",
    "delivered": "delivered",
    "sms:sent": "sent",
    "sent": "sent",
    "sms:failed": "failed",
    "failed": "failed",
    "pending": "pending",
    "processed": "pending",
}

_ACCEPTED_INBOUND_EVENTS = frozenset({"sms:received", "mms:downloaded"})
_TELSTRA_SUFFIX_RE = re.compile(r"\s*\*/=[A-Za-z0-9+/=_-]{4,16}\s*$")


def _strip_telstra_suffix(text: str) -> str:
    """Strip trailing Telstra carrier hash suffixes such as '*/=AbCd1234'."""
    if not text:
        return ""
    return _TELSTRA_SUFFIX_RE.sub("", text)


def _extract_mms_body(payload: Dict[str, Any]) -> str:
    """Extract readable text from an android-sms-gateway mms:downloaded payload."""
    segments: List[str] = []
    subject = payload.get("subject")
    if isinstance(subject, str) and subject.strip():
        segments.append(subject.strip())

    direct_msg = payload.get("message") if payload.get("message") is not None else payload.get("body")
    if isinstance(direct_msg, str) and direct_msg.strip():
        segments.append(direct_msg.strip())

    raw_parts = payload.get("parts")
    if not isinstance(raw_parts, list):
        raw_parts = payload.get("attachments")
    if isinstance(raw_parts, list):
        for part in raw_parts:
            if not isinstance(part, dict):
                continue
            ctype = str(part.get("contentType") or part.get("content_type") or part.get("mimeType") or "").strip().lower()
            if not ctype.startswith("text/plain"):
                continue
            part_text = ""
            if isinstance(part.get("text"), str) and part["text"].strip():
                part_text = part["text"].strip()
            elif isinstance(part.get("content"), str) and part["content"].strip():
                part_text = part["content"].strip()
            elif isinstance(part.get("data"), str) and part["data"].strip():
                raw_data = part["data"].strip()
                try:
                    decoded = base64.b64decode(raw_data, validate=True).decode("utf-8", errors="replace").strip()
                    part_text = decoded
                except Exception:
                    part_text = raw_data
            if part_text and part_text not in segments:
                segments.append(part_text)

    if segments:
        return "\n".join(segments)
    return "[MMS attachment received]"


def _extract_bearer_token(auth_header: Optional[str]) -> Optional[str]:
    if not auth_header:
        return None
    parts = auth_header.strip().split(" ", 1)
    if len(parts) == 2 and parts[0].lower() == "bearer":
        return parts[1].strip()
    return None


def _normalize_message_endpoint(raw_base_url: str) -> Optional[str]:
    base = raw_base_url.strip().rstrip("/")
    if not (base.startswith("http://") or base.startswith("https://")):
        return None
    lower = base.lower()
    if lower.endswith(MESSAGE_ENDPOINT_SUFFIX):
        base = base[: -len(MESSAGE_ENDPOINT_SUFFIX)].rstrip("/")
    return f"{base}{MESSAGE_ENDPOINT_SUFFIX}"


def _parse_iso_timestamp(value: Any) -> datetime:
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return datetime.now(timezone.utc)


class AndroidSmsGatewayAdapter(SmsTransportAdapter):
    transport_type: str = "android_gateway"

    async def verify_webhook(self, request: Request, account: SmsAccount) -> None:
        """Verify Android SMS Gateway webhook secret or HMAC-SHA256 X-Signature."""
        creds = account.credentials or {}
        expected_secret = str(creds.get("webhook_secret") or "").strip()
        if not expected_secret:
            logger.warning(
                "Android SMS Gateway webhook rejected: webhook_secret not configured for account_id=%s",
                account.id,
            )
            raise HTTPException(
                status_code=401,
                detail="Webhook secret is not configured for this SMS account.",
            )

        candidates = [
            request.headers.get("X-Webhook-Secret"),
            request.headers.get("X-Gateway-Secret"),
            _extract_bearer_token(request.headers.get("Authorization")),
            request.query_params.get("secret"),
        ]
        for candidate in candidates:
            if candidate and hmac.compare_digest(candidate.strip(), expected_secret):
                return

        signature_header = (request.headers.get("X-Signature") or "").strip()
        if signature_header:
            raw_body = await request.body()
            provided_sig = signature_header
            if provided_sig.lower().startswith("sha256="):
                provided_sig = provided_sig[7:].strip()
            expected_sig = hmac.new(
                expected_secret.encode("utf-8"),
                raw_body,
                hashlib.sha256,
            ).hexdigest()
            if hmac.compare_digest(provided_sig.lower(), expected_sig.lower()):
                return

        logger.warning(
            "Android SMS Gateway webhook rejected: invalid secret/signature for account_id=%s",
            account.id,
        )
        raise HTTPException(status_code=403, detail="Invalid webhook secret or signature.")

    async def parse_inbound(self, request: Request, account: SmsAccount) -> NormalizedInboundMessage:
        """Parse an inbound Android SMS Gateway webhook (sms:received or mms:downloaded)."""
        body_bytes = await request.body()
        try:
            data = json.loads(body_bytes.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.") from exc

        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="Webhook payload must be a JSON object.")

        event = data.get("event")
        event_lower = str(event).strip().lower() if event is not None else "sms:received"
        if event is not None and event_lower not in _ACCEPTED_INBOUND_EVENTS:
            raise IgnoredWebhookEvent(event=str(event))

        payload = data.get("payload") if isinstance(data.get("payload"), dict) else data

        raw_sender = (
            payload.get("phoneNumber")
            or payload.get("sender")
            or payload.get("from")
            or ""
        )
        sender = self.normalise_address(str(raw_sender))
        if not sender:
            raise HTTPException(status_code=422, detail="Invalid or missing inbound sender phone number.")

        raw_to = payload.get("to") or account.sender_address or ""
        normalized_to = self.normalise_address(str(raw_to)) or ""

        if event_lower == "mms:downloaded":
            raw_body = _extract_mms_body(payload)
        else:
            raw_body = payload.get("message") if payload.get("message") is not None else payload.get("body", "")

        cleaned_body = _strip_telstra_suffix(str(raw_body))
        if cleaned_body.strip().lower() == "doorbell":
            raise IgnoredWebhookEvent(
                event="doorbell_ack",
                detail="Ignored Android gateway doorbell wake-up ping.",
            )

        event_key = str(
            payload.get("messageId")
            or payload.get("id")
            or data.get("webhookId")
            or data.get("id")
            or ""
        ).strip()
        if not event_key:
            event_key = hashlib.sha256(body_bytes).hexdigest()

        received_at = _parse_iso_timestamp(
            payload.get("receivedAt") or payload.get("received_at") or data.get("timestamp")
        )

        raw_media = payload.get("media_urls")
        media_urls: List[str] = [str(u) for u in raw_media if isinstance(u, str)] if isinstance(raw_media, list) else []

        return NormalizedInboundMessage(
            event_key=event_key,
            sender=sender,
            to=normalized_to,
            body=cleaned_body,
            received_at=received_at,
            media_urls=media_urls,
            raw_payload=json.dumps(data),
        )

    async def send(self, account: SmsAccount, command: OutboundSmsCommand) -> TransportSendResult:
        """Deliver an outbound SMS or MMS via tenant-scoped android-sms-gateway."""
        normalized_to = self.normalise_address(command.to)
        if not normalized_to:
            return TransportSendResult(
                status="error",
                error_code="INVALID_DESTINATION",
                error_message="Invalid destination phone number.",
                retryable=False,
            )

        creds = account.credentials or {}
        raw_base_url = str(creds.get("base_url") or creds.get("gateway_url") or "").strip()
        username = str(creds.get("username") or "").strip()
        password = str(creds.get("password") or "").strip()
        if not raw_base_url or not username or not password:
            return TransportSendResult(
                status="error",
                error_code="MISSING_CREDENTIALS",
                error_message="Android SMS Gateway requires base_url, username, and password credentials.",
                retryable=False,
            )

        endpoint = _normalize_message_endpoint(raw_base_url)
        if not endpoint:
            return TransportSendResult(
                status="error",
                error_code="INVALID_GATEWAY_URL",
                error_message="Android SMS Gateway base_url must start with http:// or https://.",
                retryable=False,
            )

        sim_number: Optional[int] = None
        raw_sim = creds.get("sim_number")
        if raw_sim is not None and str(raw_sim).strip() != "":
            try:
                sim_number = int(raw_sim)
            except (TypeError, ValueError):
                return TransportSendResult(
                    status="error",
                    error_code="INVALID_SIM_NUMBER",
                    error_message="Android SMS Gateway sim_number must be an integer between 1 and 3.",
                    retryable=False,
                )
            if sim_number < 1 or sim_number > 3:
                return TransportSendResult(
                    status="error",
                    error_code="INVALID_SIM_NUMBER",
                    error_message="Android SMS Gateway sim_number must be between 1 and 3.",
                    retryable=False,
                )

        msg_uuid = (
            str(uuid.uuid5(uuid.NAMESPACE_URL, command.idempotency_key))
            if command.idempotency_key
            else str(uuid.uuid4())
        )

        payload: Dict[str, Any] = {
            "id": msg_uuid,
            "phoneNumbers": [f"+{normalized_to.lstrip('+')}"],
        }
        if command.attachments:
            payload["mmsMessage"] = {
                "text": command.body,
                "attachments": command.attachments,
            }
        else:
            payload["textMessage"] = {
                "text": command.body,
            }

        if sim_number is not None:
            payload["simNumber"] = sim_number

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                response = await client.post(
                    endpoint,
                    json=payload,
                    headers={
                        "Accept": "application/json",
                        "Content-Type": "application/json",
                    },
                    auth=(username, password),
                )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            logger.warning("Android SMS Gateway network error for account_id=%s: %s", account.id, type(exc).__name__)
            return TransportSendResult(
                status="error",
                error_code="NETWORK_ERROR",
                error_message=f"Android SMS Gateway network error: {type(exc).__name__}",
                retryable=True,
            )

        raw_text = response.text[:1000]
        if response.status_code >= 400:
            retryable = response.status_code == 429 or response.status_code >= 500
            return TransportSendResult(
                status="error",
                error_code=f"HTTP_{response.status_code}",
                error_message=f"Android SMS Gateway API returned HTTP {response.status_code}.",
                raw_response=raw_text,
                retryable=retryable,
            )

        try:
            data = response.json()
        except Exception:
            return TransportSendResult(
                status="error",
                error_code="INVALID_RESPONSE",
                error_message="Android SMS Gateway returned non-JSON response.",
                raw_response=raw_text,
                retryable=True,
            )

        if not isinstance(data, dict):
            return TransportSendResult(
                status="error",
                error_code="INVALID_RESPONSE",
                error_message="Android SMS Gateway response must be a JSON object.",
                raw_response=raw_text,
                retryable=False,
            )

        state = str(data.get("state") or "").strip().lower()
        if state == "failed":
            return TransportSendResult(
                status="error",
                error_code="GATEWAY_SEND_FAILED",
                error_message=str(data.get("error") or "Android SMS Gateway reported failed message state."),
                raw_response=raw_text,
                retryable=False,
            )

        recipients = data.get("recipients")
        if isinstance(recipients, list):
            for rec in recipients:
                if isinstance(rec, dict) and str(rec.get("state") or "").strip().lower() == "failed":
                    return TransportSendResult(
                        status="error",
                        error_code="GATEWAY_RECIPIENT_FAILED",
                        error_message=str(
                            rec.get("error") or "Android SMS Gateway reported failed recipient delivery."
                        ),
                        raw_response=raw_text,
                        retryable=False,
                    )

        provider_message_id = str(data.get("id") or msg_uuid)
        if state in {"pending", "processed"}:
            initial_delivery_status = "pending"
        elif state == "delivered":
            initial_delivery_status = "delivered"
        else:
            initial_delivery_status = "sent"
        return TransportSendResult(
            status="success",
            provider_message_id=provider_message_id,
            delivery_status=initial_delivery_status,
            raw_response=raw_text,
            retryable=False,
        )

    async def fetch_message_status(
        self,
        account: SmsAccount,
        provider_message_id: str,
    ) -> Optional[DeliveryUpdate]:
        """Poll GET /api/3rdparty/v1/message/{id} on android-sms-gateway for real delivery state."""
        creds = account.credentials or {}
        raw_base_url = str(creds.get("base_url") or creds.get("gateway_url") or "").strip()
        username = str(creds.get("username") or "").strip()
        password = str(creds.get("password") or "").strip()
        if not raw_base_url or not username or not password:
            return None

        endpoint = _normalize_message_endpoint(raw_base_url)
        if not endpoint:
            return None

        status_url = f"{endpoint}/{provider_message_id}"
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    status_url,
                    headers={"Accept": "application/json"},
                    auth=(username, password),
                )
        except (httpx.TimeoutException, httpx.RequestError) as exc:
            logger.warning(
                "Android SMS Gateway status poll network error for account_id=%s message=%s: %s",
                account.id,
                provider_message_id,
                type(exc).__name__,
            )
            return None

        if response.status_code >= 400:
            logger.warning(
                "Android SMS Gateway status poll returned HTTP %s for account_id=%s message=%s",
                response.status_code,
                account.id,
                provider_message_id,
            )
            return None

        try:
            data = response.json()
        except Exception:
            return None
        if not isinstance(data, dict):
            return None

        raw_state = str(data.get("state") or "").strip().lower()
        error_message = data.get("error")
        recipients = data.get("recipients")
        if isinstance(recipients, list):
            for rec in recipients:
                if not isinstance(rec, dict):
                    continue
                rec_state = str(rec.get("state") or "").strip().lower()
                if rec_state == "failed":
                    raw_state = "failed"
                    error_message = rec.get("error") or error_message
                    break
                if rec_state in {"delivered", "sent"} and raw_state in {"", "pending", "processed"}:
                    raw_state = rec_state

        if not raw_state:
            return None

        normalized_status = _STATUS_MAP.get(raw_state, raw_state)
        return DeliveryUpdate(
            provider_message_id=str(data.get("id") or provider_message_id),
            status=normalized_status,
            error_code=data.get("errorCode") or data.get("error_code"),
            error_message=str(error_message) if error_message else None,
            raw_payload=response.text[:1000],
        )

    async def parse_delivery_receipt(self, request: Request, account: SmsAccount) -> DeliveryUpdate:
        """Parse an Android SMS Gateway delivery receipt webhook payload."""
        body_bytes = await request.body()
        try:
            data = json.loads(body_bytes.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON delivery receipt payload.") from exc

        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="Delivery receipt payload must be a JSON object.")

        payload = data.get("payload") if isinstance(data.get("payload"), dict) else data
        provider_message_id = str(
            payload.get("messageId") or payload.get("id") or data.get("id") or ""
        ).strip()
        if not provider_message_id:
            raise HTTPException(status_code=422, detail="Delivery receipt missing messageId/id.")

        raw_status = str(
            payload.get("state") or payload.get("status") or data.get("event") or ""
        ).strip().lower()
        if not raw_status:
            raise HTTPException(status_code=422, detail="Delivery receipt missing state/status.")

        normalized_status = _STATUS_MAP.get(raw_status, raw_status)
        return DeliveryUpdate(
            provider_message_id=provider_message_id,
            status=normalized_status,
            error_code=payload.get("errorCode") or payload.get("error_code"),
            error_message=payload.get("error") or payload.get("reason") or payload.get("error_message"),
            raw_payload=json.dumps(data),
        )

    def normalise_address(self, value: str) -> Optional[str]:
        return normalize_sms_destination(value)
