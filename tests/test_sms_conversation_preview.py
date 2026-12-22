"""Regression tests for SMS conversation last_message_preview and client_name serialization."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import uuid

from app.core.security import create_access_token
from app.models.client import Client
from app.models.provider import Provider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.tenant import Tenant
from app.models.user import User


def _auth_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token(
            {"sub": str(user.id), "role": user.role, "tenant_id": tenant.id}
        ),
    }


def _seed_tenant(db_session, suffix: str | None = None):
    uid = suffix or uuid.uuid4().hex[:6]
    tenant = Tenant(
        name=f"Preview Salon {uid}",
        subdomain=f"preview-{uid}",
        timezone="Australia/Hobart",
    )
    db_session.add(tenant)
    db_session.flush()

    admin = User(
        tenant_id=tenant.id,
        login=f"admin-{uid}",
        email=f"admin-{uid}@example.test",
        password_hash="x",
        role="admin",
        is_active=True,
    )
    provider = Provider(
        tenant_id=tenant.id,
        name=f"Provider {uid}",
        email=f"prov-{uid}@example.test",
        active=True,
    )
    db_session.add_all([admin, provider])
    db_session.flush()

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        display_name="Primary Line",
        public_id=f"line-{uid}",
        transport_type="simulator",
        sender_address="+61400000100",
        is_enabled=True,
    )
    db_session.add(account)
    db_session.flush()
    return {
        "tenant": tenant,
        "admin": admin,
        "provider": provider,
        "account": account,
    }


def test_list_and_get_conversation_return_preview_and_client_name(client, db_session):
    bundle = _seed_tenant(db_session)
    tenant = bundle["tenant"]
    admin = bundle["admin"]
    provider = bundle["provider"]
    account = bundle["account"]

    customer = Client(
        tenant_id=tenant.id,
        name="Jordan Taylor",
        phone="+61411000222",
        email="jordan@example.test",
    )
    db_session.add(customer)
    db_session.flush()

    now = datetime.now(timezone.utc)
    conv_with_msgs = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        client_id=customer.id,
        customer_address="+61411000222",
        state="auto-reply",
        last_activity_at=now,
    )
    conv_empty = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        client_id=None,
        customer_address="+61411000333",
        state="auto-reply",
        last_activity_at=now - timedelta(minutes=10),
    )
    db_session.add_all([conv_with_msgs, conv_empty])
    db_session.flush()

    older_msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv_with_msgs.id,
        body="Earlier message",
        direction="inbound",
        author_type="customer",
        status="received",
        occurred_at=now - timedelta(minutes=5),
        received_at=now - timedelta(minutes=5),
    )
    latest_valid_msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv_with_msgs.id,
        body="   Hi   there,\n\tcan we confirm   my 3pm appointment tomorrow?   ",
        direction="inbound",
        author_type="customer",
        status="received",
        occurred_at=now - timedelta(minutes=2),
        received_at=now - timedelta(minutes=2),
    )
    pending_draft = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv_with_msgs.id,
        body="Pending AI draft that must be ignored",
        direction="draft",
        author_type="ai",
        status="draft",
        occurred_at=now - timedelta(minutes=1),
        received_at=now - timedelta(minutes=1),
    )
    discarded_msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv_with_msgs.id,
        body="Discarded message that must be ignored",
        direction="outbound",
        author_type="ai",
        status="discarded",
        occurred_at=now,
        received_at=now,
    )
    db_session.add_all([older_msg, latest_valid_msg, pending_draft, discarded_msg])
    db_session.commit()

    headers = _auth_headers(tenant, admin)

    list_resp = client.get("/api/admin/sms/conversations", headers=headers)
    assert list_resp.status_code == 200, list_resp.text
    items_by_id = {row["id"]: row for row in list_resp.json()}

    row_msgs = items_by_id[conv_with_msgs.id]
    assert row_msgs["client_name"] == "Jordan Taylor"
    assert row_msgs["last_message_preview"] == "Hi there, can we confirm my 3pm appointment tomorrow?"

    row_empty = items_by_id[conv_empty.id]
    assert row_empty["client_name"] is None
    assert row_empty["last_message_preview"] is None

    detail_resp = client.get(
        f"/api/admin/sms/conversations/{conv_with_msgs.id}",
        headers=headers,
    )
    assert detail_resp.status_code == 200, detail_resp.text
    detail = detail_resp.json()
    assert detail["client_name"] == "Jordan Taylor"
    assert detail["last_message_preview"] == "Hi there, can we confirm my 3pm appointment tomorrow?"

    empty_detail_resp = client.get(
        f"/api/admin/sms/conversations/{conv_empty.id}",
        headers=headers,
    )
    assert empty_detail_resp.status_code == 200, empty_detail_resp.text
    empty_detail = empty_detail_resp.json()
    assert empty_detail["client_name"] is None
    assert empty_detail["last_message_preview"] is None


def test_preview_truncates_long_messages_and_handles_controls_endpoint(client, db_session):
    bundle = _seed_tenant(db_session)
    tenant = bundle["tenant"]
    admin = bundle["admin"]
    provider = bundle["provider"]
    account = bundle["account"]

    customer = Client(
        tenant_id=tenant.id,
        name="Morgan Lee",
        phone="+61411000444",
    )
    db_session.add(customer)
    db_session.flush()

    now = datetime.now(timezone.utc)
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        client_id=customer.id,
        customer_address="+61411000444",
        state="auto-reply",
        last_activity_at=now,
    )
    db_session.add(conv)
    db_session.flush()

    long_body = ("word " * 50).strip()
    assert len(long_body) > 140
    db_session.add(
        SmsMessage(
            tenant_id=tenant.id,
            provider_id=provider.id,
            sms_account_id=account.id,
            conversation_id=conv.id,
            body=long_body,
            direction="outbound",
            author_type="staff",
            status="sent",
            occurred_at=now,
            received_at=now,
        )
    )
    db_session.commit()

    headers = _auth_headers(tenant, admin)
    resp = client.get(f"/api/admin/sms/conversations/{conv.id}", headers=headers)
    assert resp.status_code == 200, resp.text
    preview = resp.json()["last_message_preview"]
    assert preview is not None
    assert len(preview) <= 140
    assert preview.endswith("…")
    assert not preview[:-1].endswith(" ")

    # Controls endpoint also returns populated preview and client_name
    patch_resp = client.patch(
        f"/api/admin/sms/conversations/{conv.id}/controls",
        headers=headers,
        json={"is_pinned": True},
    )
    assert patch_resp.status_code == 200, patch_resp.text
    patched = patch_resp.json()
    assert patched["is_pinned"] is True
    assert patched["client_name"] == "Morgan Lee"
    assert patched["last_message_preview"] == preview


def test_preview_and_client_name_enforce_strict_tenant_isolation(client, db_session):
    bundle_a = _seed_tenant(db_session, suffix="tena")
    bundle_b = _seed_tenant(db_session, suffix="tenb")

    client_b = Client(
        tenant_id=bundle_b["tenant"].id,
        name="Tenant B Secret Client",
        phone="+61411000555",
    )
    db_session.add(client_b)
    db_session.flush()

    now = datetime.now(timezone.utc)
    # Even if a Tenant A conversation somehow held Tenant B's client_id or had a cross-tenant message row,
    # neither Tenant B's client name nor Tenant B's message body may ever leak into Tenant A's response.
    conv_a = SmsConversation(
        tenant_id=bundle_a["tenant"].id,
        provider_id=bundle_a["provider"].id,
        sms_account_id=bundle_a["account"].id,
        client_id=client_b.id,
        customer_address="+61411000555",
        state="auto-reply",
        last_activity_at=now,
    )
    conv_b = SmsConversation(
        tenant_id=bundle_b["tenant"].id,
        provider_id=bundle_b["provider"].id,
        sms_account_id=bundle_b["account"].id,
        client_id=client_b.id,
        customer_address="+61411000555",
        state="auto-reply",
        last_activity_at=now,
    )
    db_session.add_all([conv_a, conv_b])
    db_session.flush()

    db_session.add_all(
        [
            SmsMessage(
                tenant_id=bundle_a["tenant"].id,
                provider_id=bundle_a["provider"].id,
                sms_account_id=bundle_a["account"].id,
                conversation_id=conv_a.id,
                body="Tenant A visible message",
                direction="inbound",
                author_type="customer",
                status="received",
                occurred_at=now - timedelta(minutes=2),
                received_at=now - timedelta(minutes=2),
            ),
            # Foreign-tenant message attached to conv_a with a newer timestamp
            SmsMessage(
                tenant_id=bundle_b["tenant"].id,
                provider_id=bundle_b["provider"].id,
                sms_account_id=bundle_b["account"].id,
                conversation_id=conv_a.id,
                body="Tenant B secret message",
                direction="inbound",
                author_type="customer",
                status="received",
                occurred_at=now,
                received_at=now,
            ),
            SmsMessage(
                tenant_id=bundle_b["tenant"].id,
                provider_id=bundle_b["provider"].id,
                sms_account_id=bundle_b["account"].id,
                conversation_id=conv_b.id,
                body="Tenant B own thread",
                direction="inbound",
                author_type="customer",
                status="received",
                occurred_at=now,
                received_at=now,
            ),
        ]
    )
    db_session.commit()

    headers_a = _auth_headers(bundle_a["tenant"], bundle_a["admin"])
    resp_a = client.get("/api/admin/sms/conversations", headers=headers_a)
    assert resp_a.status_code == 200, resp_a.text
    rows_a = resp_a.json()
    assert len(rows_a) == 1
    assert rows_a[0]["id"] == conv_a.id
    assert rows_a[0]["client_name"] is None
    assert rows_a[0]["last_message_preview"] == "Tenant A visible message"

    # Cross-tenant detail access must still return 404
    cross_resp = client.get(
        f"/api/admin/sms/conversations/{conv_b.id}",
        headers=headers_a,
    )
    assert cross_resp.status_code == 404


def test_preview_query_handles_null_status_direction_and_nulls_last_ordering(db_session):
    from sqlalchemy import event
    from app.api.routers.sms_conversations import _load_conversation_previews

    bundle = _seed_tenant(db_session, suffix="nullsafe")
    tenant = bundle["tenant"]
    provider = bundle["provider"]
    account = bundle["account"]
    now = datetime.now(timezone.utc)

    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61411000666",
        state="auto-reply",
        last_activity_at=now,
    )
    db_session.add(conv)
    db_session.flush()

    db_session.add_all(
        [
            SmsMessage(
                tenant_id=tenant.id,
                provider_id=provider.id,
                sms_account_id=account.id,
                conversation_id=conv.id,
                body="Earlier message",
                direction="inbound",
                author_type="customer",
                status="received",
                occurred_at=now - timedelta(minutes=3),
                received_at=now - timedelta(minutes=3),
            ),
            SmsMessage(
                tenant_id=tenant.id,
                provider_id=provider.id,
                sms_account_id=account.id,
                conversation_id=conv.id,
                body="Latest message",
                direction="outbound",
                author_type="staff",
                status="sent",
                occurred_at=now,
                received_at=now,
            ),
        ]
    )
    db_session.commit()

    tenant_id = tenant.id
    conv_id = conv.id
    executed_sql: list[str] = []

    def _capture_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        executed_sql.append(statement)

    engine = db_session.get_bind()
    event.listen(engine, "before_cursor_execute", _capture_sql)
    try:
        previews = _load_conversation_previews(db_session, tenant_id, [conv_id])
    finally:
        event.remove(engine, "before_cursor_execute", _capture_sql)

    assert previews == {conv_id: "Latest message"}
    assert len(executed_sql) == 1
    sql_upper = executed_sql[0].upper()
    assert "NULLS LAST" in sql_upper
    assert "STATUS IS NULL" in sql_upper
    assert "DIRECTION IS NULL" in sql_upper

