"""Tests for Phase 3A Native Two-Stage Conversational SMS Booking."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.state_machine import BookingStatus
from app.models.booking import Booking
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.client import Client
from app.models.outbox import OutboxEvent
from app.models.provider import Provider
from app.models.schedule import ReservedTime
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_account import SmsAccount
from app.models.sms_booking_proposal import SmsBookingProposal
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsConversationEvent
from app.models.tenant import Tenant
from app.services.assistant.runtime_context import RuntimeContext
from app.services.assistant.runtime_service import sanitize_tool_audit
from app.services.assistant.tools import (
    ALLOWED_TOOL_NAMES,
    AssistantToolEngine,
    get_assistant_tool_definitions,
)
from app.services.booking.conversational_booking_service import (
    confirm_sms_booking_proposal,
    is_explicit_booking_confirmation,
    is_explicit_booking_rejection,
    propose_sms_booking,
)
from app.services.sms.ai_orchestrator import run_ai_orchestration


@pytest.fixture
def sms_booking_env(db_session):
    """Seed two isolated tenants with providers, services, accounts, and conversations."""
    t1 = Tenant(
        name="Harbour Wellness",
        subdomain="harbour-wellness",
        timezone="Australia/Sydney",
        allow_in_call=True,
        allow_out_call=True,
    )
    t2 = Tenant(
        name="Other Clinic",
        subdomain="other-clinic",
        timezone="Australia/Melbourne",
        allow_in_call=True,
        allow_out_call=True,
    )
    db_session.add_all([t1, t2])
    db_session.flush()

    p1 = Provider(
        tenant_id=t1.id,
        name="Dr. Maya",
        active=True,
        allow_in_call=True,
        allow_out_call=True,
    )
    p2 = Provider(
        tenant_id=t2.id,
        name="Dr. Owen",
        active=True,
        allow_in_call=True,
        allow_out_call=True,
    )
    db_session.add_all([p1, p2])
    db_session.flush()

    s1 = Service(
        tenant_id=t1.id,
        name="Deep Tissue Massage",
        duration=60,
        price=120.0,
        active=True,
        allow_in_call=True,
        allow_out_call=True,
        deposit_amount=0.0,
    )
    s1_deposit = Service(
        tenant_id=t1.id,
        name="VIP Package",
        duration=90,
        price=300.0,
        active=True,
        allow_in_call=True,
        allow_out_call=False,
        deposit_amount=50.0,
    )
    s2 = Service(
        tenant_id=t2.id,
        name="Other Service",
        duration=30,
        price=80.0,
        active=True,
        allow_in_call=True,
        allow_out_call=False,
        deposit_amount=0.0,
    )
    db_session.add_all([s1, s1_deposit, s2])
    db_session.flush()

    db_session.add_all(
        [
            ServiceProvider(tenant_id=t1.id, provider_id=p1.id, service_id=s1.id),
            ServiceProvider(tenant_id=t1.id, provider_id=p1.id, service_id=s1_deposit.id),
            ServiceProvider(tenant_id=t2.id, provider_id=p2.id, service_id=s2.id),
        ]
    )

    acc1 = SmsAccount(
        tenant_id=t1.id,
        provider_id=p1.id,
        transport_type="simulator",
        display_name="Maya SMS",
        sender_address="+61499000111",
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
    )
    acc2 = SmsAccount(
        tenant_id=t2.id,
        provider_id=p2.id,
        transport_type="simulator",
        display_name="Owen SMS",
        sender_address="+61499000222",
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
    )
    db_session.add_all([acc1, acc2])
    db_session.flush()

    conv1 = SmsConversation(
        tenant_id=t1.id,
        provider_id=p1.id,
        sms_account_id=acc1.id,
        customer_address="+61411222333",
        state="auto-reply",
        unread_count=0,
    )
    conv2 = SmsConversation(
        tenant_id=t2.id,
        provider_id=p2.id,
        sms_account_id=acc2.id,
        customer_address="+61444555666",
        state="auto-reply",
        unread_count=0,
    )
    db_session.add_all([conv1, conv2])
    db_session.commit()

    return {
        "t1": t1,
        "t2": t2,
        "p1": p1,
        "p2": p2,
        "s1": s1,
        "s1_deposit": s1_deposit,
        "s2": s2,
        "acc1": acc1,
        "acc2": acc2,
        "conv1": conv1,
        "conv2": conv2,
    }


def _future_local_iso(days: int = 3, hour: int = 14) -> str:
    target = datetime.now(timezone.utc) + timedelta(days=days)
    return f"{target.date().isoformat()}T{hour:02d}:00:00"


def _add_inbound(db, account, conv, body: str, turn_ref: str) -> SmsMessage:
    now = datetime.now(timezone.utc)
    msg = SmsMessage(
        tenant_id=conv.tenant_id,
        provider_id=conv.provider_id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body=body,
        direction="inbound",
        author_type="customer",
        status="received",
        customer_turn_ref=turn_ref,
        occurred_at=now,
        received_at=now,
    )
    db.add(msg)
    db.commit()
    return msg


# ---------------------------------------------------------------------------
# 1. Strict confirmation & rejection whitelists
# ---------------------------------------------------------------------------


def test_confirmation_and_rejection_whitelists():
    for ok in ("yes", "Yes!", "Yes, please.", "yep", "yeah", "confirm", "book it", "go ahead", "sounds good", "lock it in"):
        assert is_explicit_booking_confirmation(ok) is True, f"Expected confirmation for {ok!r}"

    for bad in ("yes but 4pm", "maybe", "yes?", "confirm?", "sounds good if it is cheaper", "no", ""):
        assert is_explicit_booking_confirmation(bad) is False, f"Expected non-confirmation for {bad!r}"

    for rej in ("no", "No thanks!", "cancel", "never mind", "don't book"):
        assert is_explicit_booking_rejection(rej) is True, f"Expected rejection for {rej!r}"

    for non_rej in ("no, make it 3pm instead", "cancel?", "yes", ""):
        assert is_explicit_booking_rejection(non_rej) is False, f"Expected non-rejection for {non_rej!r}"


# ---------------------------------------------------------------------------
# 2. Stage 1 proposal creates 0 bookings and 0 ReservedTime rows + TZ + supersede
# ---------------------------------------------------------------------------


def test_stage1_proposal_creates_zero_bookings_and_supersedes_prior(db_session, sms_booking_env):
    env = sms_booking_env
    res1 = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=3, hour=14),
        created_turn_ref="turn-1",
        client_name="Alex Customer",
        notes="Prefer firm pressure",
    )
    assert res1["success"] is True
    assert res1["status"] == "awaiting_confirmation"
    assert db_session.query(Booking).count() == 0
    assert db_session.query(ReservedTime).count() == 0

    # Sanitized audit event has ZERO PII and ZERO proposal_token
    ev = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == env["conv1"].id,
            SmsConversationEvent.type == "booking_proposal_created",
        )
        .first()
    )
    assert ev is not None
    assert ev.meta["proposal_id"] == res1["proposal_id"]
    assert "client_name" not in ev.meta
    assert "notes" not in ev.meta
    assert "proposal_token" not in ev.meta

    # Second proposal supersedes the first
    res2 = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=3, hour=16),
        created_turn_ref="turn-2",
    )
    assert res2["success"] is True
    p1_row = db_session.query(SmsBookingProposal).filter(SmsBookingProposal.id == res1["proposal_id"]).first()
    p2_row = db_session.query(SmsBookingProposal).filter(SmsBookingProposal.id == res2["proposal_id"]).first()
    assert p1_row.status == "superseded"
    assert p2_row.status == "awaiting_confirmation"


def test_stage1_invalid_tenant_timezone_fails_closed(db_session, sms_booking_env):
    env = sms_booking_env
    env["t1"].timezone = "Not/A_Real_Zone"
    db_session.commit()

    res = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=3, hour=14),
        created_turn_ref="turn-bad-tz",
    )
    assert res["success"] is False
    assert "timezone" in res["error"].lower()
    assert db_session.query(SmsBookingProposal).count() == 0


# ---------------------------------------------------------------------------
# 3. Same-turn confirmation is physically rejected
# ---------------------------------------------------------------------------


def test_same_turn_confirmation_rejected(db_session, sms_booking_env):
    env = sms_booking_env
    prop = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=3, hour=14),
        created_turn_ref="turn-same",
    )
    assert prop["success"] is True

    confirm_res = confirm_sms_booking_proposal(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        proposal_id=prop["proposal_id"],
        current_turn_ref="turn-same",
    )
    assert confirm_res["success"] is False
    assert confirm_res["status"] == "same_turn_rejected"
    assert db_session.query(Booking).count() == 0


# ---------------------------------------------------------------------------
# 4. Cross-turn confirmation creates atomic Booking + SlotAllocations + OutboxEvent
# ---------------------------------------------------------------------------


def test_cross_turn_confirmation_creates_atomic_booking_and_outbox(db_session, sms_booking_env):
    env = sms_booking_env
    # Stage 1 via AssistantToolEngine (server-enforced scoping)
    engine = AssistantToolEngine(allow_booking_mutations=True)
    ctx = RuntimeContext(
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        channel_type="sms",
        channel_account_id=env["acc1"].id,
        conversation_id=env["conv1"].id,
    )
    ctx.set_flag("turn_ref", "turn-1")

    prop_res = engine.execute_tool(
        tool_name="propose_booking",
        arguments={
            "service_id": env["s1"].id,
            "start_time": _future_local_iso(days=4, hour=11),
            "client_name": "Jordan Lee",
        },
        context=ctx,
        db=db_session,
    )
    assert prop_res["success"] is True
    assert db_session.query(Booking).count() == 0

    # Stage 2: Customer replies "Yes, please!" on turn-2
    _add_inbound(db_session, env["acc1"], env["conv1"], "Yes, please!", "turn-2")

    with patch("httpx.AsyncClient") as mock_http:
        ok = asyncio.run(
            run_ai_orchestration(db_session, env["acc1"], env["conv1"], "turn-2")
        )
        assert ok is True
        # Deterministic confirmation ran BEFORE any LLM HTTP call
        mock_http.assert_not_called()

    bookings = db_session.query(Booking).filter(Booking.tenant_id == env["t1"].id).all()
    assert len(bookings) == 1
    booking = bookings[0]
    assert booking.status == BookingStatus.CONFIRMED
    assert booking.idempotency_key == f"sms-proposal:{env['t1'].id}:{env['conv1'].id}:{prop_res['proposal_id']}"

    allocs = (
        db_session.query(BookingSlotAllocation)
        .filter(BookingSlotAllocation.booking_id == booking.id)
        .all()
    )
    assert len(allocs) > 0

    outbox = (
        db_session.query(OutboxEvent)
        .filter(
            OutboxEvent.tenant_id == env["t1"].id,
            OutboxEvent.type == "booking.created",
        )
        .all()
    )
    assert len(outbox) == 1

    prop_row = db_session.query(SmsBookingProposal).filter(SmsBookingProposal.id == prop_res["proposal_id"]).first()
    assert prop_row.status == "confirmed"
    assert prop_row.booking_id == booking.id
    assert prop_row.confirmed_turn_ref == "turn-2"

    db_session.refresh(env["conv1"])
    assert env["conv1"].client_id == booking.client_id

    outbound_msg = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == env["conv1"].id,
            SmsMessage.author_type == "ai",
            SmsMessage.customer_turn_ref == "turn-2",
        )
        .first()
    )
    assert outbound_msg is not None
    assert outbound_msg.status == "queued"
    assert f"Ref #{booking.id}" in outbound_msg.body


# ---------------------------------------------------------------------------
# 5. Idempotent replay
# ---------------------------------------------------------------------------


def test_confirm_proposal_idempotent_replay(db_session, sms_booking_env):
    env = sms_booking_env
    prop = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=4, hour=15),
        created_turn_ref="turn-idem-1",
    )
    first = confirm_sms_booking_proposal(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        proposal_id=prop["proposal_id"],
        current_turn_ref="turn-idem-2",
    )
    second = confirm_sms_booking_proposal(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        proposal_id=prop["proposal_id"],
        current_turn_ref="turn-idem-2",
    )
    assert first["success"] is True
    assert second["success"] is True
    assert second["idempotent_replay"] is True
    assert second["booking_id"] == first["booking_id"]
    assert db_session.query(Booking).count() == 1


# ---------------------------------------------------------------------------
# 6. Expiry
# ---------------------------------------------------------------------------


def test_expired_proposal_fails_confirmation(db_session, sms_booking_env):
    env = sms_booking_env
    prop = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=4, hour=12),
        created_turn_ref="turn-exp-1",
    )
    row = db_session.query(SmsBookingProposal).filter(SmsBookingProposal.id == prop["proposal_id"]).first()
    row.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db_session.commit()

    res = confirm_sms_booking_proposal(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        proposal_id=prop["proposal_id"],
        current_turn_ref="turn-exp-2",
    )
    assert res["success"] is False
    assert res["status"] == "expired"
    db_session.refresh(row)
    assert row.status == "expired"
    assert db_session.query(Booking).count() == 0


# ---------------------------------------------------------------------------
# 7. Slot conflict + ReservedTime status="reserved" filter
# ---------------------------------------------------------------------------


def test_slot_conflict_marks_proposal_conflict(db_session, sms_booking_env):
    env = sms_booking_env
    prop = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=5, hour=10),
        created_turn_ref="turn-conf-1",
    )
    prop_row = db_session.query(SmsBookingProposal).filter(SmsBookingProposal.id == prop["proposal_id"]).first()

    # Competing booking grabs the exact same slot before customer confirms
    other_client = Client(tenant_id=env["t1"].id, name="Rival Client", phone="+61400000999", active=True)
    db_session.add(other_client)
    db_session.flush()
    competing = Booking(
        tenant_id=env["t1"].id,
        client_id=other_client.id,
        provider_id=env["p1"].id,
        service_id=env["s1"].id,
        start_time=prop_row.start_time,
        end_time=prop_row.end_time,
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(competing)
    db_session.commit()

    res = confirm_sms_booking_proposal(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        proposal_id=prop["proposal_id"],
        current_turn_ref="turn-conf-2",
    )
    assert res["success"] is False
    assert res["status"] == "conflict"
    db_session.refresh(prop_row)
    assert prop_row.status == "conflict"
    assert db_session.query(Booking).count() == 1


def test_released_reserved_time_does_not_block_proposal(db_session, sms_booking_env):
    env = sms_booking_env
    start_dt = datetime.now(timezone.utc) + timedelta(days=5, hours=2)
    released = ReservedTime(
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        start_time=start_dt,
        end_time=start_dt + timedelta(hours=1),
        status="released",
        expires_at=datetime.now(timezone.utc) + timedelta(hours=2),
    )
    db_session.add(released)
    db_session.commit()

    res = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=start_dt.isoformat(),
        created_turn_ref="turn-res-released",
    )
    assert res["success"] is True


# ---------------------------------------------------------------------------
# 8. Rejection via orchestrator
# ---------------------------------------------------------------------------


def test_rejection_marks_proposal_rejected_and_falls_through(db_session, sms_booking_env):
    env = sms_booking_env
    prop = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=5, hour=14),
        created_turn_ref="turn-rej-1",
    )
    _add_inbound(db_session, env["acc1"], env["conv1"], "Never mind", "turn-rej-2")

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.json.return_value = {"choices": [{"message": {"content": "No problem at all!"}}]}
    mock_resp.raise_for_status = MagicMock()

    with patch("httpx.AsyncClient") as mock_client_class, patch(
        "app.core.config.settings.OPENAI_API_KEY", "sk-test-key"
    ):
        mock_client = AsyncMock()
        mock_client.__aenter__.return_value = mock_client
        mock_client_class.return_value = mock_client
        mock_client.post.return_value = mock_resp

        ok = asyncio.run(run_ai_orchestration(db_session, env["acc1"], env["conv1"], "turn-rej-2"))
        assert ok is True
        mock_client.post.assert_called_once()

    row = db_session.query(SmsBookingProposal).filter(SmsBookingProposal.id == prop["proposal_id"]).first()
    assert row.status == "rejected"
    assert db_session.query(Booking).count() == 0


# ---------------------------------------------------------------------------
# 9. Cross-tenant isolation, scoping-key stripping, no confirm_booking, PII audit
# ---------------------------------------------------------------------------


def test_cross_tenant_isolation_and_tool_surface_security(db_session, sms_booking_env):
    env = sms_booking_env

    # confirm_booking is NEVER exposed
    assert "confirm_booking" not in ALLOWED_TOOL_NAMES
    mut_defs = get_assistant_tool_definitions(allow_booking_mutations=True)
    mut_names = [d["function"]["name"] for d in mut_defs]
    assert "propose_booking" in mut_names
    assert "confirm_booking" not in mut_names

    # Default definitions contain 11 read-only tools (5 core + 6 Port 1A booking discovery tools)
    assert len(get_assistant_tool_definitions()) == 11
    assert "signal_customer_arrival" in mut_names

    # Model cannot supply forbidden scoping keys; engine strips them and enforces Tenant 1
    engine = AssistantToolEngine(allow_booking_mutations=True)
    ctx = RuntimeContext(
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        channel_type="sms",
        channel_account_id=env["acc1"].id,
        conversation_id=env["conv1"].id,
    )
    ctx.set_flag("turn_ref", "turn-iso-1")

    # Attempt to book Tenant 2's service with spoofed scoping keys
    res = engine.execute_tool(
        tool_name="propose_booking",
        arguments={
            "service_id": env["s2"].id,  # belongs to Tenant 2
            "start_time": _future_local_iso(days=5, hour=14),
            "tenant_id": env["t2"].id,
            "provider_id": env["p2"].id,
            "conversation_id": env["conv2"].id,
            "client_id": 999,
            "sms_account_id": env["acc2"].id,
            "customer_phone": "+61400000000",
            "idempotency_key": "spoofed-key",
        },
        context=ctx,
        db=db_session,
    )
    assert res["success"] is False
    assert ctx.get_flag("attempted_scoping_override") is True

    # Confirming Tenant 1's proposal from Tenant 2 fails closed
    p1_res = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=5, hour=15),
        created_turn_ref="turn-t1",
    )
    cross_confirm = confirm_sms_booking_proposal(
        db_session,
        tenant_id=env["t2"].id,
        provider_id=env["p2"].id,
        conversation_id=env["conv2"].id,
        proposal_id=p1_res["proposal_id"],
        current_turn_ref="turn-t2",
    )
    assert cross_confirm["success"] is False
    assert cross_confirm["status"] == "not_found"

    # sanitize_tool_audit strips all PII & scoping keys
    audit = sanitize_tool_audit(
        "propose_booking",
        {
            "service_id": env["s1"].id,
            "start_time": "2026-12-20T14:00:00",
            "client_name": "Secret Name",
            "service_address": "123 Private St",
            "notes": "Private medical note",
            "tenant_id": env["t1"].id,
        },
        {"success": True, "proposal_id": 1, "proposal_token": "tok-secret"},
    )
    assert "client_name" not in audit["argument_keys"]
    assert "service_address" not in audit["argument_keys"]
    assert "notes" not in audit["argument_keys"]
    assert "tenant_id" not in audit["argument_keys"]
    assert "proposal_token" not in audit["result_keys"]


# ---------------------------------------------------------------------------
# 10. Fail-closed: deposit_amount > 0 & management_approval_required
# ---------------------------------------------------------------------------


def test_deposit_and_management_approval_fail_closed(db_session, sms_booking_env):
    env = sms_booking_env

    # Deposit required -> escalate without creating proposal
    dep_res = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1_deposit"].id,
        start_time_iso=_future_local_iso(days=5, hour=14),
        created_turn_ref="turn-dep-1",
    )
    assert dep_res["success"] is False
    assert dep_res["requires_escalation"] is True
    assert dep_res["escalation_reason"] == "deposit_required"
    assert db_session.query(SmsBookingProposal).count() == 0

    # Management approval required -> escalate without creating proposal
    flagged_client = Client(
        tenant_id=env["t1"].id,
        name="Flagged Client",
        phone=env["conv1"].customer_address,
        active=True,
        management_approval_required=True,
    )
    db_session.add(flagged_client)
    db_session.commit()

    appr_res = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=5, hour=14),
        created_turn_ref="turn-appr-1",
    )
    assert appr_res["success"] is False
    assert appr_res["requires_escalation"] is True
    assert appr_res["escalation_reason"] == "management_approval_required"
    assert db_session.query(SmsBookingProposal).count() == 0


# ---------------------------------------------------------------------------
# 11. Simulation mode blocks propose_booking
# ---------------------------------------------------------------------------


def test_simulation_mode_blocks_propose_booking(db_session, sms_booking_env):
    env = sms_booking_env
    engine = AssistantToolEngine(allow_booking_mutations=True)
    ctx = RuntimeContext(
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        channel_type="sms",
        channel_account_id=env["acc1"].id,
        conversation_id=env["conv1"].id,
    )
    ctx.set_flag("turn_ref", "turn-sim-1")
    ctx.set_flag("is_simulation", True)

    res = engine.execute_tool(
        tool_name="propose_booking",
        arguments={
            "service_id": env["s1"].id,
            "start_time": _future_local_iso(days=5, hour=14),
        },
        context=ctx,
        db=db_session,
    )
    assert res["success"] is False
    assert "simulation" in res["error"].lower()
    assert db_session.query(SmsBookingProposal).count() == 0


# ---------------------------------------------------------------------------
# 12. Draft mode blocks auto-write on Turn 2 confirmation
# ---------------------------------------------------------------------------


def test_draft_mode_blocks_auto_booking_on_confirmation(db_session, sms_booking_env):
    env = sms_booking_env
    env["acc1"].ai_mode = "draft"
    db_session.commit()

    prop = propose_sms_booking(
        db_session,
        tenant_id=env["t1"].id,
        provider_id=env["p1"].id,
        conversation_id=env["conv1"].id,
        service_id=env["s1"].id,
        start_time_iso=_future_local_iso(days=5, hour=14),
        created_turn_ref="turn-draft-1",
    )
    assert prop["success"] is True

    _add_inbound(db_session, env["acc1"], env["conv1"], "Yes", "turn-draft-2")

    with patch("httpx.AsyncClient") as mock_http:
        ok = asyncio.run(
            run_ai_orchestration(db_session, env["acc1"], env["conv1"], "turn-draft-2")
        )
        assert ok is True
        mock_http.assert_not_called()

    # Zero bookings created in draft mode; conversation escalated to needs-review
    assert db_session.query(Booking).count() == 0
    db_session.refresh(env["conv1"])
    assert env["conv1"].state == "needs-review"

    ev = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == env["conv1"].id,
            SmsConversationEvent.type == "booking_confirmation_requires_review",
        )
        .first()
    )
    assert ev is not None
    assert ev.meta["proposal_id"] == prop["proposal_id"]
    assert ev.meta["requires_review"] is True
