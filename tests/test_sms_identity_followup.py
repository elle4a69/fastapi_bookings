import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from app.models.client import Client
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsAiJob
from app.services.sms.ai_orchestrator import call_openai_chat_completions
from app.services.sms.inbound_service import process_inbound_webhook
from tests.test_batch_a_sms_p0 import _make_request, _seed_tenant_env
from tests.test_sms_openai import setup_openai_test_data


def _request(event):
    return _make_request({"event": "sms:received", "payload": {
        "messageId": event, "phoneNumber": "+61412999888", "message": "Hello there"
    }})


def test_inbound_ambiguous_normalized_phone_keeps_message_and_pauses(db_session):
    tenant, _, provider, account, _ = _seed_tenant_env(db_session, "ambiguous")
    a = Client(tenant_id=tenant.id, phone="0412999888", name="Historic alias")
    b = Client(tenant_id=tenant.id, phone="+61 412 999 888", name="Other alias")
    db_session.add_all([a, b])
    db_session.commit()
    result = asyncio.run(process_inbound_webhook(db_session, "android_gateway", account.public_id, _request("ambiguous")))
    conversation = db_session.query(SmsConversation).filter_by(id=result["conversation_id"]).one()
    assert result["skipped_reason"] == "ambiguous_client_identity"
    assert conversation.client_id is None
    assert conversation.state == "needs-review"
    assert db_session.query(SmsMessage).filter_by(conversation_id=conversation.id, direction="inbound").count() == 1
    assert db_session.query(SmsAiJob).filter_by(conversation_id=conversation.id, status="PENDING").count() == 0
    assert (a.name, b.name) == ("Historic alias", "Other alias")


def test_inbound_unique_phone_uses_neutral_greeting(db_session):
    tenant, _, provider, account, _ = _seed_tenant_env(db_session, "single")
    client = Client(tenant_id=tenant.id, phone="0412999888", name="Historic alias")
    db_session.add(client)
    account.autoresponder_enabled = True
    account.autoresponder_text = "Hi {name}"
    db_session.commit()
    result = asyncio.run(process_inbound_webhook(db_session, "android_gateway", account.public_id, _request("single")))
    conversation = db_session.query(SmsConversation).filter_by(id=result["conversation_id"]).one()
    assert conversation.client_id == client.id
    reply = db_session.query(SmsMessage).filter_by(conversation_id=conversation.id, direction="outbound").one()
    assert reply.body == "Hi there"
    assert client.name == "Historic alias"


def test_non_tool_history_excludes_entire_current_burst(db_session, setup_openai_test_data):
    data = setup_openai_test_data
    conv, account = data["conversation"], data["account"]
    now = datetime.now(timezone.utc)
    def add(body, direction, turn, offset):
        msg = SmsMessage(tenant_id=conv.tenant_id, provider_id=conv.provider_id,
            sms_account_id=account.id, conversation_id=conv.id, body=body,
            direction=direction, author_type="customer" if direction == "inbound" else "human",
            status="received" if direction == "inbound" else "sent", customer_turn_ref=turn,
            occurred_at=now + timedelta(seconds=offset), received_at=now + timedelta(seconds=offset))
        db_session.add(msg)
        return msg
    add("Older customer message", "inbound", "old", -30)
    add("Older response", "outbound", "old", -20)
    first = add("First burst message", "inbound", "first", -10)
    second = add("Second burst message", "inbound", "second", 0)
    db_session.commit()
    generate = AsyncMock(return_value={"choices": [{"message": {"content": "Acknowledged"}}]})
    with patch("app.core.config.settings.OPENAI_API_KEY", "synthetic-test-key"), \
         patch("app.services.knowledge.gateway.knowledge_gateway.retrieve", return_value=None), \
         patch("app.services.gateway.responses_client.generate_response", generate):
        asyncio.run(call_openai_chat_completions(db_session, account, conv,
            "First burst message\nSecond burst message", "second", burst_messages=[first, second]))
    messages = generate.call_args.kwargs["messages"]
    all_text = "\n".join(str(m.get("content", "")) for m in messages)
    assert all_text.count("First burst message") == 1
    assert all_text.count("Second burst message") == 1
    assert "Older customer message" in all_text
    assert "Older response" in all_text
