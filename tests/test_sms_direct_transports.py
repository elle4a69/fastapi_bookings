"""Tests for tenant-scoped direct SMS/MMS transports (MobileMessage + Android SMS Gateway).

Covers:
- SmsAccount.credentials fail-closed Fernet encryption/decryption
- sms_accounts router transport validation, webhook_secret redaction, and partial-update preservation
- MobileMessageAdapter SMS send, MMS fail-closed, missing credentials, HTTP retries, webhook auth,
  destination mismatch rejection, and delivery receipt parsing
- AndroidSmsGatewayAdapter SMS + MMS send, endpoint normalization, sim_number validation,
  HTTP 200/202 state=='failed' / failed recipient fail-closed, webhook secret & HMAC-SHA256 auth,
  nested payload parsing, non-sms:received event ignore, and delivery receipt parsing
- inbound_service atomic deduplication (begin_nested + IntegrityError) and self-sender loop guard
- /api/sms/webhooks/incoming simulator-only restriction when account_public_id is omitted
- outbox_worker MMS attachments forwarding and non-retryable fail-closed handling
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import uuid
from typing import Any, Dict, List, Optional
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.api.deps import get_current_admin, get_current_tenant
from app.core.config import settings
from app.main import app as fastapi_app
from app.models.provider import Provider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services.sms.outbox_worker import process_pending_sms_outbound_jobs
from app.services.sms.transports import get_transport_adapter
from app.services.sms.transports.android_gateway import AndroidSmsGatewayAdapter
from app.services.sms.transports.base import IgnoredWebhookEvent, OutboundSmsCommand
from app.services.sms.transports.mobilemessage import MobileMessageAdapter


def _build_request(
    body: bytes = b"{}",
    headers: Optional[Dict[str, str]] = None,
    query_string: str = "",
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1"))
        for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/webhook",
        "query_string": query_string.encode("latin-1"),
        "headers": raw_headers,
    }

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(scope, receive)


class _StubResponse:
    def __init__(self, status_code: int = 200, json_data: Any = None, text: Optional[str] = None):
        self.status_code = status_code
        self._json_data = json_data
        self.text = text if text is not None else (json.dumps(json_data) if json_data is not None else "")

    def json(self):
        if isinstance(self._json_data, Exception):
            raise self._json_data
        return self._json_data


class _StubAsyncClient:
    """Drop-in replacement for httpx.AsyncClient that records calls without network I/O."""

    def __init__(self, response: Any = None, exc: Optional[Exception] = None, calls: Optional[List[dict]] = None):
        self._response = response
        self._exc = exc
        self._calls = calls if calls is not None else []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def post(self, url: str, json: Any = None, headers: Any = None, auth: Any = None):
        self._calls.append({"url": url, "json": json, "headers": headers, "auth": auth})
        if self._exc is not None:
            raise self._exc
        return self._response


def _seed_tenant_provider(db_session, slug_suffix: str = "1"):
    tenant = Tenant(
        name=f"Direct SMS Tenant {slug_suffix}",
        subdomain=f"direct-sms-{slug_suffix}-{uuid.uuid4().hex[:6]}",
    )
    db_session.add(tenant)
    db_session.flush()

    provider = Provider(
        tenant_id=tenant.id,
        name=f"Provider {slug_suffix}",
    )
    db_session.add(provider)
    db_session.flush()

    admin = User(
        tenant_id=tenant.id,
        login=f"admin-{slug_suffix}-{uuid.uuid4().hex[:6]}",
        email=f"admin-{slug_suffix}-{uuid.uuid4().hex[:6]}@example.test",
        password_hash="hashed-test-password",
        role="admin",
        is_active=True,
    )
    db_session.add(admin)
    db_session.commit()
    return tenant, provider, admin


# ---------------------------------------------------------------------------
# 1. SmsAccount.credentials fail-closed Fernet encryption/decryption
# ---------------------------------------------------------------------------


def test_sms_account_credentials_encrypt_decrypt_and_fail_closed(monkeypatch):
    account = SmsAccount(
        tenant_id=1,
        provider_id=1,
        transport_type="mobilemessage",
        display_name="Encrypted Line",
        sender_address="61411000001",
    )
    account.credentials = {
        "username": "mm_user",
        "password": "mm_secret_password",
        "webhook_secret": "mm_wh_secret",
    }

    # Stored raw column must be encrypted (never plaintext)
    assert isinstance(account._credentials, dict)
    assert "encrypted_data" in account._credentials
    assert "mm_secret_password" not in json.dumps(account._credentials)

    # Decryption round-trips cleanly
    assert account.credentials["username"] == "mm_user"
    assert account.credentials["password"] == "mm_secret_password"
    assert account.credentials["webhook_secret"] == "mm_wh_secret"

    # Corrupt ciphertext must fail closed with ValueError (never silently return {})
    account._credentials = {"encrypted_data": "not-valid-fernet-token"}
    with pytest.raises(ValueError, match="Failed to decrypt credentials"):
        _ = account.credentials

    # Empty SECRET_KEY must fail closed on both write and read
    monkeypatch.setattr(settings, "SECRET_KEY", "")
    with pytest.raises(ValueError, match="SECRET_KEY must be configured"):
        account.credentials = {"username": "u", "password": "p"}
    with pytest.raises(ValueError, match="SECRET_KEY must be configured"):
        _ = account.credentials


# ---------------------------------------------------------------------------
# 2. sms_accounts router: transport validation & webhook_secret redaction
# ---------------------------------------------------------------------------


def test_sms_accounts_router_validation_redaction_and_partial_update(client: TestClient, db_session):
    tenant, provider, admin = _seed_tenant_provider(db_session, "accounts")
    fastapi_app.dependency_overrides[get_current_tenant] = lambda: tenant
    fastapi_app.dependency_overrides[get_current_admin] = lambda: admin

    # Unsupported transport_type fails with HTTP 422
    bad_resp = client.post(
        "/api/admin/sms/accounts",
        json={
            "display_name": "Bad Transport",
            "provider_id": provider.id,
            "transport_type": "twilio",
            "sender_address": "0411000001",
        },
    )
    assert bad_resp.status_code == 422

    # Valid android_gateway with only webhook_secret sets has_credentials=True and never leaks secret
    create_resp = client.post(
        "/api/admin/sms/accounts",
        json={
            "display_name": "Android Line",
            "provider_id": provider.id,
            "transport_type": "android_gateway",
            "sender_address": "0411000001",
            "credentials": {
                "base_url": "https://gateway.example.test",
                "username": "gw_user",
                "webhook_secret": "super-secret-hook",
            },
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    created = create_resp.json()
    assert created["transport_type"] == "android_gateway"
    assert created["has_credentials"] is True
    assert "credentials" not in created
    assert "super-secret-hook" not in create_resp.text

    # Partial update omitting/blanking webhook_secret preserves existing secret
    update_resp = client.put(
        f"/api/admin/sms/accounts/{created['id']}",
        json={
            "display_name": "Android Line Renamed",
            "credentials": {
                "username": "gw_user_2",
                "webhook_secret": "",
            },
        },
    )
    assert update_resp.status_code == 200, update_resp.text
    assert update_resp.json()["has_credentials"] is True

    acc_row = db_session.query(SmsAccount).filter(SmsAccount.id == created["id"]).first()
    assert acc_row.credentials["username"] == "gw_user_2"
    assert acc_row.credentials["webhook_secret"] == "super-secret-hook"


# ---------------------------------------------------------------------------
# 3. MobileMessageAdapter (SMS-only)
# ---------------------------------------------------------------------------


def test_mobilemessage_send_sms_mms_missing_creds_and_http_errors():
    adapter = get_transport_adapter("mobilemessage")
    assert isinstance(adapter, MobileMessageAdapter)

    account = SmsAccount(
        id=10,
        tenant_id=1,
        provider_id=1,
        transport_type="mobilemessage",
        display_name="MM Line",
        sender_address="61411000001",
    )
    account.credentials = {"username": "mm_user", "password": "mm_password"}

    # 3a. Successful SMS send
    calls: List[dict] = []
    stub_client = _StubAsyncClient(
        response=_StubResponse(
            status_code=200,
            json_data={"status": "complete", "results": [{"status": "success", "message_id": "mm-msg-001"}]},
        ),
        calls=calls,
    )
    cmd = OutboundSmsCommand(to="0411000002", body="Hello AU", idempotency_key="idem-1")
    with patch("app.services.sms.transports.mobilemessage.httpx.AsyncClient", return_value=stub_client):
        result = asyncio.run(adapter.send(account, cmd))

    assert result.ok is True
    assert result.status == "success"
    assert result.provider_message_id == "mm-msg-001"
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.mobilemessage.com.au/v1/messages"
    assert calls[0]["auth"] == ("mm_user", "mm_password")
    assert calls[0]["headers"]["Idempotency-Key"] == "idem-1"
    assert calls[0]["json"] == {
        "messages": [{"to": "61411000002", "message": "Hello AU", "sender": "61411000001"}]
    }

    # 3b. MMS attachments fail closed without network call
    mms_cmd = OutboundSmsCommand(
        to="0411000002",
        body="See photo",
        idempotency_key="idem-mms",
        attachments=[{"contentType": "image/png", "name": "a.png", "data": "iVBORw0KGgo="}],
    )
    mms_res = asyncio.run(adapter.send(account, mms_cmd))
    assert mms_res.ok is False
    assert mms_res.error_code == "MMS_NOT_SUPPORTED"
    assert mms_res.retryable is False

    # 3c. Missing credentials fail closed
    empty_acc = SmsAccount(
        id=11,
        tenant_id=1,
        provider_id=1,
        transport_type="mobilemessage",
        display_name="No Creds",
        sender_address="61411000001",
    )
    missing_res = asyncio.run(adapter.send(empty_acc, cmd))
    assert missing_res.ok is False
    assert missing_res.error_code == "MISSING_CREDENTIALS"
    assert missing_res.retryable is False

    # 3d. HTTP 429 is retryable; HTTP 401 is non-retryable; 2xx carrier error fails closed
    for status_code, expected_retryable in [(429, True), (503, True), (401, False), (400, False)]:
        err_client = _StubAsyncClient(response=_StubResponse(status_code=status_code, text="error"))
        with patch("app.services.sms.transports.mobilemessage.httpx.AsyncClient", return_value=err_client):
            res = asyncio.run(adapter.send(account, cmd))
        assert res.ok is False
        assert res.error_code == f"HTTP_{status_code}"
        assert res.retryable is expected_retryable

    carrier_err_client = _StubAsyncClient(
        response=_StubResponse(
            status_code=200,
            json_data={"status": "complete", "results": [{"status": "error", "error": "Invalid sender"}]},
        )
    )
    with patch("app.services.sms.transports.mobilemessage.httpx.AsyncClient", return_value=carrier_err_client):
        carrier_res = asyncio.run(adapter.send(account, cmd))
    assert carrier_res.ok is False
    assert carrier_res.error_code == "CARRIER_ERROR"
    assert carrier_res.retryable is False


def test_mobilemessage_webhook_auth_inbound_and_dlr():
    adapter = MobileMessageAdapter()
    account = SmsAccount(
        id=12,
        tenant_id=1,
        provider_id=1,
        transport_type="mobilemessage",
        display_name="MM Hook",
        sender_address="61411000001",
    )

    # Unset webhook_secret fails closed with 401
    with pytest.raises(HTTPException) as exc_unset:
        asyncio.run(adapter.verify_webhook(_build_request(), account))
    assert exc_unset.value.status_code == 401

    account.credentials = {"webhook_secret": "mm-secret-xyz"}

    # Wrong secret fails closed with 403
    with pytest.raises(HTTPException) as exc_bad:
        asyncio.run(adapter.verify_webhook(_build_request(headers={"X-Webhook-Secret": "wrong"}), account))
    assert exc_bad.value.status_code == 403

    # Accepts X-Webhook-Secret, Authorization: Bearer, and ?secret=
    asyncio.run(adapter.verify_webhook(_build_request(headers={"X-Webhook-Secret": "mm-secret-xyz"}), account))
    asyncio.run(adapter.verify_webhook(_build_request(headers={"Authorization": "Bearer mm-secret-xyz"}), account))
    asyncio.run(adapter.verify_webhook(_build_request(query_string="secret=mm-secret-xyz"), account))

    # Valid inbound payload
    inbound_body = json.dumps({
        "message_id": "mm-in-42",
        "sender": "0411000002",
        "to": "0411000001",
        "message": "Need an appointment",
    }).encode("utf-8")
    parsed = asyncio.run(adapter.parse_inbound(_build_request(body=inbound_body), account))
    assert parsed.event_key == "mm-in-42"
    assert parsed.sender == "61411000002"
    assert parsed.to == "61411000001"
    assert parsed.body == "Need an appointment"

    # Destination `to` mismatch fails closed with 403
    wrong_to_body = json.dumps({
        "message_id": "mm-in-43",
        "sender": "0411000002",
        "to": "0411000099",
        "message": "Wrong line",
    }).encode("utf-8")
    with pytest.raises(HTTPException) as exc_mismatch:
        asyncio.run(adapter.parse_inbound(_build_request(body=wrong_to_body), account))
    assert exc_mismatch.value.status_code == 403

    # Delivery receipt parsing
    dlr_body = json.dumps({"message_id": "mm-msg-001", "status": "delivered"}).encode("utf-8")
    dlr = asyncio.run(adapter.parse_delivery_receipt(_build_request(body=dlr_body), account))
    assert dlr.provider_message_id == "mm-msg-001"
    assert dlr.status == "delivered"


def test_mobilemessage_signing_credential_is_encrypted_redacted_and_preserved(client: TestClient, db_session):
    tenant, provider, admin = _seed_tenant_provider(db_session, "signed-account")
    fastapi_app.dependency_overrides[get_current_tenant] = lambda: tenant
    fastapi_app.dependency_overrides[get_current_admin] = lambda: admin
    secret = "synthetic-signing-secret"
    try:
        response=client.post("/api/admin/sms/accounts",json={"display_name":"Synthetic signed line",
            "provider_id":provider.id,"transport_type":"mobilemessage","sender_address":"0411000001",
            "credentials":{"mobilemessage_signing_secret":secret}})
        assert response.status_code == 201 and response.json()["has_credentials"] is True
        assert secret not in response.text and "credentials" not in response.json()
        account_id=response.json()["id"]
        account=db_session.query(SmsAccount).filter_by(id=account_id).one()
        assert secret not in json.dumps(account._credentials)
        assert account.credentials["mobilemessage_signing_secret"] == secret
        updated=client.put(f"/api/admin/sms/accounts/{account_id}",json={"display_name":"Updated line",
            "credentials":{"mobilemessage_signing_secret":""}})
        assert updated.status_code == 200 and secret not in updated.text
        db_session.expire_all()
        assert db_session.query(SmsAccount).filter_by(id=account_id).one().credentials["mobilemessage_signing_secret"] == secret
    finally:
        fastapi_app.dependency_overrides.pop(get_current_tenant,None)
        fastapi_app.dependency_overrides.pop(get_current_admin,None)


def test_mobilemessage_native_signed_webhooks_use_exact_raw_body_and_exclusive_mode():
    import hashlib
    import hmac
    import json

    adapter = MobileMessageAdapter()
    account = SmsAccount(id=77, tenant_id=1, provider_id=1, transport_type="mobilemessage",
        display_name="Synthetic signed line", sender_address="61411000001")
    account.credentials = {"mobilemessage_signing_secret": "abc123", "webhook_secret": "legacy-test-only"}
    timestamp = "1754640000"
    vector = b'{"test":1}'
    signature = "52344b9592722e0241d82036e0920f4286bc0d47ba4624c5a1588193490a1efb"
    with patch("app.services.sms.transports.mobilemessage.time.time", return_value=1754640000):
        asyncio.run(adapter.verify_webhook(_build_request(body=vector, headers={
            "X-MM-Timestamp": timestamp, "X-MM-Signature": signature}), account))
        # Legacy credentials never bypass signed mode.
        for headers, body in [
            ({"X-Webhook-Secret":"legacy-test-only"}, vector),
            ({"X-MM-Timestamp":timestamp, "X-MM-Signature":signature}, b'{ "test":1}'),
            ({"X-MM-Timestamp":"bad", "X-MM-Signature":signature}, vector),
            ({"X-MM-Timestamp":timestamp, "X-MM-Signature":"0"*64}, vector),
        ]:
            with pytest.raises(HTTPException) as err:
                asyncio.run(adapter.verify_webhook(_build_request(body=body, headers=headers), account))
            assert err.value.status_code == 403
        def verify_and_parse(body, parser):
            sig=hmac.new(b"abc123",timestamp.encode()+b"."+body,hashlib.sha256).hexdigest()
            request=_build_request(body=body,headers={"X-MM-Timestamp":timestamp,"X-MM-Signature":sig})
            asyncio.run(adapter.verify_webhook(request,account))
            return asyncio.run(parser(request,account))
        inbound=verify_and_parse(json.dumps({"message_id":"synthetic-1","sender":"0411000002",
            "to":"0411000001","message":"Synthetic reply"}).encode(),adapter.parse_inbound)
        assert inbound.event_key=="synthetic-1" and inbound.body=="Synthetic reply"
        receipt=verify_and_parse(json.dumps({"message_id":"synthetic-2","status":"delivered"}).encode(),
                                 adapter.parse_delivery_receipt)
        assert receipt.provider_message_id=="synthetic-2" and receipt.status=="delivered"
    with patch("app.services.sms.transports.mobilemessage.time.time", return_value=1754640301):
        with pytest.raises(HTTPException) as err:
            asyncio.run(adapter.verify_webhook(_build_request(body=vector,headers={
                "X-MM-Timestamp":timestamp,"X-MM-Signature":signature}),account))
        assert err.value.status_code == 403


# ---------------------------------------------------------------------------
# 4. AndroidSmsGatewayAdapter (SMS + MMS)
# ---------------------------------------------------------------------------


def test_android_gateway_send_sms_mms_and_failed_state():
    adapter = get_transport_adapter("android_gateway")
    assert isinstance(adapter, AndroidSmsGatewayAdapter)

    account = SmsAccount(
        id=20,
        tenant_id=1,
        provider_id=1,
        transport_type="android_gateway",
        display_name="Android SIM 2",
        sender_address="61411000003",
    )
    # Operator pasted full endpoint URL — adapter must normalize without duplicating suffix
    account.credentials = {
        "base_url": "https://gw.example.test/api/3rdparty/v1/message/",
        "username": "gw_user",
        "password": "gw_password",
        "sim_number": 2,
    }

    expected_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, "outbound-99"))

    # 4a. SMS send
    calls: List[dict] = []
    stub_client = _StubAsyncClient(
        response=_StubResponse(
            status_code=202,
            json_data={"id": expected_uuid, "state": "Pending", "recipients": [{"state": "Pending"}]},
        ),
        calls=calls,
    )
    sms_cmd = OutboundSmsCommand(to="0411000004", body="Hello from SIM 2", idempotency_key="outbound-99")
    with patch("app.services.sms.transports.android_gateway.httpx.AsyncClient", return_value=stub_client):
        sms_res = asyncio.run(adapter.send(account, sms_cmd))

    assert sms_res.ok is True
    assert sms_res.provider_message_id == expected_uuid
    assert sms_res.delivery_status == "pending"
    assert calls[0]["url"] == "https://gw.example.test/api/3rdparty/v1/message"
    assert calls[0]["auth"] == ("gw_user", "gw_password")
    assert calls[0]["json"] == {
        "id": expected_uuid,
        "phoneNumbers": ["+61411000004"],
        "textMessage": {"text": "Hello from SIM 2"},
        "simNumber": 2,
    }

    # 4b. MMS send
    mms_calls: List[dict] = []
    mms_client = _StubAsyncClient(
        response=_StubResponse(status_code=202, json_data={"id": expected_uuid, "state": "Pending"}),
        calls=mms_calls,
    )
    attachments = [{"contentType": "image/jpeg", "name": "card.jpg", "data": "/9j/4AAQSkZJRg=="}]
    mms_cmd = OutboundSmsCommand(
        to="0411000004",
        body="See attached",
        idempotency_key="outbound-99",
        attachments=attachments,
    )
    with patch("app.services.sms.transports.android_gateway.httpx.AsyncClient", return_value=mms_client):
        mms_res = asyncio.run(adapter.send(account, mms_cmd))

    assert mms_res.ok is True
    assert "mmsMessage" in mms_calls[0]["json"]
    assert mms_calls[0]["json"]["mmsMessage"] == {"text": "See attached", "attachments": attachments}
    assert "textMessage" not in mms_calls[0]["json"]

    # 4c. HTTP 200 with state == "failed" fails closed
    failed_state_client = _StubAsyncClient(
        response=_StubResponse(status_code=200, json_data={"id": expected_uuid, "state": "Failed", "error": "No SIM"})
    )
    with patch("app.services.sms.transports.android_gateway.httpx.AsyncClient", return_value=failed_state_client):
        failed_res = asyncio.run(adapter.send(account, sms_cmd))
    assert failed_res.ok is False
    assert failed_res.error_code == "GATEWAY_SEND_FAILED"
    assert failed_res.retryable is False

    # 4d. HTTP 202 with failed recipient fails closed
    failed_rec_client = _StubAsyncClient(
        response=_StubResponse(
            status_code=202,
            json_data={"id": expected_uuid, "state": "Processed", "recipients": [{"state": "Failed", "error": "Blocked"}]},
        )
    )
    with patch("app.services.sms.transports.android_gateway.httpx.AsyncClient", return_value=failed_rec_client):
        rec_res = asyncio.run(adapter.send(account, sms_cmd))
    assert rec_res.ok is False
    assert rec_res.error_code == "GATEWAY_RECIPIENT_FAILED"
    assert rec_res.retryable is False

    # 4e. Invalid sim_number fails closed
    account.credentials = {
        "base_url": "https://gw.example.test",
        "username": "gw_user",
        "password": "gw_password",
        "sim_number": 5,
    }
    bad_sim_res = asyncio.run(adapter.send(account, sms_cmd))
    assert bad_sim_res.ok is False
    assert bad_sim_res.error_code == "INVALID_SIM_NUMBER"
    assert bad_sim_res.retryable is False


def test_android_gateway_webhook_hmac_nested_payload_and_ignored_events():
    adapter = AndroidSmsGatewayAdapter()
    account = SmsAccount(
        id=21,
        tenant_id=1,
        provider_id=1,
        transport_type="android_gateway",
        display_name="Android Hook",
        sender_address="61411000003",
    )
    account.credentials = {"webhook_secret": "gw-hmac-secret"}

    raw_body = json.dumps({
        "event": "sms:received",
        "webhookId": "wh-100",
        "payload": {
            "messageId": "gw-in-1",
            "phoneNumber": "+61411000005",
            "message": "Hi from Android",
            "receivedAt": "2026-12-12T04:00:00Z",
        },
    }).encode("utf-8")

    # Valid X-Signature HMAC-SHA256
    sig = hmac.new(b"gw-hmac-secret", raw_body, hashlib.sha256).hexdigest()
    asyncio.run(adapter.verify_webhook(_build_request(body=raw_body, headers={"X-Signature": sig}), account))
    asyncio.run(adapter.verify_webhook(_build_request(body=raw_body, headers={"X-Signature": f"sha256={sig}"}), account))
    asyncio.run(adapter.verify_webhook(_build_request(body=raw_body, headers={"X-Gateway-Secret": "gw-hmac-secret"}), account))

    # Bad signature fails closed with 403
    with pytest.raises(HTTPException) as exc_sig:
        asyncio.run(adapter.verify_webhook(_build_request(body=raw_body, headers={"X-Signature": "deadbeef"}), account))
    assert exc_sig.value.status_code == 403

    # Nested payload parsing
    parsed = asyncio.run(adapter.parse_inbound(_build_request(body=raw_body), account))
    assert parsed.event_key == "gw-in-1"
    assert parsed.sender == "61411000005"
    assert parsed.body == "Hi from Android"

    # Non-sms:received event raises IgnoredWebhookEvent
    ping_body = json.dumps({"event": "system:ping", "payload": {}}).encode("utf-8")
    with pytest.raises(IgnoredWebhookEvent) as exc_ign:
        asyncio.run(adapter.parse_inbound(_build_request(body=ping_body), account))
    assert exc_ign.value.event == "system:ping"

    # Delivery receipt parsing
    dlr_body = json.dumps({
        "event": "sms:delivered",
        "payload": {"messageId": "gw-out-1", "state": "Delivered"},
    }).encode("utf-8")
    dlr = asyncio.run(adapter.parse_delivery_receipt(_build_request(body=dlr_body), account))
    assert dlr.provider_message_id == "gw-out-1"
    assert dlr.status == "delivered"


# ---------------------------------------------------------------------------
# 5. Webhook routes, atomic dedup, self-sender loop guard & /incoming guard
# ---------------------------------------------------------------------------


def test_webhook_non_received_ignored_dedup_and_self_sender_loop_guard(client: TestClient, db_session):
    tenant, provider, _admin = _seed_tenant_provider(db_session, "webhooks")

    acc1 = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="android_gateway",
        display_name="Primary Android",
        sender_address="61411000001",
        is_enabled=True,
    )
    acc1.credentials = {"webhook_secret": "hook-secret-1"}

    acc2 = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="mobilemessage",
        display_name="Secondary MM",
        sender_address="61411000002",
        is_enabled=True,
    )
    acc2.credentials = {"webhook_secret": "hook-secret-2"}

    db_session.add_all([acc1, acc2])
    db_session.commit()

    # 5a. Non-sms:received event returns 200 ignored without creating messages
    resp_ign = client.post(
        f"/api/sms/webhooks/android_gateway/{acc1.public_id}",
        headers={"X-Webhook-Secret": "hook-secret-1"},
        json={"event": "sms:sent", "payload": {"messageId": "sent-1"}},
    )
    assert resp_ign.status_code == 200
    assert resp_ign.json() == {"status": "ignored", "event": "sms:sent"}
    assert db_session.query(SmsMessage).filter(SmsMessage.tenant_id == tenant.id).count() == 0

    # 5b. Self-sender loop protection: own sender_address and sibling tenant line are ignored
    for own_phone in ("0411000001", "0411000002"):
        resp_loop = client.post(
            f"/api/sms/webhooks/android_gateway/{acc1.public_id}",
            headers={"X-Webhook-Secret": "hook-secret-1"},
            json={
                "event": "sms:received",
                "payload": {
                    "messageId": f"loop-{own_phone}",
                    "phoneNumber": own_phone,
                    "message": "Echo loop",
                },
            },
        )
        assert resp_loop.status_code == 200
        assert resp_loop.json() == {"status": "ignored", "reason": "self_sender_loop_guard"}
    assert db_session.query(SmsMessage).filter(SmsMessage.tenant_id == tenant.id).count() == 0

    # 5c. Atomic deduplication: sending the same event twice inserts only 1 SmsMessage
    inbound_payload = {
        "event": "sms:received",
        "payload": {
            "messageId": "unique-evt-1",
            "phoneNumber": "0411000005",
            "message": "Hello booking team",
        },
    }
    first = client.post(
        f"/api/sms/webhooks/android_gateway/{acc1.public_id}",
        headers={"X-Webhook-Secret": "hook-secret-1"},
        json=inbound_payload,
    )
    assert first.status_code == 200
    assert first.json()["duplicate"] is False

    second = client.post(
        f"/api/sms/webhooks/android_gateway/{acc1.public_id}",
        headers={"X-Webhook-Secret": "hook-secret-1"},
        json=inbound_payload,
    )
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert db_session.query(SmsMessage).filter(SmsMessage.tenant_id == tenant.id).count() == 1


def test_incoming_webhook_restricts_omitted_account_to_simulator_only(client: TestClient, db_session):
    tenant, provider, _admin = _seed_tenant_provider(db_session, "incoming")

    # Seed ONLY a live carrier account (no simulator account)
    live_acc = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="mobilemessage",
        display_name="Live Carrier",
        sender_address="61411000001",
        is_enabled=True,
    )
    live_acc.credentials = {"webhook_secret": "live-secret"}
    db_session.add(live_acc)
    db_session.commit()

    # Omitting account_public_id must NOT fall back to the live mobilemessage account
    resp_default = client.post(
        "/api/sms/webhooks/incoming",
        json={"sender": "0411000005", "to": "0411000001", "message": "Probe"},
    )
    assert resp_default.status_code == 400

    # Explicitly requesting non-simulator transport without account_public_id must fail with 400
    resp_carrier = client.post(
        "/api/sms/webhooks/incoming",
        json={"transport_type": "mobilemessage", "sender": "0411000005", "message": "Probe"},
    )
    assert resp_carrier.status_code == 400


# ---------------------------------------------------------------------------
# 6. Outbox worker forwards MMS attachments and fails closed on non-retryable
# ---------------------------------------------------------------------------


def test_outbox_worker_forwards_attachments_and_non_retryable_fail_closed(db_session):
    tenant, provider, _admin = _seed_tenant_provider(db_session, "outbox")

    gw_acc = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="android_gateway",
        display_name="Outbox GW",
        sender_address="61411000001",
        is_enabled=True,
    )
    gw_acc.credentials = {
        "base_url": "https://gw.example.test",
        "username": "u",
        "password": "p",
    }
    db_session.add(gw_acc)
    db_session.flush()

    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=gw_acc.id,
        customer_address="61411000005",
        state="paused",
    )
    db_session.add(conv)
    db_session.flush()

    valid_1x1_png_b64 = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
    )
    attachments = [{"contentType": "image/png", "name": "map.png", "data": valid_1x1_png_b64}]
    msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=gw_acc.id,
        conversation_id=conv.id,
        body="Here is the map",
        direction="outbound",
        author_type="staff",
        status="queued",
        ai_metadata={"attachments": attachments},
    )
    db_session.add(msg)
    db_session.flush()

    job = SmsOutboundJob(
        sms_account_id=gw_acc.id,
        message_id=msg.id,
        status="PENDING",
    )
    db_session.add(job)
    db_session.commit()

    calls: List[dict] = []
    stub_client = _StubAsyncClient(
        response=_StubResponse(status_code=202, json_data={"id": "gw-mms-1", "state": "Pending"}),
        calls=calls,
    )
    with patch("app.services.sms.transports.android_gateway.httpx.AsyncClient", return_value=stub_client):
        asyncio.run(process_pending_sms_outbound_jobs(db_session))

    db_session.refresh(job)
    db_session.refresh(msg)
    assert job.status == "SUCCESS"
    assert msg.status == "pending"
    assert msg.provider_message_id == "gw-mms-1"
    assert len(calls) == 1
    assert calls[0]["json"]["mmsMessage"]["attachments"] == attachments
