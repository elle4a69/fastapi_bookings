"""Phase 2 tests for the Lifecycle Simulation Harness: Checkpoints, Rewind & Replay.

Covers:
1. Manual & automatic checkpoint creation (`zlib+b64:` compression, metadata counts,
   `snapshot_json` deliberately omitted from list/create API responses).
2. Full 43-table transactional rewind round-trip under SQLite `PRAGMA foreign_keys=ON`:
   - `Booking`, `BookingEvent(type=BookingEventType.CANCELLED)`, `Invoice` + `InvoiceLine`
     + `Tip`, `OutboxEvent` + `WebhookDelivery`, self-referential `SmsMessage.parent_message_id`,
     `SmsArrivalSession`, `SimulationActor`, `SimulationEvent`, client `DeviceToken` vs
     preserved admin `DeviceToken(client_id=None)`.
   - All `session_state` fields restored while forcing `status="paused"` and clearing tick lease.
   - Subsequent new inserts succeed with non-colliding PKs.
3. PostgreSQL sequence synchronization (`_sync_postgres_sequences`) unit verification.
4. Safe enum deserialization (by value, by member name, and fail-closed on invalid value)
   and `_perform_actor_cancellation` using `BookingEventType.CANCELLED`.
5. Deterministic client-turn replay (`replay_recorded_turns=True`) replaying exact recorded
   customer messages without calling `generate_bootcamp_persona_reply`.
6. Auto-checkpoint triggering, rolling retention pruning (auto-first), auto-checkpoint
   error surfacing (`stage_name="auto_checkpoint"`), and snapshot size cap (`413`).
7. Security & concurrency guards: non-sandbox `403` on mutations, `200 {checkpoints: []}`
   on `GET /checkpoints`, `409 Conflict` when tick lease is active, and `DELETE /checkpoints/{id}`.
8. `reset_sandbox_tenant` resetting `replay_recorded_turns`, `replay_script_json`, and
   `last_checkpoint_virtual_at` while preserving `simulation_checkpoints` across epochs.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import text

from app.api.deps import get_current_admin, get_current_tenant
from app.core.state_machine import BookingStatus
from app.main import app as fastapi_app
from app.models import (
    Booking,
    BookingEvent,
    BookingEventType,
    Client,
    DeviceToken,
    Invoice,
    InvoiceLine,
    OutboxEvent,
    Provider,
    Service,
    SimulationActor,
    SimulationCheckpoint,
    SimulationEvent,
    SimulationSession,
    SmsAccount,
    SmsArrivalSession,
    SmsConversation,
    SmsMessage,
    Tenant,
    Tip,
    User,
    WebhookDelivery,
)
from app.services.simulation.checkpoint_service import (
    CheckpointCorruptError,
    CheckpointSizeExceededError,
    RESTORE_ORDER,
    _deserialize_enum,
    _sync_postgres_sequences,
    create_checkpoint,
    rewind_to_checkpoint,
)
from app.services.simulation.lifecycle_runner import (
    _perform_actor_cancellation,
    acquire_simulation_lease,
    release_simulation_lease,
    run_single_simulation_tick,
)
from app.services.simulation.sandbox_cloner import clone_tenant_to_sandbox
from app.services.simulation.sandbox_reset import reset_sandbox_tenant
from app.services.sms.transports.fake import FakeTransportAdapter
from tests.test_simulation_harness_phase1 import _seed_source_tenant


def _make_sandbox(db_session, suffix: str):
    source = _seed_source_tenant(db_session)
    source.subdomain = f"tori-live-{suffix}"
    db_session.commit()
    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain=f"tori-sim-{suffix}",
    )
    session = db_session.query(SimulationSession).filter_by(tenant_id=sandbox.id).first()
    return source, sandbox, session


def test_full_rewind_roundtrip_43_tables_and_pk_integrity(client, db_session):
    db_session.execute(text("PRAGMA foreign_keys=ON"))
    _, sandbox, session = _make_sandbox(db_session, "rewind-rt")
    sim_admin = db_session.query(User).filter_by(tenant_id=sandbox.id).first()
    prov = db_session.query(Provider).filter_by(tenant_id=sandbox.id).first()
    svc = db_session.query(Service).filter_by(tenant_id=sandbox.id).first()
    acc = db_session.query(SmsAccount).filter_by(tenant_id=sandbox.id).first()

    # Seed rich mutable graph across original + 3 newly added tables
    c1 = Client(tenant_id=sandbox.id, name="Alice", phone="+61491570001")
    db_session.add(c1)
    db_session.flush()

    admin_dt = DeviceToken(
        tenant_id=sandbox.id,
        user_id=sim_admin.id,
        client_id=None,
        token="admin-token-keep",
        platform="web",
    )
    client_dt = DeviceToken(
        tenant_id=sandbox.id,
        client_id=c1.id,
        token="client-token-restore",
        platform="ios",
    )
    db_session.add_all([admin_dt, client_dt])

    vnow_base = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
    session.virtual_now = vnow_base
    session.speed_multiplier = 25.0
    session.spawn_interval_sim_minutes = 30
    session.max_concurrent_clients = 6
    session.seed_value = 4242
    session.total_ticks = 7
    session.total_clients_spawned = 1
    session.total_bookings_created = 1
    session.status = "paused"

    b1 = Booking(
        tenant_id=sandbox.id,
        client_id=c1.id,
        provider_id=prov.id,
        service_id=svc.id,
        start_time=vnow_base + timedelta(hours=2),
        end_time=vnow_base + timedelta(hours=3),
        status=BookingStatus.CANCELLED,
    )
    db_session.add(b1)
    db_session.flush()

    ev_cancel = BookingEvent(
        booking_id=b1.id,
        type=BookingEventType.CANCELLED,
        data='{"source":"test"}',
    )
    db_session.add(ev_cancel)

    inv1 = Invoice(
        tenant_id=sandbox.id,
        booking_id=b1.id,
        client_id=c1.id,
        subtotal=Decimal("150.00"),
        tax_total=Decimal("15.00"),
        total=Decimal("165.00"),
        status="draft",
    )
    db_session.add(inv1)
    db_session.flush()

    line1 = InvoiceLine(
        tenant_id=sandbox.id,
        invoice_id=inv1.id,
        line_type="service",
        description="Relaxation 60m",
        quantity=1,
        unit_price=Decimal("150.00"),
        amount=Decimal("150.00"),
    )
    tip1 = Tip(
        tenant_id=sandbox.id,
        invoice_id=inv1.id,
        amount=Decimal("20.00"),
        note="Great service",
    )
    outbox1 = OutboxEvent(
        tenant_id=sandbox.id,
        type="booking.cancelled",
        payload='{"booking_id": 1}',
    )
    db_session.add_all([line1, tip1, outbox1])
    db_session.flush()

    wh1 = WebhookDelivery(
        tenant_id=sandbox.id,
        outbox_event_id=outbox1.id,
        target_url="https://example.com/hook",
        encrypted_signing_secret="enc-secret",
        idempotency_key="wh-sim-1",
        attempt_count=0,
        max_attempts=3,
    )
    conv1 = SmsConversation(
        tenant_id=sandbox.id,
        provider_id=prov.id,
        sms_account_id=acc.id,
        client_id=c1.id,
        customer_address="+61491570001",
    )
    db_session.add_all([wh1, conv1])
    db_session.flush()

    msg_parent = SmsMessage(
        tenant_id=sandbox.id,
        provider_id=prov.id,
        sms_account_id=acc.id,
        conversation_id=conv1.id,
        direction="inbound",
        author_type="customer",
        body="Hi, any openings?",
    )
    db_session.add(msg_parent)
    db_session.flush()

    msg_child = SmsMessage(
        tenant_id=sandbox.id,
        provider_id=prov.id,
        sms_account_id=acc.id,
        conversation_id=conv1.id,
        direction="outbound",
        author_type="ai",
        body="Yes, 11am is free!",
        parent_message_id=msg_parent.id,
    )
    db_session.add(msg_child)
    db_session.flush()

    arr1 = SmsArrivalSession(
        booking_id=b1.id,
        conversation_id=conv1.id,
        token="tok-sim-1",
        status="invited",
    )
    db_session.add(arr1)
    db_session.flush()

    actor1 = SimulationActor(
        tenant_id=sandbox.id,
        session_id=session.id,
        persona_key="polite_regular",
        display_name="Alice",
        phone="+61491570001",
        behavior_profile="cancel",
        stage="cancelled",
        conversation_id=conv1.id,
        booking_id=b1.id,
        arrival_session_id=arr1.id,
        turn_count=1,
        metadata_json={"recorded_turns": [{"turn": 1, "intent": "spawn", "text": "Hi, any openings?"}]},
    )
    db_session.add(actor1)
    db_session.flush()

    sim_ev1 = SimulationEvent(
        tenant_id=sandbox.id,
        session_id=session.id,
        actor_id=actor1.id,
        virtual_at=vnow_base,
        level="info",
        category="booking",
        summary="Initial event",
    )
    db_session.add(sim_ev1)
    db_session.commit()

    # Create manual checkpoint via API
    fastapi_app.dependency_overrides[get_current_tenant] = lambda: sandbox
    fastapi_app.dependency_overrides[get_current_admin] = lambda: sim_admin
    try:
        r_cp = client.post(
            "/api/admin/simulation/checkpoints",
            json={"label": "Before Mutation"},
        )
        assert r_cp.status_code == 201, r_cp.text
        cp_data = r_cp.json()
        assert cp_data["label"] == "Before Mutation"
        assert cp_data["kind"] == "manual"
        assert cp_data["actors_count"] == 1
        assert cp_data["bookings_count"] == 1
        assert cp_data["messages_count"] == 2
        assert cp_data["size_bytes"] > 0
        assert "snapshot_json" not in cp_data

        # Verify stored blob starts with zlib+b64:
        cp_row = db_session.query(SimulationCheckpoint).filter_by(id=cp_data["id"]).first()
        assert cp_row.snapshot_json.startswith("zlib+b64:")

        # Verify GET /checkpoints omits snapshot_json
        r_list = client.get("/api/admin/simulation/checkpoints")
        assert r_list.status_code == 200
        listed = r_list.json()["checkpoints"]
        assert len(listed) == 1
        assert "snapshot_json" not in listed[0]

        # Now mutate state heavily after checkpoint
        session.virtual_now = vnow_base + timedelta(hours=3)
        session.status = "running"
        session.speed_multiplier = 60.0
        session.total_ticks = 99
        session.total_errors = 5
        FakeTransportAdapter.sent_messages.append({"body": "transient"})

        c2 = Client(tenant_id=sandbox.id, name="Bob", phone="+61491570002")
        db_session.add(c2)
        db_session.flush()
        db_session.add(
            SimulationActor(
                tenant_id=sandbox.id,
                session_id=session.id,
                persona_key="polite_regular",
                display_name="Bob",
                phone="+61491570002",
                behavior_profile="on_time",
                stage="inquiring",
            )
        )
        db_session.commit()

        # Rewind to checkpoint via API
        r_rw = client.post(
            f"/api/admin/simulation/checkpoints/{cp_data['id']}/rewind",
            json={"replay_recorded_turns": False},
        )
        assert r_rw.status_code == 200, r_rw.text
        rw_body = r_rw.json()
        assert rw_body["session"]["status"] == "paused"
        assert rw_body["session"]["total_ticks"] == 7
        assert rw_body["session"]["total_errors"] == 0
        assert rw_body["session"]["speed_multiplier"] == 25.0
        assert rw_body["session"]["seed_value"] == 4242
        assert datetime.fromisoformat(rw_body["session"]["virtual_now"]) == vnow_base

        # Verify exact row & PK restoration across all mutated tables
        db_session.expire_all()
        assert db_session.query(Client).filter_by(tenant_id=sandbox.id).count() == 1
        assert db_session.query(SimulationActor).filter_by(tenant_id=sandbox.id).count() == 1
        assert db_session.query(InvoiceLine).filter_by(tenant_id=sandbox.id).count() == 1
        assert db_session.query(Tip).filter_by(tenant_id=sandbox.id).count() == 1
        assert db_session.query(WebhookDelivery).filter_by(tenant_id=sandbox.id).count() == 1
        assert len(FakeTransportAdapter.sent_messages) == 0

        # Verify BookingEventType.CANCELLED round-tripped cleanly
        restored_be = db_session.query(BookingEvent).filter_by(booking_id=b1.id).first()
        assert restored_be is not None
        assert restored_be.type == BookingEventType.CANCELLED

        # Verify self-referential SmsMessage.parent_message_id restored intact
        restored_child = db_session.query(SmsMessage).filter_by(id=msg_child.id).first()
        assert restored_child is not None
        assert restored_child.parent_message_id == msg_parent.id

        # Verify admin DeviceToken preserved AND client DeviceToken restored
        tokens = {
            dt.token for dt in db_session.query(DeviceToken).filter_by(tenant_id=sandbox.id).all()
        }
        assert "admin-token-keep" in tokens
        assert "client-token-restore" in tokens

        # Verify subsequent new inserts succeed with non-colliding PKs
        c_after = Client(tenant_id=sandbox.id, name="Charlie", phone="+61491570003")
        db_session.add(c_after)
        db_session.commit()
        assert c_after.id > c1.id
    finally:
        fastapi_app.dependency_overrides.clear()


def test_postgres_sequence_sync_and_enum_deserialization(db_session):
    # 1. Verify _sync_postgres_sequences issues pg_get_serial_sequence + setval for all 43 tables
    mock_db = MagicMock()
    mock_bind = MagicMock()
    mock_bind.dialect.name = "postgresql"
    mock_db.get_bind.return_value = mock_bind

    def _exec_side_effect(stmt, params=None):
        res = MagicMock()
        sql = str(stmt)
        if "pg_get_serial_sequence" in sql:
            res.scalar.return_value = f"public.{params['tbl']}_id_seq"
        return res

    mock_db.execute.side_effect = _exec_side_effect
    _sync_postgres_sequences(mock_db)

    seq_queries = [
        call.args[1]["tbl"]
        for call in mock_db.execute.call_args_list
        if "pg_get_serial_sequence" in str(call.args[0])
    ]
    setval_calls = [
        call for call in mock_db.execute.call_args_list if "setval(" in str(call.args[0])
    ]
    assert len(seq_queries) == len(RESTORE_ORDER) == 43
    assert len(setval_calls) == 43

    # 2. Safe enum deserialization: value, member name, and fail-closed on invalid
    col = BookingEvent.__table__.columns["type"]
    assert _deserialize_enum(col, "booking.cancelled") == BookingEventType.CANCELLED
    assert _deserialize_enum(col, "CANCELLED") == BookingEventType.CANCELLED
    with pytest.raises(CheckpointCorruptError):
        _deserialize_enum(col, "not_a_real_event_type")

    # 3. Verify _perform_actor_cancellation writes BookingEventType.CANCELLED
    _, sandbox, session = _make_sandbox(db_session, "cancel-enum")
    prov = db_session.query(Provider).filter_by(tenant_id=sandbox.id).first()
    svc = db_session.query(Service).filter_by(tenant_id=sandbox.id).first()
    c = Client(tenant_id=sandbox.id, name="Dan", phone="+61491570011")
    db_session.add(c)
    db_session.flush()
    vnow = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    b = Booking(
        tenant_id=sandbox.id,
        client_id=c.id,
        provider_id=prov.id,
        service_id=svc.id,
        start_time=vnow + timedelta(hours=1),
        end_time=vnow + timedelta(hours=2),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(b)
    db_session.flush()
    actor = SimulationActor(
        tenant_id=sandbox.id,
        session_id=session.id,
        persona_key="polite_regular",
        display_name="Dan",
        phone="+61491570011",
        behavior_profile="cancel",
        stage="booking_confirmed",
        booking_id=b.id,
    )
    db_session.add(actor)
    db_session.commit()

    _perform_actor_cancellation(db_session, session, actor, vnow)
    ev = db_session.query(BookingEvent).filter_by(booking_id=b.id).first()
    assert ev is not None
    assert ev.type == BookingEventType.CANCELLED


def test_deterministic_client_turn_replay_skips_openai(db_session):
    _, sandbox, session = _make_sandbox(db_session, "replay")
    vnow0 = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
    session.virtual_now = vnow0
    session.next_spawn_at = vnow0
    session.auto_checkpoint_interval_sim_minutes = 0
    db_session.commit()

    # Baseline checkpoint BEFORE spawn
    cp_before_spawn = create_checkpoint(db_session, sandbox.id, label="Before Spawn")

    # Run tick 1 with mocked OpenAI reply -> spawns actor & records turn 1
    with (
        patch(
            "app.services.simulation.lifecycle_runner.generate_bootcamp_persona_reply",
            return_value="Hey! Looking for a 60m massage at 2pm today.",
        ),
        patch(
            "app.services.simulation.lifecycle_runner.process_pending_sms_ai_jobs",
            return_value=None,
        ),
        patch(
            "app.services.simulation.lifecycle_runner.process_pending_sms_outbound_jobs",
            return_value=None,
        ),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    actor = db_session.query(SimulationActor).filter_by(session_id=session.id).first()
    assert actor is not None
    assert actor.metadata_json["recorded_turns"][0]["text"] == "Hey! Looking for a 60m massage at 2pm today."
    orig_phone = actor.phone

    # Rewind to BEFORE spawn with replay_recorded_turns=True
    session, _ = rewind_to_checkpoint(
        db_session,
        sandbox.id,
        cp_before_spawn.id,
        replay_recorded_turns=True,
    )
    assert session.replay_recorded_turns is True
    assert orig_phone in (session.replay_script_json or {})

    # Now advance tick with OpenAI patched to FAIL if called!
    def _must_not_call(*args, **kwargs):
        raise AssertionError("Should not call OpenAI on replayed turn")

    with (
        patch(
            "app.services.simulation.lifecycle_runner.generate_bootcamp_persona_reply",
            side_effect=_must_not_call,
        ),
        patch(
            "app.services.simulation.lifecycle_runner.process_pending_sms_ai_jobs",
            return_value=None,
        ),
        patch(
            "app.services.simulation.lifecycle_runner.process_pending_sms_outbound_jobs",
            return_value=None,
        ),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    replayed_actor = db_session.query(SimulationActor).filter_by(session_id=session.id).first()
    assert replayed_actor is not None
    assert replayed_actor.phone == orig_phone
    replayed_msg = (
        db_session.query(SmsMessage)
        .filter_by(conversation_id=replayed_actor.conversation_id, direction="inbound")
        .first()
    )
    assert replayed_msg is not None
    assert replayed_msg.body == "Hey! Looking for a 60m massage at 2pm today."

    replayed_ev = (
        db_session.query(SimulationEvent)
        .filter_by(session_id=session.id, actor_id=replayed_actor.id, category="inbound_sms")
        .order_by(SimulationEvent.id.desc())
        .first()
    )
    assert replayed_ev is not None
    assert replayed_ev.details_json.get("replayed") is True


def test_auto_checkpoint_retention_and_size_cap(client, db_session):
    _, sandbox, session = _make_sandbox(db_session, "retention")
    sim_admin = db_session.query(User).filter_by(tenant_id=sandbox.id).first()
    vnow = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
    session.virtual_now = vnow
    session.next_spawn_at = vnow + timedelta(hours=5)  # prevent spawning during auto-cp test
    session.auto_checkpoint_interval_sim_minutes = 15
    session.max_checkpoints = 3
    db_session.commit()

    # 1 manual checkpoint + 4 auto checkpoints -> cap at 3, manual preserved!
    cp_manual = create_checkpoint(db_session, sandbox.id, label="Pinned Manual", kind="manual")
    for i in range(1, 5):
        session.virtual_now = vnow + timedelta(minutes=15 * i)
        db_session.commit()
        with (
            patch(
                "app.services.simulation.lifecycle_runner.process_pending_sms_ai_jobs",
                return_value=None,
            ),
            patch(
                "app.services.simulation.lifecycle_runner.process_pending_sms_outbound_jobs",
                return_value=None,
            ),
        ):
            asyncio.run(run_single_simulation_tick(db_session, session))

    remaining = (
        db_session.query(SimulationCheckpoint)
        .filter_by(session_id=session.id)
        .order_by(SimulationCheckpoint.id.asc())
        .all()
    )
    assert len(remaining) == 3
    assert any(cp.id == cp_manual.id and cp.kind == "manual" for cp in remaining)

    # Verify auto-checkpoint failure surfaces via _record_error without crashing tick
    session.virtual_now = vnow + timedelta(hours=3)
    db_session.commit()
    with (
        patch(
            "app.services.simulation.checkpoint_service.maybe_create_auto_checkpoint",
            side_effect=CheckpointSizeExceededError("Snapshot too large"),
        ),
        patch(
            "app.services.simulation.lifecycle_runner.process_pending_sms_ai_jobs",
            return_value=None,
        ),
        patch(
            "app.services.simulation.lifecycle_runner.process_pending_sms_outbound_jobs",
            return_value=None,
        ),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    db_session.refresh(session)
    assert session.total_errors >= 1
    assert "auto_checkpoint" in (session.last_error or "")

    # Verify manual checkpoint returns HTTP 413 when size cap is exceeded
    fastapi_app.dependency_overrides[get_current_tenant] = lambda: sandbox
    fastapi_app.dependency_overrides[get_current_admin] = lambda: sim_admin
    try:
        with patch("app.services.simulation.checkpoint_service.MAX_SNAPSHOT_COMPRESSED_BYTES", 10):
            r_413 = client.post("/api/admin/simulation/checkpoints", json={"label": "Too Big"})
            assert r_413.status_code == 413
    finally:
        fastapi_app.dependency_overrides.clear()


def test_security_guards_lease_conflict_and_reset_preserves_checkpoints(client, db_session):
    db_session.execute(text("PRAGMA foreign_keys=ON"))
    source, sandbox, session = _make_sandbox(db_session, "guards")
    live_admin = db_session.query(User).filter_by(tenant_id=source.id).first()
    sim_admin = db_session.query(User).filter_by(tenant_id=sandbox.id).first()

    # 1. Non-sandbox tenant checks
    fastapi_app.dependency_overrides[get_current_tenant] = lambda: source
    fastapi_app.dependency_overrides[get_current_admin] = lambda: live_admin
    try:
        r_get = client.get("/api/admin/simulation/checkpoints")
        assert r_get.status_code == 200
        assert r_get.json() == {"checkpoints": []}

        assert client.post("/api/admin/simulation/checkpoints", json={}).status_code == 403
        assert client.post("/api/admin/simulation/checkpoints/1/rewind", json={}).status_code == 403
        assert client.delete("/api/admin/simulation/checkpoints/1").status_code == 403

        # 2. Sandbox tenant: create checkpoint, test 409 under active tick lease, delete
        fastapi_app.dependency_overrides[get_current_tenant] = lambda: sandbox
        fastapi_app.dependency_overrides[get_current_admin] = lambda: sim_admin

        cp = create_checkpoint(db_session, sandbox.id, label="Guard CP")
        token = acquire_simulation_lease(db_session, session.id)
        assert token is not None
        try:
            assert client.post("/api/admin/simulation/checkpoints", json={}).status_code == 409
            assert (
                client.post(
                    f"/api/admin/simulation/checkpoints/{cp.id}/rewind", json={}
                ).status_code
                == 409
            )
        finally:
            release_simulation_lease(db_session, session.id, token)

        # 3. reset_sandbox_tenant resets Phase 2 session columns while preserving checkpoints
        session.replay_recorded_turns = True
        session.replay_script_json = {"+61491570001": {"recorded_turns": [{"turn": 1, "text": "hi"}]}}
        session.last_checkpoint_virtual_at = datetime(2026, 12, 24, 9, 30, tzinfo=timezone.utc)
        db_session.commit()

        reset_session = reset_sandbox_tenant(db_session, sandbox.id)
        assert reset_session.replay_recorded_turns is False
        assert reset_session.replay_script_json is None
        assert reset_session.last_checkpoint_virtual_at is None
        assert (
            db_session.query(SimulationCheckpoint).filter_by(id=cp.id).first() is not None
        )

        # Delete checkpoint via API
        r_del = client.delete(f"/api/admin/simulation/checkpoints/{cp.id}")
        assert r_del.status_code == 204
        assert db_session.query(SimulationCheckpoint).filter_by(id=cp.id).first() is None
    finally:
        fastapi_app.dependency_overrides.clear()
