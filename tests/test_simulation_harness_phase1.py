"""Phase 1 tests for the Lifecycle Simulation Harness.

Covers all 5 Plan Auditor Blockers:
1. Atomic conditional DB tick lease (`acquire_simulation_lease` / `release_simulation_lease`)
   and 409 conflict enforcement on `/step` and `/reset`.
2. Production worker sandbox isolation (`exclude_sandbox=True`) across AI, outbox,
   reminders, and repeated arrival alerts.
3. Strict FK-ordered sandbox reset (`reset_sandbox_tenant`) under SQLite
   `PRAGMA foreign_keys=ON`, clearing mutable tables and `FakeTransportAdapter.sent_messages`
   while preserving static cloned fixtures.
4. Sandbox cloning (`clone_tenant_to_sandbox`) including `CuratedMemory.embedding`,
   simulator `SmsAccount`, `PlatformEntitlementGrant` (`sms.enabled=true` &
   `sms.monthly_outbound_messages=1000000`), and exclusion of live clients/bookings.
5. Full 7-endpoint Admin API (`/state`, `/start`, `/pause`, `/stop`, `/step`,
   `/config`, `/reset`), virtual clock isolation, <=5m step slicing, and
   fail-closed error surfacing in `simulation_events`.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, time as dt_time, timedelta, timezone
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.api.deps import get_current_admin, get_current_tenant
from app.core.clock import (
    bind_request_sandbox_clock,
    clear_sandbox_clock_cache,
    reset_request_sandbox_clock,
    tenant_now,
    virtual_clock_context,
)
from app.core.state_machine import BookingStatus
from app.main import app as fastapi_app
from app.models import (
    AddOn,
    Booking,
    BookingEvent,
    BookingSlotAllocation,
    Category,
    Client,
    CuratedMemory,
    Location,
    MessageStyleExample,
    NotificationLog,
    NotificationTemplate,
    OutboxEvent,
    PlatformEntitlementGrant,
    Provider,
    ProviderWorkDay,
    ReminderRule,
    Service,
    ServiceAddOn,
    ServiceProvider,
    SimulationActor,
    SimulationEvent,
    SimulationSession,
    SmsAccount,
    SmsAiJob,
    SmsArrivalMessage,
    SmsArrivalSession,
    SmsBookingProposal,
    SmsConversation,
    SmsConversationEvent,
    SmsDeliveryReceipt,
    SmsInboundReceipt,
    SmsKnowledgeEntry,
    SmsMessage,
    SmsOutboundJob,
    SmsPromptProfile,
    Tenant,
    TenantOperationalSettings,
    User,
)
from app.services.simulation.lifecycle_runner import (
    acquire_simulation_lease,
    release_simulation_lease,
    step_simulation,
)
from app.services.simulation.sandbox_cloner import clone_tenant_to_sandbox
from app.services.simulation.sandbox_reset import (
    SandboxResetConflictError,
    reset_sandbox_tenant,
)
from app.services.sms.ai_orchestrator import process_pending_sms_ai_jobs
from app.services.sms.arrival_service import process_repeated_arrival_alerts
from app.services.sms.booking_notification_service import process_due_booking_reminders
from app.services.sms.outbox_worker import process_pending_sms_outbound_jobs
from app.services.sms.transports.fake import FakeTransportAdapter


def _seed_source_tenant(db) -> Tenant:
    tenant = Tenant(
        name="Tori Live",
        subdomain="tori-live-test",
        timezone="Australia/Sydney",
        chatwoot_account_id=999,
        is_sandbox=False,
    )
    db.add(tenant)
    db.flush()

    ops = TenantOperationalSettings(tenant_id=tenant.id, global_ai_enabled=True)
    db.add(ops)

    loc = Location(tenant_id=tenant.id, name="Sydney Studio", address="123 George St")
    db.add(loc)
    db.flush()

    cat = Category(tenant_id=tenant.id, name="Massage")
    db.add(cat)

    prov = Provider(
        tenant_id=tenant.id,
        name="Tori",
        email="tori@example.com",
        chatwoot_inbox_id=555,
    )
    db.add(prov)
    db.flush()

    wd = ProviderWorkDay(
        tenant_id=tenant.id,
        provider_id=prov.id,
        location_id=loc.id,
        weekday=0,
        start_time="09:00",
        end_time="17:00",
        is_working=True,
    )
    db.add(wd)

    svc = Service(
        tenant_id=tenant.id,
        name="Relaxation 60m",
        duration=60,
        price=150.0,
        active=True,
    )
    db.add(svc)
    db.flush()

    db.add(ServiceProvider(tenant_id=tenant.id, service_id=svc.id, provider_id=prov.id))

    addon = AddOn(tenant_id=tenant.id, name="Hot Stones", price=30.0, duration=15)
    db.add(addon)
    db.flush()
    db.add(ServiceAddOn(tenant_id=tenant.id, service_id=svc.id, add_on_id=addon.id))

    acc = SmsAccount(
        public_id="live-acc-1",
        tenant_id=tenant.id,
        provider_id=prov.id,
        transport_type="android_gateway",
        display_name="Live SMS",
        sender_address="+61400000111",
        credentials={"api_key": "secret-live-key"},
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
    )
    db.add(acc)
    db.flush()

    db.add(
        SmsPromptProfile(
            tenant_id=tenant.id,
            provider_id=prov.id,
            sms_account_id=acc.id,
            name="Default",
            system_prompt="Be warm and concise.",
            is_active=True,
        )
    )
    db.add(
        CuratedMemory(
            tenant_id=tenant.id,
            provider_id=prov.id,
            category="pricing",
            user_query="What are your rates?",
            ideal_response="60 mins is $150.",
            embedding=[0.1, 0.2, 0.3],
            confidence_score=0.95,
            status="active",
        )
    )
    db.add(
        SmsKnowledgeEntry(
            tenant_id=tenant.id,
            provider_id=prov.id,
            sms_account_id=acc.id,
            category="parking",
            text="Street parking available outside.",
            status="approved",
        )
    )
    db.add(
        MessageStyleExample(
            tenant_id=tenant.id,
            provider_id=prov.id,
            intent="greeting",
            client_message="Hi!",
            assistant_reply="Hey there! How can I help?",
            is_approved=True,
            is_active=True,
        )
    )
    tmpl = NotificationTemplate(
        tenant_id=tenant.id,
        code="booking_reminder",
        name="Reminder",
        channel="sms",
        body="See you soon!",
        active=True,
    )
    db.add(tmpl)
    db.flush()
    db.add(
        ReminderRule(
            tenant_id=tenant.id,
            name="2h before",
            event_type="booking_reminder",
            channel="sms",
            audience="client",
            timing="before",
            offset_minutes=120,
            template_id=tmpl.id,
            active=True,
        )
    )

    admin_user = User(
        tenant_id=tenant.id,
        login="tori_owner",
        password_hash="$2b$12$dummyhash",
        role="owner",
        email="owner@tori.example",
        is_active=True,
    )
    db.add(admin_user)

    # Live client + booking that MUST NEVER be cloned into sandbox
    live_client = Client(
        tenant_id=tenant.id,
        name="Real Customer",
        email="real@example.com",
        phone="+61412345678",
    )
    db.add(live_client)
    db.flush()
    db.add(
        Booking(
            tenant_id=tenant.id,
            client_id=live_client.id,
            provider_id=prov.id,
            service_id=svc.id,
            start_time=datetime(2026, 5, 1, 10, 0, tzinfo=timezone.utc),
            end_time=datetime(2026, 5, 1, 11, 0, tzinfo=timezone.utc),
            status=BookingStatus.CONFIRMED,
        )
    )
    db.commit()
    db.refresh(tenant)
    return tenant


def test_virtual_clock_isolation_and_request_binding(db_session):
    clear_sandbox_clock_cache()
    source = _seed_source_tenant(db_session)
    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain="tori-sim-clock",
    )
    fixed_vnow = datetime(2030, 1, 15, 22, 0, tzinfo=timezone.utc)
    sess = db_session.query(SimulationSession).filter_by(tenant_id=sandbox.id).first()
    sess.virtual_now = fixed_vnow
    db_session.commit()

    # ContextVar isolation: sandbox sees fixed_vnow, live tenant sees real wall UTC
    with virtual_clock_context(fixed_vnow, sandbox.id):
        assert tenant_now(sandbox.id, db_session) == fixed_vnow
        live_ts = tenant_now(source.id, db_session)
        assert abs((datetime.now(timezone.utc) - live_ts).total_seconds()) < 5

    # Request binding & teardown reset
    bound = bind_request_sandbox_clock(db_session, sandbox.id)
    assert bound == fixed_vnow
    assert tenant_now(sandbox.id) == fixed_vnow
    reset_request_sandbox_clock()
    clear_sandbox_clock_cache()
    live_after = tenant_now(source.id, db_session)
    assert abs((datetime.now(timezone.utc) - live_after).total_seconds()) < 5


def test_clone_tenant_to_sandbox_fixtures_entitlements_and_isolation(db_session):
    source = _seed_source_tenant(db_session)
    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain="tori-sim-clone",
        target_name="Tori Sim",
    )
    assert sandbox.is_sandbox is True
    assert sandbox.chatwoot_account_id is None

    # Static fixtures cloned (including CuratedMemory.embedding!)
    assert db_session.query(Provider).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(ProviderWorkDay).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(Service).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(AddOn).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(SmsPromptProfile).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(SmsKnowledgeEntry).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(MessageStyleExample).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(NotificationTemplate).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(ReminderRule).filter_by(tenant_id=sandbox.id).count() == 1

    cloned_mem = db_session.query(CuratedMemory).filter_by(tenant_id=sandbox.id).first()
    assert cloned_mem is not None
    assert cloned_mem.embedding == [0.1, 0.2, 0.3]

    # Simulator SMS account with zero carrier credentials
    sim_acc = db_session.query(SmsAccount).filter_by(tenant_id=sandbox.id).first()
    assert sim_acc is not None
    assert sim_acc.transport_type == "simulator"
    assert sim_acc.is_enabled is True
    assert sim_acc.ai_enabled is True
    assert sim_acc.ai_mode == "autopilot"
    assert not sim_acc.credentials

    # Blocker 4: PlatformEntitlementGrant seeded for sms.enabled & sms.monthly_outbound_messages
    grants = {
        g.entitlement_key: (g.value_type, g.granted_value)
        for g in db_session.query(PlatformEntitlementGrant).filter_by(tenant_id=sandbox.id).all()
    }
    assert grants["sms.enabled"] == ("boolean", "true")
    assert grants["sms.monthly_outbound_messages"] == ("numeric", "1000000")

    # Initial SimulationSession exists
    sess = db_session.query(SimulationSession).filter_by(tenant_id=sandbox.id).first()
    assert sess is not None
    assert sess.status == "stopped"

    # ZERO live clients or bookings copied
    assert db_session.query(Client).filter_by(tenant_id=sandbox.id).count() == 0
    assert db_session.query(Booking).filter_by(tenant_id=sandbox.id).count() == 0

    # Refuses to overwrite non-sandbox tenant
    with pytest.raises(ValueError):
        clone_tenant_to_sandbox(
            db_session,
            source_subdomain=source.subdomain,
            target_subdomain=source.subdomain,
        )


def test_atomic_tick_lease_and_conflict_guard(db_session):
    source = _seed_source_tenant(db_session)
    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain="tori-sim-lease",
    )
    sess = db_session.query(SimulationSession).filter_by(tenant_id=sandbox.id).first()

    tok1 = acquire_simulation_lease(db_session, sess.id, lease_seconds=60)
    assert tok1 is not None
    # Second concurrent acquire must fail
    tok2 = acquire_simulation_lease(db_session, sess.id, lease_seconds=60)
    assert tok2 is None

    # Reset while lease active must raise SandboxResetConflictError
    with pytest.raises(SandboxResetConflictError):
        reset_sandbox_tenant(db_session, sandbox.id)

    # Wrong token does not release
    release_simulation_lease(db_session, sess.id, "wrong-token")
    assert acquire_simulation_lease(db_session, sess.id, lease_seconds=60) is None

    # Correct token releases
    release_simulation_lease(db_session, sess.id, tok1)
    tok3 = acquire_simulation_lease(db_session, sess.id, lease_seconds=60)
    assert tok3 is not None
    release_simulation_lease(db_session, sess.id, tok3)


def test_fk_safe_sandbox_reset_preserves_static_fixtures(db_session):
    db_session.execute(text("PRAGMA foreign_keys=ON"))
    source = _seed_source_tenant(db_session)
    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain="tori-sim-reset",
    )
    sess = db_session.query(SimulationSession).filter_by(tenant_id=sandbox.id).first()
    prov = db_session.query(Provider).filter_by(tenant_id=sandbox.id).first()
    svc = db_session.query(Service).filter_by(tenant_id=sandbox.id).first()
    acc = db_session.query(SmsAccount).filter_by(tenant_id=sandbox.id).first()

    # Populate mutable child tables across all lifecycle layers
    client = Client(
        tenant_id=sandbox.id,
        name="Synthetic Carl",
        email="carl@example.test",
        phone="+61491570001",
    )
    db_session.add(client)
    db_session.flush()

    now = datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc)
    booking = Booking(
        tenant_id=sandbox.id,
        client_id=client.id,
        provider_id=prov.id,
        service_id=svc.id,
        start_time=now + timedelta(hours=1),
        end_time=now + timedelta(hours=2),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(booking)
    db_session.flush()

    db_session.add(BookingEvent(booking_id=booking.id, type="created", data="{}"))
    db_session.add(
        BookingSlotAllocation(
            tenant_id=sandbox.id,
            booking_id=booking.id,
            provider_id=prov.id,
            slot_start=now + timedelta(hours=1),
        )
    )
    outbox_ev = OutboxEvent(tenant_id=sandbox.id, type="booking.created", payload="{}")
    db_session.add(outbox_ev)
    db_session.flush()
    db_session.add(
        NotificationLog(
            outbox_event_id=outbox_ev.id,
            booking_id=booking.id,
            client_id=client.id,
            channel="sms",
            recipient="+61491570001",
            body="Reminder",
            status="sent",
        )
    )

    conv = SmsConversation(
        tenant_id=sandbox.id,
        provider_id=prov.id,
        sms_account_id=acc.id,
        client_id=client.id,
        customer_address="+61491570001",
    )
    db_session.add(conv)
    db_session.flush()

    msg1 = SmsMessage(
        tenant_id=sandbox.id,
        provider_id=prov.id,
        sms_account_id=acc.id,
        conversation_id=conv.id,
        direction="inbound",
        author_type="customer",
        body="Hi",
    )
    db_session.add(msg1)
    db_session.flush()
    msg2 = SmsMessage(
        tenant_id=sandbox.id,
        provider_id=prov.id,
        sms_account_id=acc.id,
        conversation_id=conv.id,
        direction="outbound",
        author_type="ai",
        body="Hello!",
        parent_message_id=msg1.id,
    )
    db_session.add(msg2)
    db_session.flush()

    db_session.add(
        SmsInboundReceipt(sms_account_id=acc.id, event_key="ev-1", raw_payload="{}")
    )
    db_session.add(
        SmsDeliveryReceipt(message_id=msg2.id, status="delivered", raw_payload="{}")
    )
    db_session.add(
        SmsConversationEvent(tenant_id=sandbox.id, conversation_id=conv.id, type="test", meta={})
    )
    db_session.add(
        SmsAiJob(
            tenant_id=sandbox.id,
            conversation_id=conv.id,
            source_message_id=msg1.id,
            customer_turn_ref="t1",
            status="PENDING",
        )
    )
    db_session.add(
        SmsOutboundJob(
            tenant_id=sandbox.id,
            sms_account_id=acc.id,
            message_id=msg2.id,
            status="PENDING",
        )
    )
    db_session.add(
        SmsBookingProposal(
            tenant_id=sandbox.id,
            provider_id=prov.id,
            sms_account_id=acc.id,
            conversation_id=conv.id,
            client_id=client.id,
            service_id=svc.id,
            start_time=now + timedelta(hours=1),
            end_time=now + timedelta(hours=2),
            expires_at=now + timedelta(minutes=30),
            created_turn_ref="t1",
            status="awaiting_confirmation",
            booking_id=booking.id,
        )
    )

    arr = SmsArrivalSession(
        booking_id=booking.id,
        conversation_id=conv.id,
        token="hashed-token-reset-test",
        status="pending",
    )
    db_session.add(arr)
    db_session.flush()
    db_session.add(
        SmsArrivalMessage(
            arrival_session_id=arr.id,
            tenant_id=sandbox.id,
            sender_type="customer",
            body="Here!",
        )
    )

    actor = SimulationActor(
        tenant_id=sandbox.id,
        session_id=sess.id,
        persona_key="cranky-carl",
        display_name="Cranky Carl",
        phone="+61491570001",
        behavior_profile="on_time",
        stage="arrived",
        conversation_id=conv.id,
        booking_id=booking.id,
        arrival_session_id=arr.id,
    )
    db_session.add(actor)
    db_session.flush()
    db_session.add(
        SimulationEvent(
            tenant_id=sandbox.id,
            session_id=sess.id,
            actor_id=actor.id,
            virtual_at=now,
            level="info",
            category="booking",
            summary="Booked",
        )
    )
    FakeTransportAdapter.sent_messages.append({"to": "+61491570001", "body": "Hello!"})
    db_session.commit()

    # Non-sandbox reset must be forbidden
    with pytest.raises(PermissionError):
        reset_sandbox_tenant(db_session, source.id)

    # Sandbox reset succeeds with PRAGMA foreign_keys=ON
    reset_sess = reset_sandbox_tenant(db_session, sandbox.id, start_time=now)
    assert reset_sess.status == "stopped"
    assert reset_sess.run_epoch == 2
    assert reset_sess.total_ticks == 0
    assert len(FakeTransportAdapter.sent_messages) == 0

    # All mutable tables cleared
    assert db_session.query(SimulationActor).filter_by(tenant_id=sandbox.id).count() == 0
    assert db_session.query(SimulationEvent).filter_by(tenant_id=sandbox.id).count() == 0
    assert db_session.query(SmsArrivalSession).count() == 0
    assert db_session.query(SmsMessage).filter_by(tenant_id=sandbox.id).count() == 0
    assert db_session.query(SmsConversation).filter_by(tenant_id=sandbox.id).count() == 0
    assert db_session.query(Booking).filter_by(tenant_id=sandbox.id).count() == 0
    assert db_session.query(Client).filter_by(tenant_id=sandbox.id).count() == 0

    # Static cloned fixtures preserved
    assert db_session.query(Provider).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(Service).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(SmsAccount).filter_by(tenant_id=sandbox.id).count() == 1
    assert db_session.query(CuratedMemory).filter_by(tenant_id=sandbox.id).count() == 1


def test_worker_exclude_sandbox_isolation(db_session):
    source = _seed_source_tenant(db_session)
    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain="tori-sim-worker-iso",
    )
    prov = db_session.query(Provider).filter_by(tenant_id=sandbox.id).first()
    acc = db_session.query(SmsAccount).filter_by(tenant_id=sandbox.id).first()

    conv = SmsConversation(
        tenant_id=sandbox.id,
        provider_id=prov.id,
        sms_account_id=acc.id,
        customer_address="+61491570010",
    )
    db_session.add(conv)
    db_session.flush()

    msg = SmsMessage(
        tenant_id=sandbox.id,
        provider_id=prov.id,
        sms_account_id=acc.id,
        conversation_id=conv.id,
        direction="outbound",
        author_type="ai",
        body="Sandbox msg",
    )
    db_session.add(msg)
    db_session.flush()

    ai_job = SmsAiJob(
        tenant_id=sandbox.id,
        conversation_id=conv.id,
        customer_turn_ref="t-iso",
        status="PENDING",
    )
    out_job = SmsOutboundJob(
        tenant_id=sandbox.id,
        sms_account_id=acc.id,
        message_id=msg.id,
        status="PENDING",
    )
    db_session.add_all([ai_job, out_job])
    db_session.commit()

    # Global real-time workers with exclude_sandbox=True must NOT touch sandbox jobs
    asyncio.run(process_pending_sms_ai_jobs(db_session, exclude_sandbox=True))
    asyncio.run(
        process_pending_sms_outbound_jobs(db_session, exclude_sandbox=True, run_subticks=False)
    )
    rem_res = process_due_booking_reminders(db_session, exclude_sandbox=True)
    alert_count = process_repeated_arrival_alerts(db_session, exclude_sandbox=True)

    db_session.refresh(ai_job)
    db_session.refresh(out_job)
    assert ai_job.status == "PENDING"
    assert out_job.status == "PENDING"
    assert isinstance(rem_res, dict)
    assert alert_count == 0


def test_simulation_admin_api_endpoints_and_step_slicing(client, db_session):
    source = _seed_source_tenant(db_session)
    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain="tori-sim-api",
    )
    live_admin = db_session.query(User).filter_by(tenant_id=source.id).first()
    sim_admin = db_session.query(User).filter_by(tenant_id=sandbox.id).first()

    # --- 1. Non-sandbox tenant checks ---
    fastapi_app.dependency_overrides[get_current_tenant] = lambda: source
    fastapi_app.dependency_overrides[get_current_admin] = lambda: live_admin
    try:
        res = client.get("/api/admin/simulation/state")
        assert res.status_code == 200
        body = res.json()
        assert body["is_sandbox"] is False
        assert body["session"] is None
        assert body["actors"] == []
        assert body["events"] == []

        for method, path, payload in (
            ("post", "/api/admin/simulation/start", {}),
            ("post", "/api/admin/simulation/pause", {}),
            ("post", "/api/admin/simulation/stop", {}),
            ("post", "/api/admin/simulation/step", {"minutes": 5}),
            ("patch", "/api/admin/simulation/config", {"speed_multiplier": 30}),
            ("post", "/api/admin/simulation/reset", {}),
        ):
            r = getattr(client, method)(path, json=payload)
            assert r.status_code == 403, f"Expected 403 on {method.upper()} {path}, got {r.status_code}"

        # --- 2. Sandbox tenant full lifecycle API ---
        fastapi_app.dependency_overrides[get_current_tenant] = lambda: sandbox
        fastapi_app.dependency_overrides[get_current_admin] = lambda: sim_admin

        r_state = client.get("/api/admin/simulation/state")
        assert r_state.status_code == 200
        state_data = r_state.json()
        assert state_data["is_sandbox"] is True
        assert state_data["session"]["status"] == "stopped"

        # Start
        r_start = client.post(
            "/api/admin/simulation/start",
            json={"speed_multiplier": 30.0, "max_concurrent_clients": 5},
        )
        assert r_start.status_code == 200
        assert r_start.json()["session"]["status"] == "running"
        assert r_start.json()["session"]["speed_multiplier"] == 30.0

        # Step while running -> 409
        r_step_conflict = client.post("/api/admin/simulation/step", json={"minutes": 5})
        assert r_step_conflict.status_code == 409

        # Patch config live while running
        r_cfg = client.patch(
            "/api/admin/simulation/config",
            json={"speed_multiplier": 60.0, "behavior_weights": {"on_time": 80, "late": 20}},
        )
        assert r_cfg.status_code == 200
        assert r_cfg.json()["session"]["speed_multiplier"] == 60.0
        assert r_cfg.json()["session"]["behavior_weights"]["on_time"] == 80

        # Pause
        r_pause = client.post("/api/admin/simulation/pause")
        assert r_pause.status_code == 200
        assert r_pause.json()["session"]["status"] == "paused"

        # Step +12m -> sliced into 5+5+2 (3 ticks); fail-closed LLM error surfaced in events
        before_vnow = datetime.fromisoformat(r_pause.json()["session"]["virtual_now"])
        with patch(
            "app.services.simulation.lifecycle_runner.generate_bootcamp_persona_reply",
            side_effect=RuntimeError("OpenAI key missing in test"),
        ):
            r_step = client.post("/api/admin/simulation/step", json={"minutes": 12})
        assert r_step.status_code == 200
        step_body = r_step.json()
        after_vnow = datetime.fromisoformat(step_body["session"]["virtual_now"])
        assert int((after_vnow - before_vnow).total_seconds()) == 12 * 60
        assert step_body["session"]["total_ticks"] == 3
        assert step_body["session"]["total_errors"] >= 1
        assert any(ev["level"] == "error" for ev in step_body["events"])

        # Lease conflict -> 409 on both /step and /reset
        sess_id = step_body["session"]["id"]
        tok = acquire_simulation_lease(db_session, sess_id, lease_seconds=60)
        assert tok is not None
        assert client.post("/api/admin/simulation/step", json={"minutes": 5}).status_code == 409
        assert client.post("/api/admin/simulation/reset", json={}).status_code == 409
        release_simulation_lease(db_session, sess_id, tok)

        # Stop & Reset
        r_stop = client.post("/api/admin/simulation/stop")
        assert r_stop.status_code == 200
        assert r_stop.json()["session"]["status"] == "stopped"

        r_reset = client.post("/api/admin/simulation/reset", json={})
        assert r_reset.status_code == 200
        assert r_reset.json()["session"]["total_ticks"] == 0
        assert r_reset.json()["session"]["total_errors"] == 0
        assert r_reset.json()["session"]["run_epoch"] == 2
    finally:
        fastapi_app.dependency_overrides.pop(get_current_tenant, None)
        fastapi_app.dependency_overrides.pop(get_current_admin, None)


def test_simulation_service_diversity_mixes_all_active_services_and_persists_across_turns(db_session):
    """Verify synthetic actors cycle across ALL active services, inject assigned target service
    into initial & follow-up prompts, stay deterministic when seeded, and handle edge cases.
    """
    from app.services.simulation.lifecycle_runner import (
        _handle_conversational_reply,
        _select_target_service_assignment,
        _spawn_actor_if_due,
    )
    from app.services.sms.bootcamp_service import generate_bootcamp_persona_reply

    source = _seed_source_tenant(db_session)
    prov = db_session.query(Provider).filter(Provider.tenant_id == source.id).first()

    # Add 5 more active services (6 total active) + 1 inactive service + active add-ons
    extra_services = [
        ("30-minute GFE", 30, 300.0, True, False, None),
        ("45-minute GFE", 45, 400.0, True, True, 450.0),
        ("60-minute PSE", 60, 550.0, True, True, 650.0),
        ("90-minute Dinner Date", 90, 800.0, False, True, 850.0),
        ("120-minute Overnight", 120, 1200.0, True, True, 1400.0),
    ]
    for name, dur, price, allow_in, allow_out, out_price in extra_services:
        svc = Service(
            tenant_id=source.id,
            name=name,
            duration=dur,
            price=price,
            active=True,
            allow_in_call=allow_in,
            allow_out_call=allow_out,
            outcall_price=out_price,
        )
        db_session.add(svc)
        db_session.flush()
        db_session.add(ServiceProvider(tenant_id=source.id, service_id=svc.id, provider_id=prov.id))

    inactive_svc = Service(
        tenant_id=source.id,
        name="Archived Secret Service",
        duration=60,
        price=999.0,
        active=False,
    )
    db_session.add(inactive_svc)
    db_session.commit()

    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain="tori-sim-diversity",
        target_name="Tori Diversity Sandbox",
    )
    sim_session = (
        db_session.query(SimulationSession)
        .filter(SimulationSession.tenant_id == sandbox.id)
        .first()
    )
    sim_account = (
        db_session.query(SmsAccount)
        .filter(SmsAccount.tenant_id == sandbox.id, SmsAccount.transport_type == "simulator")
        .first()
    )
    assert sim_session is not None and sim_account is not None

    sim_session.seed_value = 4242
    sim_session.max_concurrent_clients = 10
    sim_session.spawn_interval_sim_minutes = 5
    db_session.commit()

    expected_active_names = {
        s.name
        for s in db_session.query(Service)
        .filter(Service.tenant_id == sandbox.id, Service.active.is_(True))
        .all()
    }
    assert len(expected_active_names) == 6
    assert "Archived Secret Service" not in expected_active_names

    spawn_calls = []

    def _capture_persona_reply(persona, history, seed=None, scenario=None, **kwargs):
        spawn_calls.append(
            {
                "persona": persona,
                "history": list(history),
                "seed": seed,
                "scenario": dict(scenario or {}),
                "service_names": list(kwargs.get("service_names") or []),
            }
        )
        ts = (scenario or {}).get("target_service") or {}
        return f"Hi, I'd like to book {ts.get('name', 'a session')} today please."

    base_vnow = datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
    with patch(
        "app.services.simulation.lifecycle_runner.generate_bootcamp_persona_reply",
        side_effect=_capture_persona_reply,
    ):
        for i in range(6):
            sim_session.next_spawn_at = base_vnow + timedelta(minutes=i * 10)
            db_session.commit()
            asyncio.run(
                _spawn_actor_if_due(
                    db_session,
                    sim_session,
                    sim_account,
                    base_vnow + timedelta(minutes=i * 10),
                )
            )

    actors = (
        db_session.query(SimulationActor)
        .filter(SimulationActor.session_id == sim_session.id)
        .order_by(SimulationActor.id.asc())
        .all()
    )
    assert len(actors) == 6
    assert len(spawn_calls) == 6

    assigned_names = []
    for actor, call in zip(actors, spawn_calls):
        meta = actor.metadata_json or {}
        ts = meta.get("target_service")
        assert isinstance(ts, dict) and ts.get("name") in expected_active_names
        assigned_names.append(ts["name"])

        # Prompt & seed receive the actor's exact assigned service (not fixed services[0])
        assert call["scenario"].get("target_service") == ts
        assert ts["name"] in str(call["seed"] or "")
        assert ts["name"] in str(call["scenario"].get("objective") or "")
        assert call["service_names"][0] == ts["name"]
        assert "Archived Secret Service" not in call["service_names"]

        # Mode respects service constraints (90-minute Dinner Date is outcall-only)
        if ts["name"] == "90-minute Dinner Date":
            assert ts["service_mode"] == "outcall"
        if ts["name"] == "30-minute GFE":
            assert ts["service_mode"] == "incall"

    # Full balanced coverage across ALL 6 active services in one cycle
    assert set(assigned_names) == expected_active_names
    assert len(assigned_names) == len(set(assigned_names))

    # --- Verify follow-up turn preserves the exact same target_service ---
    target_actor = actors[2]
    expected_ts = target_actor.metadata_json["target_service"]
    outbound_msg = SmsMessage(
        tenant_id=sandbox.id,
        provider_id=sim_account.provider_id,
        conversation_id=target_actor.conversation_id,
        sms_account_id=sim_account.id,
        direction="outbound",
        author_type="ai",
        body="Sure, what time works best for you today?",
        status="sent",
    )
    db_session.add(outbound_msg)
    db_session.commit()

    followup_calls = []

    def _capture_followup(persona, history, seed=None, scenario=None, **kwargs):
        followup_calls.append(
            {
                "seed": seed,
                "scenario": dict(scenario or {}),
                "service_names": list(kwargs.get("service_names") or []),
            }
        )
        return "2pm works great for me!"

    reply_vnow = base_vnow + timedelta(hours=2)
    with patch(
        "app.services.simulation.lifecycle_runner.generate_bootcamp_persona_reply",
        side_effect=_capture_followup,
    ):
        # First call schedules pending_reply_at
        asyncio.run(
            _handle_conversational_reply(db_session, sim_session, sim_account, target_actor, reply_vnow)
        )
        # Second call after delay sends the follow-up reply
        asyncio.run(
            _handle_conversational_reply(
                db_session,
                sim_session,
                sim_account,
                target_actor,
                reply_vnow + timedelta(minutes=10),
            )
        )

    assert len(followup_calls) == 1
    assert followup_calls[0]["seed"] is None
    assert followup_calls[0]["scenario"].get("target_service") == expected_ts
    assert expected_ts["name"] in str(followup_calls[0]["scenario"].get("objective") or "")
    assert followup_calls[0]["service_names"][0] == expected_ts["name"]

    # --- Verify generate_bootcamp_persona_reply renders Assigned Target Service in system prompt ---
    captured_openai_messages = []

    class _FakeChoice:
        def __init__(self, text):
            self.message = type("M", (), {"content": text})()

    class _FakeCompletions:
        def create(self, **kwargs):
            captured_openai_messages.append(kwargs["messages"])
            return type("Resp", (), {"choices": [_FakeChoice("Hi, can I book 60-minute PSE with Hot Stones?")]})()

    class _FakeOpenAI:
        def __init__(self, api_key=None):
            self.chat = type("Chat", (), {"completions": _FakeCompletions()})()

    sample_target = {
        "service_id": 99,
        "name": "60-minute PSE",
        "duration": 60,
        "price": 650.0,
        "service_mode": "outcall",
        "addon": {"add_on_id": 7, "name": "Hot Stones", "duration": 15, "price": 30.0},
    }
    with (
        patch("app.services.sms.bootcamp_service._is_openai_available", return_value=True),
        patch("openai.OpenAI", _FakeOpenAI),
    ):
        reply = generate_bootcamp_persona_reply(
            {"id": "happy-harry", "name": "Happy Harry", "prompt": "Be upbeat."},
            [],
            seed="Hi! Are you free today for 60-minute PSE (out-call) with Hot Stones?",
            scenario={
                "title": "Book an Appointment Today",
                "objective": "Book 60-minute PSE.",
                "target_service": sample_target,
            },
            service_names=["60-minute PSE", "30-minute GFE"],
        )
    assert "60-minute PSE" in reply
    system_prompt = captured_openai_messages[0][0]["content"]
    assert "Assigned Target Service" in system_prompt
    assert "60-minute PSE (60 mins, $650, out-call)" in system_prompt
    assert "Requested Add-on: Hot Stones (+15 mins, $30)" in system_prompt

    # --- Verify deterministic reproducibility + single-service / zero-addon / empty edge cases ---
    catalog = [
        {"service_id": 1, "name": "Svc A", "duration": 30, "price": 100.0, "allow_in_call": True, "allow_out_call": False, "outcall_price": None, "addons": []},
        {"service_id": 2, "name": "Svc B", "duration": 60, "price": 200.0, "allow_in_call": True, "allow_out_call": True, "outcall_price": 250.0, "addons": []},
        {"service_id": 3, "name": "Svc C", "duration": 90, "price": 300.0, "allow_in_call": False, "allow_out_call": True, "outcall_price": 320.0, "addons": []},
    ]
    run1 = [
        _select_target_service_assignment(catalog, seed_value=777, run_epoch=1, actor_index=i)
        for i in range(6)
    ]
    run2 = [
        _select_target_service_assignment(catalog, seed_value=777, run_epoch=1, actor_index=i)
        for i in range(6)
    ]
    assert run1 == run2
    assert {r["name"] for r in run1[:3]} == {"Svc A", "Svc B", "Svc C"}
    assert {r["name"] for r in run1[3:6]} == {"Svc A", "Svc B", "Svc C"}

    single_only = [catalog[0]]
    single_pick = _select_target_service_assignment(single_only, seed_value=1, run_epoch=1, actor_index=0)
    assert single_pick["name"] == "Svc A"
    assert single_pick["service_mode"] == "incall"
    assert single_pick["addon"] is None

    assert _select_target_service_assignment([], seed_value=1, run_epoch=1, actor_index=0) is None


def test_phase_a_early_profile_inbound_sms_checkin_and_provider_autopilot(
    db_session, monkeypatch
):
    from app.models.simulation import DEFAULT_BEHAVIOR_WEIGHTS
    from app.services.simulation.lifecycle_runner import (
        _detect_new_booking_for_actor,
        _perform_actor_arrival_checkin,
        _run_simulated_provider_actions,
    )

    assert DEFAULT_BEHAVIOR_WEIGHTS["early"] == 15

    source = _seed_source_tenant(db_session)
    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain="tori-sim-phase-a",
        target_name="Tori Phase A Sandbox",
    )
    sim_session = (
        db_session.query(SimulationSession)
        .filter(SimulationSession.tenant_id == sandbox.id)
        .first()
    )
    sim_account = (
        db_session.query(SmsAccount)
        .filter(SmsAccount.tenant_id == sandbox.id, SmsAccount.transport_type == "simulator")
        .first()
    )
    provider = db_session.query(Provider).filter(Provider.tenant_id == sandbox.id).first()
    service = db_session.query(Service).filter(Service.tenant_id == sandbox.id).first()
    assert sim_session is not None and sim_account is not None
    assert sim_session.simulate_provider_actions is True

    # Non-sandbox guard on _run_simulated_provider_actions
    fake_live_session = SimulationSession(
        tenant_id=source.id,
        status="paused",
        virtual_now=datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc),
    )
    with pytest.raises(PermissionError):
        _run_simulated_provider_actions(
            db_session, fake_live_session, datetime(2026, 6, 1, 10, 0, tzinfo=timezone.utc)
        )

    base_start = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    c1 = Client(tenant_id=sandbox.id, name="Early Guest", phone="+61491570401", email="e1@example.com")
    c2 = Client(tenant_id=sandbox.id, name="Second Guest", phone="+61491570402", email="e2@example.com")
    db_session.add_all([c1, c2])
    db_session.flush()

    conv1 = SmsConversation(
        tenant_id=sandbox.id,
        provider_id=provider.id,
        sms_account_id=sim_account.id,
        client_id=c1.id,
        customer_address="+61491570401",
        state="auto-reply",
    )
    conv2 = SmsConversation(
        tenant_id=sandbox.id,
        provider_id=provider.id,
        sms_account_id=sim_account.id,
        client_id=c2.id,
        customer_address="+61491570402",
        state="auto-reply",
    )
    db_session.add_all([conv1, conv2])
    db_session.flush()

    b1 = Booking(
        tenant_id=sandbox.id,
        client_id=c1.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=base_start,
        end_time=base_start + timedelta(minutes=60),
        status=BookingStatus.CONFIRMED,
    )
    b2 = Booking(
        tenant_id=sandbox.id,
        client_id=c2.id,
        provider_id=provider.id,
        service_id=service.id,
        start_time=base_start + timedelta(minutes=15),
        end_time=base_start + timedelta(minutes=75),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add_all([b1, b2])
    db_session.flush()

    actor1 = SimulationActor(
        tenant_id=sandbox.id,
        session_id=sim_session.id,
        persona_key="happy-harry",
        display_name="Early Guest",
        phone="+61491570401",
        behavior_profile="early",
        stage="inquiring",
        conversation_id=conv1.id,
    )
    db_session.add(actor1)
    db_session.commit()

    # 1. early profile schedules next_action_at 10-20m before booking.start_time
    _detect_new_booking_for_actor(db_session, sim_session, actor1, base_start - timedelta(hours=1))
    db_session.refresh(actor1)
    assert actor1.booking_id == b1.id
    assert actor1.next_action_at is not None
    early_delta_min = (base_start - actor1.next_action_at.replace(tzinfo=timezone.utc)).total_seconds() / 60.0
    assert 10.0 <= early_delta_min <= 20.0

    # 2. _perform_actor_arrival_checkin routes through real inbound SMS webhook
    monkeypatch.setattr(
        "app.services.sms.arrival_decision.try_arrival_decision_guard",
        lambda *args, **kwargs: True,
    )
    checkin_time = base_start - timedelta(minutes=12)
    with virtual_clock_context(checkin_time, sandbox.id):
        asyncio.run(
            _perform_actor_arrival_checkin(
                db_session, sim_session, sim_account, actor1, checkin_time
            )
        )
    db_session.refresh(actor1)
    assert actor1.stage == "arrived"
    assert actor1.arrival_session_id is not None

    arr1 = db_session.get(SmsArrivalSession, actor1.arrival_session_id)
    assert arr1 is not None and arr1.arrived_at is not None

    inbound_sms = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == arr1.conversation_id,
            SmsMessage.direction == "inbound",
        )
        .all()
    )
    assert len(inbound_sms) == 1

    # 3. Provider Auto-Pilot Transition 1: Acknowledge after +1m
    _run_simulated_provider_actions(db_session, sim_session, checkin_time + timedelta(minutes=2))
    db_session.refresh(arr1)
    assert arr1.acknowledged_at is not None
    assert arr1.room_details_sent_at is None

    # 4. Provider Auto-Pilot Transition 3: Room details (slot 3) once >= start - 5m and >= ack + 2m
    room_time = base_start - timedelta(minutes=4)
    _run_simulated_provider_actions(db_session, sim_session, room_time)
    db_session.refresh(arr1)
    assert arr1.room_details_sent_at is not None

    # 5. Guest 2 arrives while Guest 1 is in-room -> ack -> slot 0 delay update
    actor2 = SimulationActor(
        tenant_id=sandbox.id,
        session_id=sim_session.id,
        persona_key="happy-harry",
        display_name="Second Guest",
        phone="+61491570402",
        behavior_profile="on_time",
        stage="booking_confirmed",
        conversation_id=conv2.id,
        booking_id=b2.id,
    )
    db_session.add(actor2)
    db_session.commit()

    g2_checkin = base_start + timedelta(minutes=14)
    with virtual_clock_context(g2_checkin, sandbox.id):
        asyncio.run(
            _perform_actor_arrival_checkin(
                db_session, sim_session, sim_account, actor2, g2_checkin
            )
        )
    db_session.refresh(actor2)
    arr2 = db_session.get(SmsArrivalSession, actor2.arrival_session_id)
    assert arr2 is not None

    # Transition 1 for Guest 2: Acknowledge
    _run_simulated_provider_actions(db_session, sim_session, g2_checkin + timedelta(minutes=2))
    db_session.refresh(arr2)
    assert arr2.acknowledged_at is not None

    # Transition 2 for Guest 2: Room occupied -> slot 0 delay update (no room_details yet)
    _run_simulated_provider_actions(db_session, sim_session, g2_checkin + timedelta(minutes=4))
    db_session.refresh(arr2)
    assert arr2.provider_manual_reply_at is not None
    assert arr2.room_details_sent_at is None

    # 6. Transition 4 for Guest 1: Session closes at effective room end
    _run_simulated_provider_actions(db_session, sim_session, base_start + timedelta(minutes=65))
    db_session.refresh(arr1)
    assert arr1.closed_at is not None
    assert arr1.status == "closed"
