"""Regression tests for specific [[HANDOFF: ...]] missing-information extraction,
SmsConversationResponse.handoff_reason exposure, tenant isolation, and prompt instructions."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid

from app.core.security import create_access_token
from app.models.provider import Provider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsConversationEvent, SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services.assistant.prompt_policy import IMMUTABLE_SAFETY_POLICY
from app.services.sms import ai_orchestrator
from app.services.sms.ai_orchestrator import HANDOFF_RE, run_ai_orchestration
from app.services.sms.bootcamp_service import (
    _assemble_bootcamp_unified_prompt,
    build_bootcamp_instructions,
)
from app.services.sms.prompt_builder import DEFAULT_CORE_SAFETY_RULES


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
        name=f"Handoff Salon {uid}",
        subdomain=f"handoff-{uid}",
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
        sender_address="+61400000199",
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
    )
    db_session.add(account)
    db_session.flush()
    return {
        "tenant": tenant,
        "admin": admin,
        "provider": provider,
        "account": account,
    }


def test_handoff_regex_matches_direct_prefixed_and_blank():
    direct = HANDOFF_RE.search("[[HANDOFF: Does Tori offer couples bookings?]]")
    assert direct is not None
    assert (direct.group(1) or "").strip() == "Does Tori offer couples bookings?"

    prefixed = HANDOFF_RE.search(
        "Let me check with staff for you. [[handoff: Is street parking available after 6pm?\nAnd is there a couples rate?]]"
    )
    assert prefixed is not None
    assert (prefixed.group(1) or "").strip() == (
        "Is street parking available after 6pm?\nAnd is there a couples rate?"
    )

    blank = HANDOFF_RE.search("[[HANDOFF]]")
    assert blank is not None
    assert (blank.group(1) or "").strip() == ""

    blank_colon = HANDOFF_RE.search("[[HANDOFF:   ]]")
    assert blank_colon is not None
    assert (blank_colon.group(1) or "").strip() == ""


def test_orchestrator_persists_specific_handoff_reason_never_raw_sms(
    db_session, monkeypatch
):
    bundle = _seed_tenant(db_session)
    tenant = bundle["tenant"]
    provider = bundle["provider"]
    account = bundle["account"]

    now = datetime.now(timezone.utc)
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61412000111",
        state="auto-reply",
        ai_enabled=True,
        last_activity_at=now,
    )
    db_session.add(conv)
    db_session.flush()

    raw_customer_sms = (
        "Hey! I'm visiting Hobart this Friday with my partner, we're staying near "
        "Salamanca, and I was wondering if Tori offers couples bookings and whether "
        "there's easy street parking outside?"
    )
    turn_ref = f"turn-{uuid.uuid4().hex[:8]}"
    inbound = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body=raw_customer_sms,
        direction="inbound",
        author_type="customer",
        status="received",
        customer_turn_ref=turn_ref,
        occurred_at=now,
        received_at=now,
    )
    db_session.add(inbound)
    db_session.commit()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-synthetic-handoff")

    # 1. Prefixed AI reply containing [[HANDOFF: <specific missing info>]]
    monkeypatch.setattr(
        ai_orchestrator,
        "run_assistant_runtime_sms_turn",
        lambda **kwargs: SimpleNamespace(
            reply_text="Sure thing — [[HANDOFF: Does Tori offer couples bookings, and is street parking available?]]",
            runtime_context=None,
            executed_tools=[],
        ),
    )

    ok = asyncio.run(
        run_ai_orchestration(
            db=db_session,
            account=account,
            conversation=conv,
            turn_ref=turn_ref,
            ai_mode="autopilot",
            use_tool_runtime=True,
            source_message_id=inbound.id,
        )
    )
    assert ok is True
    db_session.refresh(conv)
    assert conv.state == "needs-review"

    events = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.tenant_id == tenant.id,
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "ai_handoff_required",
        )
        .order_by(SmsConversationEvent.id.asc())
        .all()
    )
    assert len(events) == 1
    meta = events[0].meta or {}
    assert meta["reason"] == "Does Tori offer couples bookings, and is street parking available?"
    assert meta["reason"] != raw_customer_sms
    assert "Salamanca" not in meta["reason"]
    assert meta["source_message_id"] == inbound.id
    assert meta["turn_ref"] == turn_ref

    # 2. Blank [[HANDOFF]] must store explicit placeholder, never raw customer SMS
    conv.state = "auto-reply"
    db_session.commit()

    monkeypatch.setattr(
        ai_orchestrator,
        "run_assistant_runtime_sms_turn",
        lambda **kwargs: SimpleNamespace(
            reply_text="[[HANDOFF:   ]]",
            runtime_context=None,
            executed_tools=[],
        ),
    )

    ok_blank = asyncio.run(
        run_ai_orchestration(
            db=db_session,
            account=account,
            conversation=conv,
            turn_ref=turn_ref,
            ai_mode="autopilot",
            use_tool_runtime=True,
            source_message_id=inbound.id,
        )
    )
    assert ok_blank is True
    latest_event = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.tenant_id == tenant.id,
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "ai_handoff_required",
        )
        .order_by(SmsConversationEvent.id.desc())
        .first()
    )
    assert latest_event is not None
    assert latest_event.meta["reason"] == (
        "Staff review required (assistant did not specify missing information)"
    )
    assert latest_event.meta["reason"] != raw_customer_sms


def test_conversations_api_exposes_handoff_reason_only_when_needs_review_and_tenant_isolated(
    client, db_session
):
    bundle_a = _seed_tenant(db_session, suffix="tenanta")
    bundle_b = _seed_tenant(db_session, suffix="tenantb")
    tenant_a = bundle_a["tenant"]
    admin_a = bundle_a["admin"]
    provider_a = bundle_a["provider"]
    account_a = bundle_a["account"]

    tenant_b = bundle_b["tenant"]
    admin_b = bundle_b["admin"]
    provider_b = bundle_b["provider"]
    account_b = bundle_b["account"]

    now = datetime.now(timezone.utc)
    conv_review = SmsConversation(
        tenant_id=tenant_a.id,
        provider_id=provider_a.id,
        sms_account_id=account_a.id,
        customer_address="+61412000222",
        state="needs-review",
        last_activity_at=now,
    )
    conv_active = SmsConversation(
        tenant_id=tenant_a.id,
        provider_id=provider_a.id,
        sms_account_id=account_a.id,
        customer_address="+61412000333",
        state="auto-reply",
        last_activity_at=now - timedelta(minutes=2),
    )
    conv_other_tenant = SmsConversation(
        tenant_id=tenant_b.id,
        provider_id=provider_b.id,
        sms_account_id=account_b.id,
        customer_address="+61412000444",
        state="needs-review",
        last_activity_at=now,
    )
    db_session.add_all([conv_review, conv_active, conv_other_tenant])
    db_session.flush()

    # Older handoff event + newer handoff event on conv_review
    db_session.add_all(
        [
            SmsConversationEvent(
                tenant_id=tenant_a.id,
                conversation_id=conv_review.id,
                type="ai_handoff_required",
                meta={"reason": "Older missing fact"},
                created_at=now - timedelta(minutes=5),
            ),
            SmsConversationEvent(
                tenant_id=tenant_a.id,
                conversation_id=conv_review.id,
                type="ai_handoff_required",
                meta={"reason": "Does Tori offer couples bookings?"},
                created_at=now - timedelta(minutes=1),
            ),
            # Unrelated event after handoff must not mask the handoff reason
            SmsConversationEvent(
                tenant_id=tenant_a.id,
                conversation_id=conv_review.id,
                type="ai_reply_skipped",
                meta={"reason": "superseded_customer_turn_post_llm"},
                created_at=now,
            ),
            # Historical handoff event on an already-resolved/auto-reply conversation
            SmsConversationEvent(
                tenant_id=tenant_a.id,
                conversation_id=conv_active.id,
                type="ai_handoff_required",
                meta={"reason": "Old resolved question"},
                created_at=now - timedelta(minutes=3),
            ),
            # Tenant B handoff event
            SmsConversationEvent(
                tenant_id=tenant_b.id,
                conversation_id=conv_other_tenant.id,
                type="ai_handoff_required",
                meta={"reason": "Tenant B confidential missing fact"},
                created_at=now,
            ),
            # Malformed cross-tenant event pointing at conv_review.id must never leak into Tenant A
            SmsConversationEvent(
                tenant_id=tenant_b.id,
                conversation_id=conv_review.id,
                type="ai_handoff_required",
                meta={"reason": "Cross-tenant injected reason"},
                created_at=now + timedelta(seconds=10),
            ),
        ]
    )
    db_session.commit()

    headers_a = _auth_headers(tenant_a, admin_a)
    headers_b = _auth_headers(tenant_b, admin_b)

    # List endpoint (Tenant A)
    list_resp = client.get("/api/admin/sms/conversations", headers=headers_a)
    assert list_resp.status_code == 200, list_resp.text
    by_id = {row["id"]: row for row in list_resp.json()}
    assert conv_other_tenant.id not in by_id
    assert by_id[conv_review.id]["handoff_reason"] == "Does Tori offer couples bookings?"
    assert by_id[conv_active.id]["handoff_reason"] is None

    # Detail endpoint (Tenant A)
    detail_resp = client.get(
        f"/api/admin/sms/conversations/{conv_review.id}",
        headers=headers_a,
    )
    assert detail_resp.status_code == 200, detail_resp.text
    assert detail_resp.json()["handoff_reason"] == "Does Tori offer couples bookings?"

    # Cross-tenant detail access blocked
    cross_resp = client.get(
        f"/api/admin/sms/conversations/{conv_review.id}",
        headers=headers_b,
    )
    assert cross_resp.status_code == 404

    # Tenant B sees only its own handoff_reason
    detail_b = client.get(
        f"/api/admin/sms/conversations/{conv_other_tenant.id}",
        headers=headers_b,
    )
    assert detail_b.status_code == 200, detail_b.text
    assert detail_b.json()["handoff_reason"] == "Tenant B confidential missing fact"

    # Clearing review state clears handoff_reason back to None
    clear_resp = client.post(
        f"/api/admin/sms/conversations/{conv_review.id}/review-state/clear",
        headers=headers_a,
    )
    assert clear_resp.status_code == 200, clear_resp.text
    after_clear = client.get(
        f"/api/admin/sms/conversations/{conv_review.id}",
        headers=headers_a,
    )
    assert after_clear.status_code == 200, after_clear.text
    assert after_clear.json()["state"] != "needs-review"
    assert after_clear.json()["handoff_reason"] is None


def test_prompt_builders_instruct_specific_missing_facts_only():
    bootcamp_instr = build_bootcamp_instructions(agent_name="Tori")
    bootcamp_unified = _assemble_bootcamp_unified_prompt(agent_name="Tori")

    for name, prompt_text in (
        ("IMMUTABLE_SAFETY_POLICY", IMMUTABLE_SAFETY_POLICY),
        ("DEFAULT_CORE_SAFETY_RULES", DEFAULT_CORE_SAFETY_RULES),
        ("build_bootcamp_instructions", bootcamp_instr),
        ("_assemble_bootcamp_unified_prompt", bootcamp_unified),
    ):
        lower = prompt_text.lower()
        assert "[[handoff:" in lower, f"{name} missing [[HANDOFF:]] tag guidance"
        assert "only the exact specific missing fact" in lower, (
            f"{name} must instruct naming only exact specific missing fact(s)"
        )
        assert "never repeat the customer's full message" in lower, (
            f"{name} must forbid repeating the customer's full message"
        )


def test_autopilot_pricing_and_booking_link_auto_sends_without_needs_review(
    db_session, monkeypatch
):
    bundle = _seed_tenant(db_session)
    tenant = bundle["tenant"]
    provider = bundle["provider"]
    account = bundle["account"]

    now = datetime.now(timezone.utc)
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61412000511",
        state="active",
        ai_enabled=True,
        last_activity_at=now,
    )
    db_session.add(conv)
    db_session.flush()

    turn_ref = f"turn-{uuid.uuid4().hex[:8]}"
    inbound = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="What are your prices and booking link?",
        direction="inbound",
        author_type="customer",
        status="received",
        customer_turn_ref=turn_ref,
        occurred_at=now,
        received_at=now,
    )
    db_session.add(inbound)
    db_session.commit()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-synthetic-autopilot")
    monkeypatch.setattr(
        ai_orchestrator,
        "run_assistant_runtime_sms_turn",
        lambda **kwargs: SimpleNamespace(
            reply_text="Our 60-minute session is $150 and you can book anytime on our website.",
            runtime_context=None,
            executed_tools=[],
        ),
    )

    ok = asyncio.run(
        run_ai_orchestration(
            db=db_session,
            account=account,
            conversation=conv,
            turn_ref=turn_ref,
            ai_mode="autopilot",
            use_tool_runtime=True,
            source_message_id=inbound.id,
        )
    )
    assert ok is True
    db_session.refresh(conv)
    assert conv.state == "active"

    ai_msg = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conv.id,
            SmsMessage.author_type == "ai",
        )
        .order_by(SmsMessage.id.desc())
        .first()
    )
    assert ai_msg is not None
    assert ai_msg.status == "queued"

    ev = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "ai_reply_generated",
        )
        .order_by(SmsConversationEvent.id.desc())
        .first()
    )
    assert ev is not None
    assert ev.tenant_id == tenant.id
    assert (ev.meta or {}).get("requires_review") is False
    assert "reason" not in (ev.meta or {})


def test_unverified_dynamic_availability_holds_draft_with_reason_and_exposes_handoff_reason(
    client, db_session, monkeypatch
):
    bundle = _seed_tenant(db_session)
    tenant = bundle["tenant"]
    admin = bundle["admin"]
    provider = bundle["provider"]
    account = bundle["account"]

    now = datetime.now(timezone.utc)
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61412000522",
        state="active",
        ai_enabled=True,
        last_activity_at=now,
    )
    db_session.add(conv)
    db_session.flush()

    turn_ref = f"turn-{uuid.uuid4().hex[:8]}"
    inbound = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="What slots are available at 3pm?",
        direction="inbound",
        author_type="customer",
        status="received",
        customer_turn_ref=turn_ref,
        occurred_at=now,
        received_at=now,
    )
    db_session.add(inbound)
    db_session.commit()

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-synthetic-dynamic")
    monkeypatch.setattr(
        ai_orchestrator,
        "run_assistant_runtime_sms_turn",
        lambda **kwargs: SimpleNamespace(
            reply_text="Let me double-check 3pm availability for you.",
            runtime_context=None,
            executed_tools=[],
        ),
    )

    ok = asyncio.run(
        run_ai_orchestration(
            db=db_session,
            account=account,
            conversation=conv,
            turn_ref=turn_ref,
            ai_mode="autopilot",
            use_tool_runtime=True,
            source_message_id=inbound.id,
        )
    )
    assert ok is True
    db_session.refresh(conv)
    assert conv.state == "needs-review"

    ai_msg = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conv.id,
            SmsMessage.author_type == "ai",
        )
        .order_by(SmsMessage.id.desc())
        .first()
    )
    assert ai_msg is not None
    assert ai_msg.status == "draft"

    expected_reason = (
        "Dynamic availability or booking-change question answered without "
        "tool verification — please review the pending draft."
    )
    ev = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "ai_reply_generated",
        )
        .order_by(SmsConversationEvent.id.desc())
        .first()
    )
    assert ev is not None
    assert ev.tenant_id == tenant.id
    assert (ev.meta or {}).get("reason") == expected_reason

    # A newer auto-sent ai_reply_generated without a reason must not clobber the held reason
    db_session.add(
        SmsConversationEvent(
            tenant_id=tenant.id,
            conversation_id=conv.id,
            type="ai_reply_generated",
            meta={"message_id": ai_msg.id, "ai_mode": "autopilot", "requires_review": False},
            created_at=now + timedelta(seconds=5),
        )
    )
    db_session.commit()

    headers = _auth_headers(tenant, admin)
    list_resp = client.get("/api/admin/sms/conversations", headers=headers)
    assert list_resp.status_code == 200, list_resp.text
    by_id = {row["id"]: row for row in list_resp.json()}
    assert by_id[conv.id]["handoff_reason"] == expected_reason


def test_approve_draft_sets_outbound_job_tenant_id_clears_needs_review_and_sets_event_tenant_id(
    client, db_session
):
    bundle = _seed_tenant(db_session)
    tenant = bundle["tenant"]
    admin = bundle["admin"]
    provider = bundle["provider"]
    account = bundle["account"]

    now = datetime.now(timezone.utc)
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61412000533",
        state="needs-review",
        ai_enabled=True,
        last_activity_at=now,
    )
    db_session.add(conv)
    db_session.flush()

    draft_one = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="Draft reply one for approval.",
        direction="outbound",
        author_type="ai",
        status="draft",
        occurred_at=now,
    )
    draft_two = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="Draft reply two for approval.",
        direction="outbound",
        author_type="ai",
        status="draft",
        occurred_at=now + timedelta(seconds=1),
    )
    db_session.add_all([draft_one, draft_two])
    db_session.commit()

    headers = _auth_headers(tenant, admin)

    # Approve first draft via POST /messages/{id}/approve -> second draft still pending, so stays needs-review
    resp_one = client.post(
        f"/api/admin/sms/conversations/messages/{draft_one.id}/approve",
        headers=headers,
    )
    assert resp_one.status_code == 200, resp_one.text
    db_session.refresh(conv)
    assert conv.state == "needs-review"

    job_one = (
        db_session.query(SmsOutboundJob)
        .filter(SmsOutboundJob.message_id == draft_one.id)
        .first()
    )
    assert job_one is not None
    assert job_one.tenant_id == tenant.id
    assert job_one.status == "PENDING"

    ev_one = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "draft_approved",
        )
        .order_by(SmsConversationEvent.id.desc())
        .first()
    )
    assert ev_one is not None
    assert ev_one.tenant_id == tenant.id

    # Approve remaining draft via POST /drafts/{id}/review -> no more pending drafts, transitions needs-review -> active
    resp_two = client.post(
        f"/api/admin/sms/conversations/drafts/{draft_two.id}/review",
        json={"action": "approve"},
        headers=headers,
    )
    assert resp_two.status_code == 200, resp_two.text
    db_session.refresh(conv)
    assert conv.state == "active"

    job_two = (
        db_session.query(SmsOutboundJob)
        .filter(SmsOutboundJob.message_id == draft_two.id)
        .first()
    )
    assert job_two is not None
    assert job_two.tenant_id == tenant.id
    assert job_two.status == "PENDING"

    events = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "draft_approved",
        )
        .all()
    )
    assert len(events) == 2
    assert all(ev.tenant_id == tenant.id for ev in events)
