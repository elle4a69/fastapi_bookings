"""Focused regression tests for the 10 closed-loop soak bugfixes (P0-1..4, P1-1..3, P2-1..3)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.exc import IntegrityError

from app.api.deps import get_current_tenant_user
from app.core.clock import clear_sandbox_clock_cache, virtual_clock_context
from app.core.state_machine import BookingStatus
from app.models import (
    Booking,
    Client,
    NotificationLog,
    PlatformEntitlementGrant,
    Provider,
    ProviderWorkDay,
    Service,
    ServiceProvider,
    SimulationActor,
    SimulationSession,
    SmsAccount,
    SmsConversation,
    SmsMessage,
    SmsOutboundJob,
    Tenant,
    User,
)
from app.services.assistant.runtime_context import RuntimeContext
from app.services.assistant.runtime_service import (
    AssistantRuntimeService,
    AssistantRuntimeUpstreamError,
)
from app.services.resident_agent.sentinel_scheduler import SentinelScheduler
from app.services.simulation.lifecycle_runner import (
    _detect_new_booking_for_actor,
    _handle_conversational_reply,
    _load_conversation_history,
    _progress_actors,
    _spawn_actor_if_due,
    acquire_simulation_lease,
    release_simulation_lease,
)
from app.services.simulation.sandbox_cloner import compute_next_business_day_0900_utc
from app.services.sms.ai_orchestrator import (
    run_assistant_runtime_sms_turn,
    strip_internal_timestamp_prefixes,
)
from app.services.sms.booking_facade import check_availability
from app.services.sms.outbox_worker import process_pending_sms_outbound_jobs


def _make_sandbox_fixture(db_session, *, tz: str = "Australia/Sydney"):
    tenant = Tenant(
        name="Soak Bugfix Salon",
        subdomain=f"soak-fix-{int(datetime.now(timezone.utc).timestamp() * 1000) % 1000000}",
        timezone=tz,
        is_sandbox=True,
    )
    db_session.add(tenant)
    db_session.flush()

    provider = Provider(
        tenant_id=tenant.id,
        name="Tori",
        active=True,
    )
    db_session.add(provider)
    db_session.flush()

    service = Service(
        tenant_id=tenant.id,
        name="60 Min Massage",
        duration=60,
        price=150,
        active=True,
    )
    db_session.add(service)
    db_session.flush()

    db_session.add(
        ServiceProvider(
            tenant_id=tenant.id,
            service_id=service.id,
            provider_id=provider.id,
        )
    )

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        display_name="Sim Line",
        transport_type="simulator",
        sender_address="+61491570000",
        is_enabled=True,
        ai_mode="auto-reply",
    )
    db_session.add(account)
    db_session.flush()

    vnow = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    session = SimulationSession(
        tenant_id=tenant.id,
        status="running",
        virtual_now=vnow,
        next_spawn_at=vnow,
        speed_multiplier=15.0,
        spawn_interval_sim_minutes=45,
        max_concurrent_clients=8,
        run_epoch=1,
    )
    db_session.add(session)
    db_session.commit()
    return tenant, provider, service, account, session


# ---------------------------------------------------------------------------
# P0-1: Synthetic Actor Amnesia & Thread Safety
# ---------------------------------------------------------------------------


def test_p0_1_load_conversation_history_uses_persona_tori_and_text(db_session):
    tenant, provider, _service, account, _session = _make_sandbox_fixture(db_session)
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570001",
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
                body="Hi, free today?",
                direction="inbound",
                author_type="customer",
                status="received",
            ),
            SmsMessage(
                tenant_id=tenant.id,
                provider_id=provider.id,
                sms_account_id=account.id,
                conversation_id=conv.id,
                body="Yes, 2pm is open!",
                direction="outbound",
                author_type="ai",
                status="sent",
            ),
        ]
    )
    db_session.commit()

    history = _load_conversation_history(db_session, conv.id)
    assert history == [
        {"role": "persona", "text": "Hi, free today?"},
        {"role": "tori", "text": "Yes, 2pm is open!"},
    ]


def test_p0_1_spawn_and_reply_seed_and_thread_safety(db_session):
    tenant, provider, _service, account, session = _make_sandbox_fixture(db_session)
    vnow = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    captured_calls = []

    def _fake_persona_reply(persona, history, seed=None, scenario=None, **kwargs):
        captured_calls.append(
            {"history": history, "seed": seed, "scenario": scenario, "kwargs": kwargs}
        )
        return "Sounds great, let's book 2pm!"

    with patch(
        "app.services.simulation.lifecycle_runner.generate_bootcamp_persona_reply",
        side_effect=_fake_persona_reply,
    ):
        asyncio.run(_spawn_actor_if_due(db_session, session, account, vnow))

    assert len(captured_calls) == 1
    spawn_call = captured_calls[0]
    assert spawn_call["seed"] == spawn_call["scenario"]["initial_prompt"]
    assert not str(spawn_call["seed"]).startswith("sim-")
    assert spawn_call["kwargs"]["db"] is None
    assert spawn_call["kwargs"]["service_names"] == ["60 Min Massage"]

    # Now test conversational reply passes seed=None, db=None, and persona/tori history
    actor = db_session.query(SimulationActor).filter(SimulationActor.session_id == session.id).first()
    assert actor is not None and actor.conversation_id is not None

    out_msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=actor.conversation_id,
        body="How about 2pm for a 60 Min Massage?",
        direction="outbound",
        author_type="ai",
        status="sent",
    )
    db_session.add(out_msg)
    actor.metadata_json = {**(actor.metadata_json or {}), "pending_reply_at": vnow.isoformat()}
    db_session.commit()

    with patch(
        "app.services.simulation.lifecycle_runner.generate_bootcamp_persona_reply",
        side_effect=_fake_persona_reply,
    ):
        asyncio.run(_handle_conversational_reply(db_session, session, account, actor, vnow + timedelta(minutes=5)))

    assert len(captured_calls) == 2
    reply_call = captured_calls[1]
    assert reply_call["seed"] is None
    assert reply_call["kwargs"]["db"] is None
    assert reply_call["kwargs"]["service_names"] == ["60 Min Massage"]
    assert any(item["role"] == "tori" and "2pm" in item["text"] for item in reply_call["history"])


# ---------------------------------------------------------------------------
# P0-2: Workday-Aware Sandbox Start Date
# ---------------------------------------------------------------------------


def test_p0_2_compute_next_business_day_respects_provider_workdays(db_session):
    tenant, provider, _service, _account, _session = _make_sandbox_fixture(
        db_session, tz="Australia/Sydney"
    )
    # Provider only works Wednesday (weekday=2) starting at 11:00 local
    db_session.add(
        ProviderWorkDay(
            tenant_id=tenant.id,
            provider_id=provider.id,
            weekday=2,
            start_time="11:00",
            end_time="19:00",
            is_working=True,
        )
    )
    db_session.commit()

    # Reference: Monday 2026-12-28 00:00 UTC (11:00 AEDT Mon)
    ref_utc = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    result_utc = compute_next_business_day_0900_utc(
        "Australia/Sydney", reference_utc=ref_utc, db=db_session, tenant_id=tenant.id
    )
    result_local = result_utc.astimezone(ZoneInfo("Australia/Sydney"))
    assert result_local.weekday() == 2  # Wednesday
    assert result_local.hour == 11 and result_local.minute == 0

    # If a workday starts earlier than 09:00 (e.g., 07:30 on Tuesday), clamp to 09:00 local
    db_session.add(
        ProviderWorkDay(
            tenant_id=tenant.id,
            provider_id=provider.id,
            weekday=1,
            start_time="07:30",
            end_time="17:00",
            is_working=True,
        )
    )
    db_session.commit()
    result_tue_utc = compute_next_business_day_0900_utc(
        "Australia/Sydney", reference_utc=ref_utc, db=db_session, tenant_id=tenant.id
    )
    result_tue_local = result_tue_utc.astimezone(ZoneInfo("Australia/Sydney"))
    assert result_tue_local.weekday() == 1  # Tuesday
    assert result_tue_local.hour == 9 and result_tue_local.minute == 0


# ---------------------------------------------------------------------------
# P0-3: get_current_tenant_user accepts db and binds sandbox clock without NameError
# ---------------------------------------------------------------------------


def test_p0_3_get_current_tenant_user_binds_sandbox_clock(db_session):
    tenant, _provider, _service, _account, _session = _make_sandbox_fixture(db_session)
    user = User(
        tenant_id=tenant.id,
        login="sandbox-admin",
        password_hash="not-used",
        role="owner",
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()

    clear_sandbox_clock_cache(tenant.id)
    res_tenant, res_user = asyncio.run(
        get_current_tenant_user(current_user=user, tenant=tenant, db=db_session)
    )
    assert res_tenant.id == tenant.id
    assert res_user.id == user.id


# ---------------------------------------------------------------------------
# P0-4: Empty Reply After Booking Confirmation Returns TurnResult Cleanly
# ---------------------------------------------------------------------------


def test_p0_4_empty_reply_after_booking_confirmation_succeeds_but_empty_without_booking_fails_closed(
    db_session,
):
    tenant, provider, _service, account, _session = _make_sandbox_fixture(db_session)
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570009",
    )
    db_session.add(conv)
    db_session.commit()

    def _make_fake_openai(tool_calls_first, final_content):
        call_index = {"n": 0}

        class _FakeCompletions:
            def create(self, **kwargs):
                call_index["n"] += 1
                if call_index["n"] == 1 and tool_calls_first:
                    tc = SimpleNamespace(
                        id="call_1",
                        function=SimpleNamespace(
                            name="confirm_booking_proposal",
                            arguments="{}",
                        ),
                    )
                    return SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))]
                    )
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content=final_content, tool_calls=None))]
                )

        class _FakeOpenAI:
            def __init__(self, **kwargs):
                self.chat = SimpleNamespace(completions=_FakeCompletions())

        return _FakeOpenAI

    ctx_ok = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        conversation_id=conv.id,
        channel="sms",
    )
    with patch(
        "app.services.assistant.runtime_service.is_openai_available", return_value=True
    ), patch(
        "openai.OpenAI", _make_fake_openai(tool_calls_first=True, final_content="")
    ), patch(
        "app.services.assistant.tools.AssistantToolEngine.execute_tool",
        return_value={"success": True, "booking_id": 42, "confirmation_sms_enqueued": True},
    ):
        turn_res = AssistantRuntimeService.execute_turn(
            db=db_session,
            runtime_context=ctx_ok,
            user_message="Yes please confirm",
            allow_booking_mutations=True,
        )
    assert turn_res.reply_text == ""
    assert conv.state != "needs-review"

    # Without any booking confirmation, empty reply MUST still fail closed
    ctx_fail = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        conversation_id=conv.id,
        channel="sms",
    )
    with patch(
        "app.services.assistant.runtime_service.is_openai_available", return_value=True
    ), patch(
        "openai.OpenAI", _make_fake_openai(tool_calls_first=False, final_content="")
    ):
        with pytest.raises(AssistantRuntimeUpstreamError):
            AssistantRuntimeService.execute_turn(
                db=db_session,
                runtime_context=ctx_fail,
                user_message="Hi there",
                allow_booking_mutations=True,
            )


# ---------------------------------------------------------------------------
# P1-1: Strip/Prevent [Sent: ...] Leak in Outbound Customer SMS
# ---------------------------------------------------------------------------


def test_p1_1_strip_internal_timestamp_prefixes_and_no_sent_prefix_in_history(db_session):
    assert (
        strip_internal_timestamp_prefixes(
            "[Sent: Monday 28 Dec 2026, 09:05 AM AEDT]\n[Processing now: Mon 28 Dec]\nSure, 2pm works!"
        )
        == "Sure, 2pm works!"
    )
    assert strip_internal_timestamp_prefixes("Normal SMS reply") == "Normal SMS reply"

    tenant, provider, _service, account, _session = _make_sandbox_fixture(db_session)
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570011",
    )
    db_session.add(conv)
    db_session.flush()

    db_session.add(
        SmsMessage(
            tenant_id=tenant.id,
            provider_id=provider.id,
            sms_account_id=account.id,
            conversation_id=conv.id,
            body="Sure, I have 2pm available.",
            direction="outbound",
            author_type="ai",
            status="sent",
        )
    )
    db_session.commit()

    captured_ctx = {}

    def _fake_execute_turn(**kwargs):
        captured_ctx["context"] = kwargs["runtime_context"]
        return SimpleNamespace(reply_text="Booked!", executed_tools=[], runtime_context=kwargs["runtime_context"])

    with patch(
        "app.services.assistant.runtime_service.AssistantRuntimeService.execute_turn",
        side_effect=_fake_execute_turn,
    ):
        run_assistant_runtime_sms_turn(
            db=db_session,
            account=account,
            conversation=conv,
            message_body="Sounds good!",
            turn_ref="turn-1",
        )

    assistant_turns = [
        t for t in captured_ctx["context"].message_history if t.role == "assistant"
    ]
    assert len(assistant_turns) == 1
    assert assistant_turns[0].content == "Sure, I have 2pm available."
    assert "[Sent:" not in assistant_turns[0].content


# ---------------------------------------------------------------------------
# P1-2: Local Timezone Display & tenant_now in booking_facade.check_availability
# ---------------------------------------------------------------------------


def test_p1_2_check_availability_uses_tenant_now_and_local_display(db_session):
    tenant, provider, service, _account, _session = _make_sandbox_fixture(
        db_session, tz="Australia/Sydney"
    )
    # 2026-12-28 00:00 UTC == Monday 28 Dec 2026 11:00 AM AEDT
    vnow = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    seen_dates = []

    def _fake_get_available_slots(**kwargs):
        seen_dates.append(kwargs["date"])
        if len(seen_dates) == 1:
            return [
                {
                    "start": datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc),
                    "end": datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc),
                }
            ]
        return []

    with virtual_clock_context(vnow, tenant.id), patch(
        "app.services.booking.availability_service.get_available_slots",
        side_effect=_fake_get_available_slots,
    ):
        slots = check_availability(
            db=db_session,
            provider_id=provider.id,
            service_id=service.id,
            date=None,
            search_days=1,
        )

    assert len(seen_dates) == 1
    assert seen_dates[0] == vnow
    assert len(slots) == 1
    assert slots[0]["display"] == "Monday December 28 at 11:00 AM"


# ---------------------------------------------------------------------------
# P1-3: Reschedule Actor Detection & Progression to Arrival
# ---------------------------------------------------------------------------


def test_p1_3_reschedule_actor_clears_booking_and_detects_rescheduled_booking(db_session):
    tenant, provider, service, account, session = _make_sandbox_fixture(db_session)
    vnow = datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc)
    orig_start = datetime(2026, 12, 28, 1, 45, tzinfo=timezone.utc)

    client = Client(tenant_id=tenant.id, name="Alex", phone="+61491570022")
    db_session.add(client)
    db_session.flush()

    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570022",
        client_id=client.id,
    )
    db_session.add(conv)
    db_session.flush()

    booking = Booking(
        tenant_id=tenant.id,
        provider_id=provider.id,
        service_id=service.id,
        client_id=client.id,
        client_name="Alex",
        start_time=orig_start,
        end_time=orig_start + timedelta(hours=1),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking)
    db_session.flush()

    actor = SimulationActor(
        tenant_id=tenant.id,
        session_id=session.id,
        persona_key="polite_planner",
        display_name="Alex",
        phone="+61491570022",
        behavior_profile="reschedule",
        stage="booking_confirmed",
        conversation_id=conv.id,
        booking_id=booking.id,
        next_action_at=vnow,
        turn_count=2,
        max_turns=10,
        metadata_json={},
    )
    db_session.add(actor)
    db_session.commit()

    with patch(
        "app.services.simulation.lifecycle_runner.generate_bootcamp_persona_reply",
        return_value="Could I push my appointment back by an hour?",
    ):
        asyncio.run(_progress_actors(db_session, session, account, vnow))

    db_session.refresh(actor)
    assert actor.stage == "inquiring"
    assert actor.booking_id is None
    assert actor.metadata_json["prev_booking_id"] == booking.id
    assert actor.metadata_json["prev_start_time"] == orig_start.isoformat()

    # Before the booking changes, _detect_new_booking_for_actor must NOT re-attach the old booking
    _detect_new_booking_for_actor(db_session, session, actor, vnow + timedelta(minutes=2))
    db_session.refresh(actor)
    assert actor.stage == "inquiring"
    assert actor.booking_id is None

    # After the booking is rescheduled to a new start_time, actor detects it and schedules arrival
    new_start = orig_start + timedelta(hours=1)
    booking.start_time = new_start
    booking.end_time = new_start + timedelta(hours=1)
    db_session.commit()

    _detect_new_booking_for_actor(db_session, session, actor, vnow + timedelta(minutes=5))
    db_session.refresh(actor)
    assert actor.stage == "booking_confirmed"
    assert actor.booking_id == booking.id
    assert actor.metadata_json.get("rescheduled") is True
    assert actor.next_action_at is not None
    # Scheduled around arrival (0..5 mins before new_start), NOT 45 mins before
    delta_mins = (new_start - actor.next_action_at.replace(tzinfo=timezone.utc)).total_seconds() / 60.0
    assert 0.0 <= delta_mins <= 5.0


# ---------------------------------------------------------------------------
# P2-1: SentinelScheduler._check_conversations does not crash with AttributeError
# ---------------------------------------------------------------------------


def test_p2_1_sentinel_check_conversations_no_attribute_error(db_session):
    scheduler = SentinelScheduler()
    res = scheduler._check_conversations(db_session)
    assert "error" not in res
    assert res["healthy"] is True
    assert isinstance(res["orphaned_conversations"], int)


# ---------------------------------------------------------------------------
# P2-2: Outbox Delivery Syncs notification_logs.status & dispatched_at
# ---------------------------------------------------------------------------


def test_p2_2_outbox_delivery_updates_notification_log_status(db_session):
    tenant, provider, _service, account, _session = _make_sandbox_fixture(db_session)
    db_session.add_all(
        [
            PlatformEntitlementGrant(
                tenant_id=tenant.id,
                entitlement_key="sms.enabled",
                value_type="boolean",
                granted_value="true",
                reason="test sandbox grant",
                is_revoked=False,
            ),
            PlatformEntitlementGrant(
                tenant_id=tenant.id,
                entitlement_key="sms.monthly_outbound_messages",
                value_type="numeric",
                granted_value="1000000",
                reason="test sandbox grant",
                is_revoked=False,
            ),
        ]
    )
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570033",
    )
    db_session.add(conv)
    db_session.flush()

    dedupe_key = f"t:{tenant.id}:confirm:1:booking:999"
    log_row = NotificationLog(
        channel="sms",
        recipient="+61491570033",
        body="Booking confirmed!",
        status="queued",
        provider="simulator",
        dedupe_key=dedupe_key,
    )
    db_session.add(log_row)

    msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        body="Booking confirmed!",
        direction="outbound",
        author_type="system",
        status="queued",
        client_request_id=dedupe_key,
    )
    db_session.add(msg)
    db_session.flush()

    job = SmsOutboundJob(
        tenant_id=tenant.id,
        sms_account_id=account.id,
        message_id=msg.id,
        status="PENDING",
    )
    db_session.add(job)
    db_session.commit()

    vnow = datetime(2026, 12, 28, 0, 5, tzinfo=timezone.utc)
    with virtual_clock_context(vnow, tenant.id):
        asyncio.run(
            process_pending_sms_outbound_jobs(
                db_session,
                tenant_id=tenant.id,
                run_subticks=False,
                now=vnow,
            )
        )

    db_session.refresh(msg)
    db_session.refresh(log_row)
    assert msg.status == "sent"
    assert log_row.status == "sent"
    assert log_row.dispatched_at is not None


# ---------------------------------------------------------------------------
# P2-3: release_simulation_lease recovers from aborted SQLAlchemy transaction
# ---------------------------------------------------------------------------


def test_p2_3_release_simulation_lease_recovers_after_aborted_transaction(db_session):
    _tenant, _provider, _service, _account, session = _make_sandbox_fixture(db_session)
    session_id = session.id
    token = acquire_simulation_lease(db_session, session_id, lease_seconds=120)
    assert token is not None

    # Force a real IntegrityError so the SQLAlchemy session enters pending-rollback state
    dup_tenant = Tenant(
        name="Dup",
        subdomain=db_session.query(Tenant.subdomain).filter(Tenant.id == session.tenant_id).scalar(),
        timezone="Australia/Sydney",
    )
    db_session.add(dup_tenant)
    with pytest.raises(IntegrityError):
        db_session.flush()

    # release_simulation_lease must cleanly rollback and release the lease
    release_simulation_lease(db_session, session_id, token)

    db_session.refresh(session)
    assert session.tick_locked_until is None
    assert session.tick_lease_token is None


# ---------------------------------------------------------------------------
# Soak Fix 1: Eliminate max_tool_turns Loop Causes (Strictly Fail-Closed)
# ---------------------------------------------------------------------------


def test_soak_fix1_confirm_uses_tenant_min_notice_and_widened_buffer_prefilter(db_session):
    from app.models.operational_settings import TenantOperationalSettings
    from app.services.booking.conversational_booking_service import (
        _check_slot_conflicts,
        confirm_sms_booking_proposal,
        propose_sms_booking,
    )

    tenant, provider, service, account, _session = _make_sandbox_fixture(db_session)
    service.buffer_before = 0
    service.buffer_after = 45
    db_session.add(
        TenantOperationalSettings(
            tenant_id=tenant.id,
            min_booking_notice_minutes=15,
        )
    )
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570101",
    )
    db_session.add(conv)
    db_session.commit()

    vnow = datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc)
    # 20 minutes out: satisfies tenant min_notice=15 (previously failed hardcoded 30-min check)
    start_20m = vnow + timedelta(minutes=20)
    with virtual_clock_context(vnow, tenant.id):
        prop_res = propose_sms_booking(
            db=db_session,
            tenant_id=tenant.id,
            provider_id=provider.id,
            conversation_id=conv.id,
            service_id=service.id,
            start_time_iso=start_20m.isoformat(),
            created_turn_ref="turn-1",
            sms_account_id=account.id,
        )
        assert prop_res["success"] is True

        conf_res = confirm_sms_booking_proposal(
            db=db_session,
            tenant_id=tenant.id,
            provider_id=provider.id,
            conversation_id=conv.id,
            proposal_id=prop_res["proposal_id"],
            current_turn_ref="turn-1",
            require_cross_turn=False,
        )
        assert conf_res["success"] is True

        # Existing booking ends at start_20m + 60m, plus 45m buffer_after => blocked until +105m.
        # A new booking starting 15m after existing end (with 0 buffer_before on new service)
        # must be caught by the widened SQL pre-filter!
        zero_buf_service = Service(
            tenant_id=tenant.id,
            name="Quick Consult",
            duration=30,
            buffer_before=0,
            buffer_after=0,
            price=80,
            active=True,
        )
        db_session.add(zero_buf_service)
        db_session.flush()
        candidate_start = start_20m + timedelta(minutes=75)
        candidate_end = candidate_start + timedelta(minutes=30)
        conflict = _check_slot_conflicts(
            db_session,
            tenant_id=tenant.id,
            provider_obj=provider,
            service_obj=zero_buf_service,
            start_time=candidate_start,
            end_time=candidate_end,
        )
        assert conflict is not None
        assert "overlaps" in conflict.lower()


def test_soak_fix1_duplicate_failed_tool_injects_stop_retrying_and_exhaustion_attaches_metadata(
    db_session,
):
    from app.models.sms_outbox import SmsConversationEvent
    from app.services.sms.ai_orchestrator import run_ai_orchestration

    tenant, provider, _service, account, _session = _make_sandbox_fixture(db_session)
    account.ai_mode = "autopilot"
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570102",
    )
    db_session.add(conv)
    db_session.flush()
    db_session.add(
        SmsMessage(
            tenant_id=tenant.id,
            provider_id=provider.id,
            sms_account_id=account.id,
            conversation_id=conv.id,
            body="Can I book something?",
            direction="inbound",
            author_type="customer",
            status="received",
            customer_turn_ref="turn-loop-1",
        )
    )
    db_session.commit()

    seen_tool_payloads = []
    call_count = {"n": 0}

    class _LoopingCompletions:
        def create(self, **kwargs):
            call_count["n"] += 1
            for m in kwargs.get("messages", []):
                if m.get("role") == "tool":
                    seen_tool_payloads.append(m.get("content"))
            tc = SimpleNamespace(
                id=f"call_{call_count['n']}",
                function=SimpleNamespace(
                    name="check_availability",
                    arguments='{"service_id": 99999, "start_date": "2026-12-28", "end_date": "2026-12-28"}',
                ),
            )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))]
            )

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_LoopingCompletions())

    with (
        patch("app.core.config.settings.OPENAI_API_KEY", "sk-test-loop"),
        patch("app.services.assistant.runtime_service.is_openai_available", return_value=True),
        patch("openai.OpenAI", _FakeOpenAI),
    ):
        ok = asyncio.run(
            run_ai_orchestration(
                db_session,
                account,
                conv,
                "turn-loop-1",
                use_tool_runtime=True,
            )
        )

    assert ok is False
    # max_tool_turns increased to 8
    assert call_count["n"] == 8
    # Second identical failure must have injected stop_retrying: True
    assert any('"stop_retrying": true' in str(p) for p in seen_tool_payloads)

    fail_ev = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "ai_orchestration_failed",
        )
        .first()
    )
    assert fail_ev is not None
    assert fail_ev.meta["turn_count"] == 8
    assert len(fail_ev.meta["executed_tools"]) == 8
    assert set(fail_ev.meta["executed_tools"][0].keys()) == {"name", "success", "status"}
    assert fail_ev.meta["executed_tools"][0]["name"] == "check_availability"
    assert fail_ev.meta["executed_tools"][0]["success"] is False


# ---------------------------------------------------------------------------
# Soak Fix 2: Wire ai_orchestration_failed Into Closed-Loop Incident Trigger
# ---------------------------------------------------------------------------


def test_soak_fix2_ai_orchestration_failed_triggers_closed_loop_incident_but_handoff_does_not(
    db_session,
):
    from app.models.simulation import SimulationRepairIncident
    from app.models.sms_outbox import SmsConversationEvent
    from app.services.simulation.lifecycle_runner import run_single_simulation_tick

    tenant, provider, _service, account, session = _make_sandbox_fixture(db_session)
    session.autonomous_closed_loop = True
    session.closed_loop_max_minutes = 60
    session.closed_loop_max_cycles = 5
    session.closed_loop_started_at = datetime.now(timezone.utc)
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570103",
    )
    db_session.add(conv)
    db_session.commit()

    # 1. Legitimate ai_handoff_required must NOT trigger a closed-loop incident
    def _emit_handoff(db, **kwargs):
        db.add(
            SmsConversationEvent(
                tenant_id=tenant.id,
                conversation_id=conv.id,
                type="ai_handoff_required",
                meta={"reason": "customer_requested_staff"},
            )
        )
        db.commit()

    outbound_called = {"n": 0}

    def _spy_outbound(*args, **kwargs):
        outbound_called["n"] += 1

    with (
        patch("app.services.simulation.lifecycle_runner._spawn_actor_if_due", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_ai_jobs", side_effect=_emit_handoff),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_outbound_jobs", side_effect=_spy_outbound),
        patch("app.services.simulation.lifecycle_runner.process_due_booking_reminders", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_arrival_lifecycle_tick", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_repeated_arrival_alerts", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_appointment_workflow_tick", return_value=None),
        patch("app.services.simulation.lifecycle_runner._progress_actors", return_value=False),
        patch("app.services.simulation.checkpoint_service.maybe_create_auto_checkpoint", return_value=None),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    assert outbound_called["n"] == 1
    assert db_session.query(SimulationRepairIncident).filter_by(tenant_id=tenant.id).count() == 0
    assert session.status == "running"

    # 2. Newly created ai_orchestration_failed MUST create incident, pause session, and skip remaining stages
    def _emit_orch_fail(db, **kwargs):
        db.add(
            SmsConversationEvent(
                tenant_id=tenant.id,
                conversation_id=conv.id,
                type="ai_orchestration_failed",
                meta={"reason": "openai_completion_failed"},
            )
        )
        db.commit()

    with (
        patch("app.services.simulation.lifecycle_runner._spawn_actor_if_due", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_ai_jobs", side_effect=_emit_orch_fail),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_outbound_jobs", side_effect=_spy_outbound),
        patch("app.services.simulation.lifecycle_runner.process_due_booking_reminders", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_arrival_lifecycle_tick", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_repeated_arrival_alerts", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_appointment_workflow_tick", return_value=None),
        patch("app.services.simulation.lifecycle_runner._progress_actors", return_value=False),
        patch("app.services.simulation.checkpoint_service.maybe_create_auto_checkpoint", return_value=None),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    assert outbound_called["n"] == 1  # skipped remaining stages
    db_session.refresh(session)
    assert session.status == "paused"
    inc = db_session.query(SimulationRepairIncident).filter_by(tenant_id=tenant.id).first()
    assert inc is not None
    assert inc.stage == "sms_ai_jobs"
    assert "ai_orchestration_failed (openai_completion_failed)" in (inc.error_summary or "")


# ---------------------------------------------------------------------------
# Soak Fix 3: Stop False unbound_assistant_arrival on Running-Late / In-Transit
# ---------------------------------------------------------------------------


def test_soak_fix3_signal_customer_arrival_blocks_in_transit_but_allows_physical_presence(
    db_session,
):
    from app.services.assistant.tools import signal_customer_arrival_tool

    tenant, provider, service, account, _session = _make_sandbox_fixture(db_session)
    client_row = Client(
        tenant_id=tenant.id,
        name="Late Arrival Client",
        phone="+61491570104",
        email="late-arrival@example.com",
    )
    db_session.add(client_row)
    db_session.flush()
    now_utc = datetime.now(timezone.utc)
    db_session.add(
        Booking(
            tenant_id=tenant.id,
            client_id=client_row.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=now_utc + timedelta(minutes=10),
            end_time=now_utc + timedelta(minutes=70),
            status=BookingStatus.CONFIRMED,
        )
    )
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        client_id=client_row.id,
        customer_address="+61491570104",
    )
    db_session.add(conv)
    db_session.commit()

    # Running late / stuck in traffic -> not_arrived (must NOT return needs_review)
    for msg in (
        "Sorry I'm running late, stuck in traffic!",
        "On my way, be there in 10 mins",
        "ETA 15 minutes late due to traffic",
    ):
        ctx = RuntimeContext(
            tenant_id=tenant.id,
            provider_id=provider.id,
            channel_type="sms",
            channel_account_id=account.id,
            conversation_id=conv.id,
        )
        ctx.add_turn(role="user", content=msg, source="client")
        res = signal_customer_arrival_tool(ctx, db=db_session)
        assert res["success"] is False
        assert res["status"] == "not_arrived"

    # Physical presence -> still returns needs_review
    ctx_arrived = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=account.id,
        conversation_id=conv.id,
    )
    ctx_arrived.add_turn(role="user", content="Traffic was awful but I'm here outside now!", source="client")
    res_arrived = signal_customer_arrival_tool(ctx_arrived, db=db_session)
    assert res_arrived["success"] is False
    assert res_arrived["status"] == "needs_review"


# ---------------------------------------------------------------------------
# Soak Fix 4: Tighten _requires_verified_dynamic_data Against False Positives
# ---------------------------------------------------------------------------


def test_soak_fix4_requires_verified_dynamic_data_intent_accuracy():
    from app.services.sms.ai_orchestrator import _requires_verified_dynamic_data

    # True positives (live schedule / booking mutations)
    for msg in (
        "Are you available tomorrow at 3pm?",
        "Are you free at 4pm today?",
        "What times do you have open today?",
        "Do you have any open slots tomorrow?",
        "Can I book an appointment tomorrow?",
        "Please cancel my booking",
        "I need to reschedule my appointment",
        "Can we move my booking to Friday?",
        "I need to cancel today",
    ):
        assert _requires_verified_dynamic_data(msg) is True, f"Expected True for: {msg}"

    # False-positive regressions that MUST be False
    for msg in (
        "What options available do you have?",
        "What services are available?",
        "What themes are available?",
        "What is your typical availability?",
        "I really appreciate your availability!",
        "Can you work with me on that price for the 11:00 PM slot?",
        "Is my privacy guaranteed for the 4:30 PM slot?",
        "What is your cancellation policy?",
        "What's your cancel policy?",
        "What if I need to cancel?",
        "What is your policy on cancel?",
        "Do you offer herbal tea?",
    ):
        assert _requires_verified_dynamic_data(msg) is False, f"Expected False for: {msg}"


# ---------------------------------------------------------------------------
# Soak Fix 5: Greeting Name Resolution & Worker Stdout Logging
# ---------------------------------------------------------------------------


def test_soak_fix5_worker_logging_configures_stdout_and_logs_startup(capsys):
    import logging
    from app import worker

    worker.setup_worker_logging()
    root = logging.getLogger()
    assert root.level == logging.INFO
    assert len(root.handlers) == 1

    async def _noop_worker(stop_event):
        return None

    with patch.dict(
        "app.worker.__dict__",
        {"start_sms_outbox_worker": _noop_worker},
    ):
        asyncio.run(worker.run("sms"))

    captured = capsys.readouterr().out
    assert "worker_started role=sms" in captured


# ---------------------------------------------------------------------------
# Harness Polish Fix 2: Nearby Suggested Slots on propose_booking Conflict
# ---------------------------------------------------------------------------


def test_polish_fix2_propose_booking_conflict_returns_nearby_suggested_slots(db_session):
    from app.services.assistant.tools import propose_booking_tool

    tenant, provider, service, account, _session = _make_sandbox_fixture(
        db_session, tz="Australia/Sydney"
    )
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570201",
    )
    db_session.add(conv)
    db_session.commit()

    # Virtual now: 2026-12-28 00:00 UTC (11:00 AM AEDT)
    vnow = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)
    open_slots = [
        {
            "start": datetime(2026, 12, 28, 1, 0, tzinfo=timezone.utc),   # 12:00 PM AEDT
            "end": datetime(2026, 12, 28, 2, 0, tzinfo=timezone.utc),
        },
        {
            "start": datetime(2026, 12, 28, 3, 0, tzinfo=timezone.utc),   # 2:00 PM AEDT
            "end": datetime(2026, 12, 28, 4, 0, tzinfo=timezone.utc),
        },
    ]

    # Case A: propose_sms_booking returns unavailable slot conflict
    ctx_a = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=account.id,
        conversation_id=conv.id,
    )
    ctx_a.set_flag("turn_ref", "turn-conflict-a")

    with (
        virtual_clock_context(vnow, tenant.id),
        patch(
            "app.services.booking.conversational_booking_service.propose_sms_booking",
            return_value={
                "success": False,
                "status": "unavailable",
                "error": "The requested time slot overlaps an existing booking.",
            },
        ),
        patch(
            "app.services.booking.availability_service.get_available_slots",
            return_value=open_slots,
        ),
    ):
        res_a = propose_booking_tool(
            ctx_a,
            service_id=service.id,
            start_time="2026-12-28T13:30:00+11:00",
            service_mode="in_call",
            db=db_session,
        )

    assert res_a["success"] is False
    assert res_a["status"] == "unavailable"
    assert "suggested_slots" in res_a and len(res_a["suggested_slots"]) >= 2
    # Nearest to 13:30 AEDT is 14:00 AEDT (2026-12-28T14:00:00+11:00)
    assert res_a["suggested_slots"][0]["start_time"].endswith("+11:00")
    assert "14:00:00+11:00" in res_a["suggested_slots"][0]["start_time"]
    assert res_a["guidance"] == (
        "That time is no longer available. Do not retry the same time; "
        "offer one of suggested_slots to the customer."
    )

    # Case B: autopilot confirm_sms_booking_proposal returns status="conflict"
    ctx_b = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=account.id,
        conversation_id=conv.id,
    )
    ctx_b.set_flag("turn_ref", "turn-conflict-b")
    ctx_b.set_flag("auto_confirm_in_autopilot", True)
    ctx_b.add_tool_execution(
        tool_name="check_exact_time",
        arguments={"service_id": str(service.id), "start_time": "2026-12-28T13:30:00+11:00"},
        result={"available": True},
        success=True,
    )

    with (
        virtual_clock_context(vnow, tenant.id),
        patch(
            "app.services.booking.conversational_booking_service.propose_sms_booking",
            return_value={"success": True, "proposal_id": 77, "status": "awaiting_confirmation"},
        ),
        patch(
            "app.services.booking.conversational_booking_service.confirm_sms_booking_proposal",
            return_value={
                "success": False,
                "status": "conflict",
                "error": "The requested time slot overlaps an existing booking.",
            },
        ),
        patch(
            "app.services.booking.availability_service.get_available_slots",
            return_value=open_slots,
        ),
    ):
        res_b = propose_booking_tool(
            ctx_b,
            service_id=service.id,
            start_time="2026-12-28T13:30:00+11:00",
            service_mode="in_call",
            db=db_session,
        )

    assert res_b["success"] is False
    assert res_b["status"] == "conflict"
    assert "suggested_slots" in res_b and len(res_b["suggested_slots"]) >= 2
    assert res_b["guidance"] == (
        "That time is no longer available. Do not retry the same time; "
        "offer one of suggested_slots to the customer."
    )


# ---------------------------------------------------------------------------
# Harness Polish Fix 3: Future Sign-Off Arrival Guard & Pre-Arrival Persona Constraint
# ---------------------------------------------------------------------------


def test_polish_fix3_future_signoff_phrases_blocked_in_arrival_tunnel_and_tool(db_session):
    from app.services.assistant.tools import signal_customer_arrival_tool
    from app.services.sms.arrival_service import (
        handle_inbound_sms_arrival_tunnel,
        is_future_signoff_non_arrival_phrase,
    )

    tenant, provider, service, account, _session = _make_sandbox_fixture(db_session)
    client_row = Client(
        tenant_id=tenant.id,
        name="Present Arrival Client",
        phone="+61491570203",
        email="present-arrival@example.com",
    )
    db_session.add(client_row)
    db_session.flush()
    now_utc = datetime.now(timezone.utc)
    db_session.add(
        Booking(
            tenant_id=tenant.id,
            client_id=client_row.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=now_utc + timedelta(minutes=10),
            end_time=now_utc + timedelta(minutes=70),
            status=BookingStatus.CONFIRMED,
        )
    )
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570202",
        state="auto-reply",
    )
    conv_booked = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        client_id=client_row.id,
        customer_address="+61491570203",
        state="auto-reply",
    )
    db_session.add_all([conv, conv_booked])
    db_session.commit()

    future_signoffs = (
        "Thanks, I'll be there!",
        "I will be there at 3pm",
        "Be there as soon as I can",
        "I'll let you know when I'm outside",
        "I'll text you when I'm outside",
        "I\u2019ll let you know when I\u2019m outside",
        "Let you know when I'm here",
        "Let you know when I arrive",
        "Awesome, see you soon!",
    )
    for phrase in future_signoffs:
        assert is_future_signoff_non_arrival_phrase(phrase) is True, f"Expected True for: {phrase}"

        tunnel_res = handle_inbound_sms_arrival_tunnel(
            db_session,
            conversation=conv,
            inbound_body=phrase,
        )
        assert tunnel_res is None, f"Tunnel must ignore future sign-off: {phrase}"
        db_session.refresh(conv)
        assert conv.state == "auto-reply"

        ctx = RuntimeContext(
            tenant_id=tenant.id,
            provider_id=provider.id,
            channel_type="sms",
            channel_account_id=account.id,
            conversation_id=conv.id,
        )
        ctx.add_turn(role="user", content=phrase, source="client")
        tool_res = signal_customer_arrival_tool(ctx, db=db_session)
        assert tool_res["success"] is False
        assert tool_res["status"] == "not_arrived", f"Tool must return not_arrived for: {phrase}"

    # Genuine present-tense arrivals MUST still trigger normally
    present_arrivals = (
        "I'm outside",
        "I'm here",
        "At the door",
        "In the lobby",
        "Just arrived",
    )
    for phrase in present_arrivals:
        assert is_future_signoff_non_arrival_phrase(phrase) is False, f"Expected False for: {phrase}"
        ctx = RuntimeContext(
            tenant_id=tenant.id,
            provider_id=provider.id,
            channel_type="sms",
            channel_account_id=account.id,
            conversation_id=conv_booked.id,
        )
        ctx.add_turn(role="user", content=phrase, source="client")
        tool_res = signal_customer_arrival_tool(ctx, db=db_session)
        assert tool_res["success"] is False
        assert tool_res["status"] == "needs_review", f"Tool must allow arrival for: {phrase}"

    # Tunnel still activates on present-tense "I'm outside"
    present_tunnel_res = handle_inbound_sms_arrival_tunnel(
        db_session,
        conversation=conv,
        inbound_body="I'm outside",
    )
    assert present_tunnel_res is not None


def test_polish_fix3_pre_arrival_timing_constraint_in_scenario_and_persona_prompt():
    from app.services.simulation.lifecycle_runner import (
        PRE_ARRIVAL_TIMING_CONSTRAINT,
        _scenario_for_behavior,
    )
    from app.services.sms.bootcamp_service import generate_bootcamp_persona_reply

    # Hours away -> post-booking wrap-up with strict timing constraint (NOT running-late)
    scen_far = _scenario_for_behavior("late", intent="late_reply", minutes_until_booking=180.0)
    assert scen_far["id"] == "sim_post_booking_pre_arrival"
    assert scen_far["timing_constraint"] == PRE_ARRIVAL_TIMING_CONSTRAINT
    assert "5 minutes away" in scen_far["timing_constraint"]
    assert "outside" in scen_far["timing_constraint"]

    # Within arrival window -> normal running-late objective
    scen_near = _scenario_for_behavior("late", intent="late_reply", minutes_until_booking=10.0)
    assert scen_near["id"] == "sim_running_late"

    # Persona prompt includes Strict Timing Constraint when present
    captured_messages = {}

    class _FakeCompletions:
        def create(self, **kwargs):
            captured_messages["messages"] = kwargs["messages"]
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="Thanks, see you then!"))]
            )

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_FakeCompletions())

    with (
        patch("app.services.sms.bootcamp_service._is_openai_available", return_value=True),
        patch("openai.OpenAI", _FakeOpenAI),
    ):
        reply = generate_bootcamp_persona_reply(
            persona={"id": "p1", "name": "Sam", "prompt": "Polite client."},
            history=[{"role": "tori", "text": "Your booking is confirmed for 3pm!"}],
            seed=None,
            scenario=scen_far,
            db=None,
            service_names=["60 Min Massage"],
        )

    assert reply == "Thanks, see you then!"
    system_msg = captured_messages["messages"][0]["content"]
    assert "Strict Timing Constraint:" in system_msg
    assert "5 minutes away" in system_msg


# ---------------------------------------------------------------------------
# Tool Loop & Watcher Speed Fixes: Root-Cause Parsing/Mode/Too-Soon + Per-Tool Stop-Retry
# ---------------------------------------------------------------------------


def test_check_exact_time_and_propose_booking_normalize_datetime_and_service_mode(db_session):
    from app.models.operational_settings import TenantOperationalSettings
    from app.services.assistant.tools import check_exact_time_tool, propose_booking_tool

    tenant, provider, service, account, _session = _make_sandbox_fixture(
        db_session, tz="Australia/Hobart"
    )
    db_session.add(
        ProviderWorkDay(
            tenant_id=tenant.id,
            provider_id=provider.id,
            weekday=0,
            start_time="09:00",
            end_time="22:00",
            is_working=True,
        )
    )
    db_session.add(
        TenantOperationalSettings(
            tenant_id=tenant.id,
            min_booking_notice_minutes=15,
        )
    )
    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61491570399",
        state="auto-reply",
    )
    db_session.add(conv)
    db_session.commit()

    # 2026-12-28 09:00 AEDT = 2026-12-27 22:00 UTC
    vnow = datetime(2026, 12, 27, 22, 0, tzinfo=timezone.utc)
    ctx = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=account.id,
        conversation_id=conv.id,
    )
    ctx.set_flag("turn_ref", "turn-parse-1")

    with virtual_clock_context(vnow, tenant.id):
        # 1. Single-digit hour + 'incall' alias succeeds instead of error-looping
        res_single = check_exact_time_tool(
            ctx,
            service_id=str(service.id),
            start_time="2026-12-28T9:30:00+11:00",
            service_mode="incall",
            db=db_session,
        )
        assert res_single["success"] is True
        assert res_single["available"] is True

        # 2. Unambiguous YYYY-MM-DD 12-hour format succeeds
        res_12h = check_exact_time_tool(
            ctx,
            service_id=str(service.id),
            start_time="2026-12-28 2:00 PM",
            service_mode="in-call",
            db=db_session,
        )
        assert res_12h["success"] is True
        assert res_12h["available"] is True

        # 3. Date-less string still fails closed with explicit status
        res_bad = check_exact_time_tool(
            ctx,
            service_id=str(service.id),
            start_time="2:00 PM",
            service_mode="in_call",
            db=db_session,
        )
        assert res_bad["success"] is False
        assert res_bad["status"] == "invalid_start_time"

        # 4. propose_booking with min_notice violation returns status='too_soon' + suggested_slots + guidance
        res_soon = propose_booking_tool(
            ctx,
            service_id=service.id,
            start_time="2026-12-28T09:05:00+11:00",
            service_mode="incall",
            db=db_session,
        )
        assert res_soon["success"] is False
        assert res_soon["status"] == "too_soon"
        assert len(res_soon.get("suggested_slots") or []) >= 1
        assert "too soon" in str(res_soon.get("guidance") or "").lower()

        # 5. propose_booking with single-digit hour and 'incall' alias succeeds cleanly
        res_ok = propose_booking_tool(
            ctx,
            service_id=service.id,
            start_time="2026-12-28 9:30 AM",
            service_mode="incall",
            db=db_session,
        )
        assert res_ok["success"] is True
        assert res_ok["status"] == "awaiting_confirmation"


def test_runtime_per_tool_failure_limit_injects_stop_retrying_and_error_hints(db_session):
    import json as _json

    tenant, provider, service, _account, _session = _make_sandbox_fixture(
        db_session, tz="Australia/Hobart"
    )
    ctx = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
    )

    captured_tool_payloads = []
    turn_idx = {"n": 0}

    class _FakeCompletions:
        def create(self, **kwargs):
            for msg in kwargs["messages"]:
                if msg.get("role") == "tool":
                    captured_tool_payloads.append(_json.loads(msg["content"]))
            idx = turn_idx["n"]
            turn_idx["n"] += 1
            if idx == 0:
                # 1st failure of check_exact_time with bad format A
                tc = SimpleNamespace(
                    id="call_1",
                    function=SimpleNamespace(
                        name="check_exact_time",
                        arguments=_json.dumps({"service_id": str(service.id), "start_time": "2pm"}),
                    ),
                )
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))]
                )
            if idx == 1:
                # 2nd failure of check_exact_time with DIFFERENT bad format B
                tc = SimpleNamespace(
                    id="call_2",
                    function=SimpleNamespace(
                        name="check_exact_time",
                        arguments=_json.dumps({"service_id": str(service.id), "start_time": "3pm"}),
                    ),
                )
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tc]))]
                )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="What date works best for you?", tool_calls=None))]
            )

    class _FakeOpenAI:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=_FakeCompletions())

    with (
        patch("app.services.assistant.runtime_service.is_openai_available", return_value=True),
        patch("openai.OpenAI", _FakeOpenAI),
    ):
        result = AssistantRuntimeService.execute_turn(
            db=db_session,
            runtime_context=ctx,
            user_message="Can I book at 2pm?",
            is_simulation=False,
        )

    assert result.reply_text == "What date works best for you?"
    assert len(result.executed_tools) == 2
    for entry in result.executed_tools:
        assert entry["status"] == "error"
        assert entry["error_code"] == "invalid_start_time"
        assert "ISO-8601" in entry["error_hint"]

    # The 2nd tool payload sent to the LLM must include stop_retrying=True even though args differed
    last_payload = captured_tool_payloads[-1]
    assert last_payload.get("stop_retrying") is True
    assert "Stop retrying it and reply directly to the customer" in str(
        last_payload.get("retry_guidance") or ""
    )
