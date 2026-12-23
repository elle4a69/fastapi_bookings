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
