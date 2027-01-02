"""Phase 8 PostgreSQL real-concurrency, rollback, lease-fencing, and full-day E2E tests.

Runs ONLY when ``PHASE8_PG_DATABASE_URL`` is set (e.g. pointing to an isolated
PostgreSQL database migrated to Alembic head ``x9b0c1d2e329``). Skips cleanly
when ``PHASE8_PG_DATABASE_URL`` is unset so default SQLite pytest runs remain fast
and isolated.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import os
import threading
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.state_machine import BookingStatus
from app.models.booking import Booking, ServiceMode
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.client import Client
from app.models.disruption import (
    BookingLifecycleCorrection,
    ClientCommitment,
    DisruptionCase,
    DisruptionPlan,
    OperatorScheduledAction,
)
from app.models.outbox import OutboxEvent
from app.models.provider import Provider
from app.models.notification import ReminderRule
from app.models.resource import Resource, ServiceResourceRequirement
from app.models.schedule import ProviderWorkDay
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_account import SmsAccount
from app.models.sms_arrival import SmsArrivalSession
from app.models.sms_conversation import SmsConversation
from app.models.sms_outbox import SmsOutboundJob
from app.models.tenant import Tenant
from app.models.user import User
from app.services.booking import BookingCommandService
from app.services.booking.booking_command_service import BookingConflictError
from app.services.booking.disruption_engine import (
    DisruptionConflictError,
    commit_disruption_plan,
    detect_or_update_disruption,
)
from app.services.booking.lifecycle_correction_service import record_lifecycle_correction
from app.services.booking.negotiation_service import (
    record_client_negotiation_response,
    request_downstream_eta_or_pushback,
)
from app.services.booking.operations_policy_service import upsert_policy
from app.services.booking.scheduled_action_service import (
    create_scheduled_action,
    process_due_scheduled_actions,
)
from app.services.sms.arrival_service import (
    create_arrival_session_for_booking,
    mark_customer_arrived,
)
from app.services.sms.booking_notification_service import process_due_booking_reminders

PHASE8_PG_DATABASE_URL = os.environ.get("PHASE8_PG_DATABASE_URL", "").strip()

pytestmark = pytest.mark.skipif(
    not PHASE8_PG_DATABASE_URL,
    reason="PHASE8_PG_DATABASE_URL is unset; skipping PostgreSQL Phase 8 suite.",
)


@pytest.fixture(scope="module")
def pg_session_factory():
    """Create a PostgreSQL engine with sufficient pool size for 20-thread contention."""
    engine = create_engine(
        PHASE8_PG_DATABASE_URL,
        pool_size=25,
        max_overflow=15,
        pool_pre_ping=True,
    )
    factory = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _seed_pg_env(
    db: Session,
    *,
    tag: str,
    buffer_before: int = 0,
    buffer_after: int = 0,
    with_second_provider: bool = False,
    with_shared_resource: bool = False,
    with_sms: bool = False,
):
    uid = f"{tag}-{uuid.uuid4().hex[:8]}"
    tenant = Tenant(
        name=f"SYNTHETIC {uid}",
        subdomain=uid,
        timezone="UTC",
        allow_in_call=True,
        allow_out_call=True,
        address="100 Macquarie St, Hobart TAS 7000",
        is_sandbox=False,
    )
    db.add(tenant)
    db.flush()

    owner = User(
        tenant_id=tenant.id,
        login=f"owner-{uid}",
        email=f"owner-{uid}@example.invalid",
        password_hash="synthetic-not-a-credential",
        role="owner",
        is_active=True,
    )
    provider = Provider(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Provider1 {uid}",
        active=True,
        allow_in_call=True,
        allow_out_call=True,
        in_call_address="100 Macquarie St, Hobart TAS 7000",
        ignore_company_hours=True,
    )
    service = Service(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Service {uid}",
        duration=60,
        price=120.0,
        active=True,
        allow_in_call=True,
        allow_out_call=False,
        buffer_before=buffer_before,
        buffer_after=buffer_after,
        outcall_buffer_before=0,
        outcall_buffer_after=0,
        deposit_amount=0.0,
    )
    client1 = Client(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Client1 {uid}",
        email=f"client1-{uid}@example.invalid",
        phone=f"+614{uuid.uuid4().int % 10**8:08d}",
        sms_consent=True,
        opted_out=False,
        active=True,
    )
    client2 = Client(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Client2 {uid}",
        email=f"client2-{uid}@example.invalid",
        phone=f"+614{uuid.uuid4().int % 10**8:08d}",
        sms_consent=True,
        opted_out=False,
        active=True,
    )
    db.add_all([owner, provider, service, client1, client2])
    db.flush()

    db.add(
        ServiceProvider(
            tenant_id=tenant.id,
            provider_id=provider.id,
            service_id=service.id,
        )
    )
    for wd in range(7):
        db.add(
            ProviderWorkDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                weekday=wd,
                is_working=True,
                start_time="08:00",
                end_time="22:00",
            )
        )

    provider2 = None
    if with_second_provider:
        provider2 = Provider(
            tenant_id=tenant.id,
            name=f"SYNTHETIC Provider2 {uid}",
            active=True,
            allow_in_call=True,
            allow_out_call=True,
            in_call_address="100 Macquarie St, Hobart TAS 7000",
            ignore_company_hours=True,
        )
        db.add(provider2)
        db.flush()
        db.add(
            ServiceProvider(
                tenant_id=tenant.id,
                provider_id=provider2.id,
                service_id=service.id,
            )
        )

    resource = None
    if with_shared_resource:
        resource = Resource(
            tenant_id=tenant.id,
            name=f"SYNTHETIC Room1 {uid}",
            type="treatment_room",
            capacity=1,
            active=True,
        )
        db.add(resource)
        db.flush()
        db.add(
            ServiceResourceRequirement(
                service_id=service.id,
                resource_type="treatment_room",
                quantity=1,
            )
        )

    sms_account = None
    conv1 = None
    conv2 = None
    if with_sms:
        sms_account = SmsAccount(
            tenant_id=tenant.id,
            provider_id=provider.id,
            transport_type="simulator",
            display_name=f"SYNTHETIC SMS {uid}",
            sender_address=f"+614{uuid.uuid4().int % 10**8:08d}",
            is_enabled=True,
        )
        db.add(sms_account)
        db.flush()
        conv1 = SmsConversation(
            tenant_id=tenant.id,
            sms_account_id=sms_account.id,
            client_id=client1.id,
            provider_id=provider.id,
            customer_address=client1.phone,
            state="auto-reply",
        )
        conv2 = SmsConversation(
            tenant_id=tenant.id,
            sms_account_id=sms_account.id,
            client_id=client2.id,
            provider_id=provider.id,
            customer_address=client2.phone,
            state="auto-reply",
        )
        db.add_all([conv1, conv2])
        db.flush()

    db.commit()
    return {
        "tenant": tenant,
        "owner": owner,
        "provider": provider,
        "provider2": provider2,
        "service": service,
        "client1": client1,
        "client2": client2,
        "resource": resource,
        "sms_account": sms_account,
        "conv1": conv1,
        "conv2": conv2,
    }


def test_t01_postgres_20_concurrent_threads_same_slot_exactly_one_wins(pg_session_factory):
    """T-01: 20 concurrent threads calling BookingCommandService.create_booking on PostgreSQL."""
    with pg_session_factory() as db:
        env = _seed_pg_env(db, tag="t01")
        tenant_id = env["tenant"].id
        provider_id = env["provider"].id
        service_id = env["service"].id
        client_id = env["client1"].id

    start_dt = (datetime.now(timezone.utc) + timedelta(days=3)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    end_dt = start_dt + timedelta(minutes=60)

    barrier = threading.Barrier(20)

    def _attempt(idx: int):
        with pg_session_factory() as worker_db:
            barrier.wait(timeout=15)
            try:
                booking = BookingCommandService.create_booking(
                    worker_db,
                    tenant_id=tenant_id,
                    client_id=client_id,
                    provider_id=provider_id,
                    service_id=service_id,
                    start_time=start_dt,
                    end_time=end_dt,
                    status=BookingStatus.CONFIRMED,
                    service_mode=ServiceMode.IN_CALL.value,
                    source=f"pg-t01-{idx}",
                )
                worker_db.commit()
                return ("ok", booking.id)
            except BookingConflictError as exc:
                worker_db.rollback()
                return ("conflict", exc.status_code)

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(_attempt, range(20)))

    successes = [r for r in results if r[0] == "ok"]
    conflicts = [r for r in results if r[0] == "conflict"]
    assert len(successes) == 1
    assert len(conflicts) == 19
    assert all(code == 409 for _, code in conflicts)

    with pg_session_factory() as verify_db:
        rows = (
            verify_db.query(Booking)
            .filter(
                Booking.tenant_id == tenant_id,
                Booking.provider_id == provider_id,
            )
            .all()
        )
        assert len(rows) == 1
        assert rows[0].id == successes[0][1]


def test_t02_postgres_two_providers_competing_for_exclusive_resource(pg_session_factory):
    """T-02: 2 providers competing concurrently for capacity-1 shared Resource on PostgreSQL."""
    with pg_session_factory() as db:
        env = _seed_pg_env(
            db,
            tag="t02",
            with_second_provider=True,
            with_shared_resource=True,
        )
        tenant_id = env["tenant"].id
        provider1_id = env["provider"].id
        provider2_id = env["provider2"].id
        service_id = env["service"].id
        client1_id = env["client1"].id
        client2_id = env["client2"].id

    start_dt = (datetime.now(timezone.utc) + timedelta(days=4)).replace(
        hour=14, minute=0, second=0, microsecond=0
    )
    end_dt = start_dt + timedelta(minutes=60)

    barrier = threading.Barrier(2)

    def _attempt(provider_id: int, client_id: int):
        with pg_session_factory() as worker_db:
            barrier.wait(timeout=10)
            try:
                booking = BookingCommandService.create_booking(
                    worker_db,
                    tenant_id=tenant_id,
                    client_id=client_id,
                    provider_id=provider_id,
                    service_id=service_id,
                    start_time=start_dt,
                    end_time=end_dt,
                    status=BookingStatus.CONFIRMED,
                    service_mode=ServiceMode.IN_CALL.value,
                    source="pg-t02",
                )
                worker_db.commit()
                return ("ok", booking.id)
            except BookingConflictError as exc:
                worker_db.rollback()
                return ("conflict", exc.status_code)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_attempt, provider1_id, client1_id)
        f2 = pool.submit(_attempt, provider2_id, client2_id)
        results = [f1.result(), f2.result()]

    successes = [r for r in results if r[0] == "ok"]
    conflicts = [r for r in results if r[0] == "conflict"]
    assert len(successes) == 1
    assert len(conflicts) == 1
    assert conflicts[0][1] == 409

    with pg_session_factory() as verify_db:
        rows = (
            verify_db.query(Booking)
            .filter(Booking.tenant_id == tenant_id)
            .all()
        )
        assert len(rows) == 1


def test_t34_postgres_commit_disruption_plan_rollback_on_collision(pg_session_factory):
    """T-34: Multi-booking commit_disruption_plan rollback on PostgreSQL collision."""
    with pg_session_factory() as db:
        env = _seed_pg_env(db, tag="t34")
        tenant = env["tenant"]
        provider = env["provider"]
        service = env["service"]
        client1 = env["client1"]
        client2 = env["client2"]

        upsert_policy(
            db,
            tenant_id=tenant.id,
            provider_id=provider.id,
            updates={
                "delay_intervention_threshold_minutes": 10,
                "max_auto_pushback_minutes": 120,
                "autonomy_level": "auto_reschedule_with_consent",
                "require_explicit_client_consent": False,
            },
        )

        day = (datetime.now(timezone.utc) + timedelta(days=5)).date()
        base = datetime(day.year, day.month, day.day, 9, 0, tzinfo=timezone.utc)

        # b1 overruns 09:00-10:00 -> actual_end_time 10:30
        b1 = BookingCommandService.create_booking(
            db,
            tenant_id=tenant.id,
            client_id=client1.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=base,
            end_time=base + timedelta(minutes=60),
            status=BookingStatus.IN_PROGRESS,
            source="pg-t34-b1",
        )
        b1.actual_end_time = base + timedelta(minutes=90)

        # b2: 10:00-11:00, b3: 11:00-12:00
        b2 = BookingCommandService.create_booking(
            db,
            tenant_id=tenant.id,
            client_id=client2.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=base + timedelta(minutes=60),
            end_time=base + timedelta(minutes=120),
            status=BookingStatus.CONFIRMED,
            source="pg-t34-b2",
        )
        b3 = BookingCommandService.create_booking(
            db,
            tenant_id=tenant.id,
            client_id=client1.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=base + timedelta(minutes=120),
            end_time=base + timedelta(minutes=180),
            status=BookingStatus.CONFIRMED,
            source="pg-t34-b3",
        )
        db.commit()

        case = detect_or_update_disruption(
            db,
            tenant_id=tenant.id,
            provider_id=provider.id,
            target_local_date=day,
            trigger_source="test_t34",
            now=base + timedelta(minutes=90),
        )
        assert case is not None
        db.commit()

        plan = (
            db.query(DisruptionPlan)
            .filter(DisruptionPlan.case_id == case.id, DisruptionPlan.feasible.is_(True))
            .order_by(DisruptionPlan.plan_version.desc())
            .first()
        )
        assert plan is not None
        assert len(plan.steps_json or []) >= 2

        b2_orig_start = b2.start_time
        b2_orig_ver = b2.version
        b3_orig_start = b3.start_time
        b3_orig_ver = b3.version

        # Insert an external colliding booking right after the last planned step's original end
        # (e.g. 12:15-13:15) so moving b3 into 11:30-12:30 collides after b2 is moved in-tx!
        last_step = sorted(plan.steps_json, key=lambda s: s["proposed_start"])[-1]
        collision_start = datetime.fromisoformat(last_step["proposed_end"]) - timedelta(minutes=15)
        BookingCommandService.create_booking(
            db,
            tenant_id=tenant.id,
            client_id=client2.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=collision_start,
            end_time=collision_start + timedelta(minutes=60),
            status=BookingStatus.CONFIRMED,
            source="pg-t34-collision",
        )
        db.commit()

        with pytest.raises((BookingConflictError, DisruptionConflictError)):
            commit_disruption_plan(
                db,
                tenant_id=tenant.id,
                case_id=case.id,
                expected_plan_version=plan.plan_version,
                plan_id=plan.id,
                actor_user_id=env["owner"].id,
            )
        db.rollback()

        db.expire_all()
        b2_after = db.query(Booking).filter(Booking.id == b2.id).one()
        b3_after = db.query(Booking).filter(Booking.id == b3.id).one()
        assert b2_after.start_time == b2_orig_start
        assert b2_after.version == b2_orig_ver
        assert b3_after.start_time == b3_orig_start
        assert b3_after.version == b3_orig_ver


def test_t37_postgres_stale_worker_lease_fencing_on_scheduled_actions(pg_session_factory):
    """T-37: Stale-worker lease fencing on OperatorScheduledAction in PostgreSQL."""
    with pg_session_factory() as db:
        env = _seed_pg_env(db, tag="t37")
        tenant = env["tenant"]
        provider = env["provider"]
        service = env["service"]
        client1 = env["client1"]
        owner = env["owner"]

        start_dt = (datetime.now(timezone.utc) + timedelta(days=6)).replace(
            hour=11, minute=0, second=0, microsecond=0
        )
        booking = BookingCommandService.create_booking(
            db,
            tenant_id=tenant.id,
            client_id=client1.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=start_dt,
            end_time=start_dt + timedelta(minutes=60),
            status=BookingStatus.CONFIRMED,
            source="pg-t37",
        )
        db.flush()

        now_create = datetime.now(timezone.utc)
        due_at = now_create + timedelta(seconds=60)
        action = create_scheduled_action(
            db,
            tenant_id=tenant.id,
            action_type="remind_operator",
            due_at=due_at,
            booking_id=booking.id,
            provider_id=provider.id,
            payload={"reason": "pg-lease-fence-test"},
            created_by_user_id=owner.id,
            idempotency_key=f"t37-{uuid.uuid4().hex[:8]}",
            now=now_create,
        )
        db.commit()
        action_id = action.id
        tenant_id = tenant.id

    # Simulate Worker 1 claiming the lease (with short 1s lease), then pausing while
    # Worker 2 reclaims the expired lease before Worker 1 executes.
    worker1_paused = threading.Event()
    worker2_done = threading.Event()
    original_lock_providers = __import__(
        "app.services.booking.scheduled_action_service", fromlist=["_lock_providers"]
    )._lock_providers

    def _pause_worker1_before_lock(db_sess, *, tenant_id, provider_ids):
        worker1_paused.set()
        worker2_done.wait(timeout=15)
        return original_lock_providers(db_sess, tenant_id=tenant_id, provider_ids=provider_ids)

    run_at = due_at + timedelta(seconds=10)

    def _run_worker1():
        with pg_session_factory() as w1_db:
            with patch(
                "app.services.booking.scheduled_action_service._lock_providers",
                side_effect=_pause_worker1_before_lock,
            ):
                return process_due_scheduled_actions(
                    w1_db,
                    now=run_at,
                    worker_id="worker-1-stale",
                    tenant_id=tenant_id,
                    lease_seconds=1,
                )

    with ThreadPoolExecutor(max_workers=1) as pool:
        fut1 = pool.submit(_run_worker1)
        assert worker1_paused.wait(timeout=10)

        # Advance logical clock past Worker 1's 1-second lease expiry, then reclaim from Worker 2
        with pg_session_factory() as w2_db:
            stats2 = process_due_scheduled_actions(
                w2_db,
                now=run_at + timedelta(seconds=5),
                worker_id="worker-2-reclaimer",
                tenant_id=tenant_id,
                lease_seconds=60,
            )
        worker2_done.set()
        stats1 = fut1.result(timeout=15)

    assert stats1["claimed"] == 1
    assert stats1["fenced"] == 1
    assert stats1["executed"] == 0
    assert stats2["claimed"] == 1
    assert stats2["executed"] + stats2["skipped"] == 1

    with pg_session_factory() as verify_db:
        final_action = (
            verify_db.query(OperatorScheduledAction)
            .filter(OperatorScheduledAction.id == action_id)
            .one()
        )
        assert final_action.status in {"executed", "skipped"}
        assert final_action.lease_token is None


def test_t60_postgres_full_day_synthetic_e2e(pg_session_factory):
    """T-60: Full-day synthetic E2E lifecycle on PostgreSQL."""
    with pg_session_factory() as db:
        env = _seed_pg_env(db, tag="t60", with_sms=True)
        tenant = env["tenant"]
        owner = env["owner"]
        provider = env["provider"]
        service = env["service"]
        client1 = env["client1"]
        client2 = env["client2"]

        upsert_policy(
            db,
            tenant_id=tenant.id,
            provider_id=provider.id,
            updates={
                "delay_intervention_threshold_minutes": 10,
                "max_auto_pushback_minutes": 120,
                "autonomy_level": "auto_notify",
                "eta_cooldown_minutes": 1,
            },
        )

        day = (datetime.now(timezone.utc) + timedelta(days=7)).date()
        base = datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone.utc)

        # 1. Create two bookings (12:00-13:00 and 13:00-14:00)
        b1 = BookingCommandService.create_booking(
            db,
            tenant_id=tenant.id,
            client_id=client1.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=base,
            end_time=base + timedelta(minutes=60),
            status=BookingStatus.CONFIRMED,
            service_mode=ServiceMode.IN_CALL.value,
            source="pg-t60-b1",
        )
        b2 = BookingCommandService.create_booking(
            db,
            tenant_id=tenant.id,
            client_id=client2.id,
            provider_id=provider.id,
            service_id=service.id,
            start_time=base + timedelta(minutes=60),
            end_time=base + timedelta(minutes=120),
            status=BookingStatus.CONFIRMED,
            service_mode=ServiceMode.IN_CALL.value,
            source="pg-t60-b2",
        )

        # 2. Enqueue reminder for b1
        rule = ReminderRule(
            tenant_id=tenant.id,
            name="SYNTHETIC 60m Reminder",
            channel="sms",
            event_type="booking.start",
            timing="before",
            offset_minutes=60,
            active=True,
        )
        db.add(rule)
        db.commit()

        reminder_stats = process_due_booking_reminders(
            db,
            now=base - timedelta(minutes=30),
            tenant_id=tenant.id,
        )
        assert reminder_stats["enqueued"] >= 1
        db.commit()

        # 3. Late ETA / overrun on b1 -> detect_or_update_disruption
        b1_locked = db.query(Booking).filter(Booking.id == b1.id).one()
        b1_locked.actual_end_time = base + timedelta(minutes=90)
        db.commit()

        case = detect_or_update_disruption(
            db,
            tenant_id=tenant.id,
            provider_id=provider.id,
            target_local_date=day,
            trigger_source="test_t60",
            now=base + timedelta(minutes=90),
        )
        assert case is not None
        db.commit()

        plan = (
            db.query(DisruptionPlan)
            .filter(DisruptionPlan.case_id == case.id)
            .order_by(DisruptionPlan.plan_version.desc())
            .first()
        )
        assert plan is not None

        # 4. Request downstream pushback offer for b2
        b2_step = next(s for s in (plan.steps_json or []) if s["booking_id"] == b2.id)
        commitment = request_downstream_eta_or_pushback(
            db,
            tenant_id=tenant.id,
            case_id=case.id,
            booking_id=b2.id,
            negotiation_type="pushback_offer",
            proposed_start=datetime.fromisoformat(b2_step["proposed_start"]),
            proposed_end=datetime.fromisoformat(b2_step["proposed_end"]),
            plan_version=plan.plan_version,
            operator_triggered=True,
            actor_user_id=owner.id,
            now=base + timedelta(minutes=90),
        )
        db.commit()

        # 5. Record client negotiation response (accept)
        neg_result = record_client_negotiation_response(
            db,
            tenant_id=tenant.id,
            case_id=case.id,
            commitment_id=commitment.id,
            outcome="accept",
            now=base + timedelta(minutes=91),
        )
        assert neg_result.commitment.status == "accepted"
        db.commit()

        # Re-query latest feasible plan after consent acceptance
        plan = (
            db.query(DisruptionPlan)
            .filter(DisruptionPlan.case_id == case.id, DisruptionPlan.feasible.is_(True))
            .order_by(DisruptionPlan.plan_version.desc())
            .first()
        )
        assert plan is not None

        # 6. Commit disruption plan
        committed_case = commit_disruption_plan(
            db,
            tenant_id=tenant.id,
            case_id=case.id,
            expected_plan_version=plan.plan_version,
            plan_id=plan.id,
            actor_user_id=owner.id,
        )
        assert committed_case.state == "resolved"
        db.commit()

        # 7. Mark customer arrived for b2 (at its new start window)
        b2_refreshed = db.query(Booking).filter(Booking.id == b2.id).one()
        b2_new_start = b2_refreshed.start_time
        arrival_inv = create_arrival_session_for_booking(
            db,
            tenant_id=tenant.id,
            booking_id=b2.id,
            conversation_id=env["conv2"].id,
            now=b2_new_start - timedelta(minutes=10),
        )
        db.commit()

        arrival_mut = mark_customer_arrived(
            db,
            arrival_inv.token,
            now=b2_new_start - timedelta(minutes=5),
            enforce_window=True,
            lock_for_update=True,
        )
        assert arrival_mut.scoped.session.status == "arrived"
        db.commit()

        # Start b2 (CONFIRMED -> IN_PROGRESS) and record actual_start_time correction
        b2_before_start = db.query(Booking).filter(Booking.id == b2.id).one()
        BookingCommandService.transition_status(
            db,
            tenant_id=tenant.id,
            booking_id=b2.id,
            target_status=BookingStatus.IN_PROGRESS,
            expected_version=b2_before_start.version,
            actor_user_id=owner.id,
            source="pg-t60-start",
        )
        db.commit()

        # 8. Record lifecycle correction (actual_start_time)
        corr_start = record_lifecycle_correction(
            db,
            tenant_id=tenant.id,
            booking_id=b2.id,
            field_name="actual_start_time",
            corrected_value=b2_new_start + timedelta(minutes=2),
            reason="Verified room entry on PostgreSQL E2E",
            idempotency_key=f"t60-start-{uuid.uuid4().hex[:8]}",
            actor_user_id=owner.id,
            now=b2_new_start + timedelta(minutes=3),
        )
        db.commit()

        # 9. Complete b2 + retrospective actual_end_time correction
        b2_before_complete = db.query(Booking).filter(Booking.id == b2.id).one()
        BookingCommandService.transition_status(
            db,
            tenant_id=tenant.id,
            booking_id=b2.id,
            target_status=BookingStatus.COMPLETED,
            expected_version=b2_before_complete.version,
            actor_user_id=owner.id,
            source="pg-t60-complete",
        )
        db.commit()

        corr_end = record_lifecycle_correction(
            db,
            tenant_id=tenant.id,
            booking_id=b2.id,
            field_name="actual_end_time",
            corrected_value=b2_new_start + timedelta(minutes=68),
            reason="Retrospective 8-minute overrun logged",
            idempotency_key=f"t60-end-{uuid.uuid4().hex[:8]}",
            actor_user_id=owner.id,
            now=b2_new_start + timedelta(minutes=70),
        )
        db.commit()

        # 10. Verify versions, allocations, commitments, outbox events, and lifecycle corrections
        b2_final = db.query(Booking).filter(Booking.id == b2.id).one()
        assert b2_final.status == BookingStatus.COMPLETED
        assert b2_final.version >= 4  # create -> reschedule -> in_progress -> start_corr -> completed -> end_corr

        allocs = (
            db.query(BookingSlotAllocation)
            .filter(BookingSlotAllocation.booking_id == b2.id)
            .all()
        )
        assert len(allocs) >= 1
        assert all(a.slot_start >= b2_new_start for a in allocs)

        commitments = (
            db.query(ClientCommitment)
            .filter(
                ClientCommitment.tenant_id == tenant.id,
                ClientCommitment.booking_id == b2.id,
            )
            .all()
        )
        assert len(commitments) == 1
        assert commitments[0].status == "accepted"

        outbox_rows = (
            db.query(OutboxEvent)
            .filter(OutboxEvent.tenant_id == tenant.id)
            .all()
        )
        assert len(outbox_rows) >= 3
        outbox_types = {r.type for r in outbox_rows}
        assert {
            "booking.created",
            "booking.rescheduled",
            "booking.in_progress",
            "booking.completed",
            "booking.lifecycle_corrected",
        }.issubset(outbox_types)

        corrections = (
            db.query(BookingLifecycleCorrection)
            .filter(
                BookingLifecycleCorrection.tenant_id == tenant.id,
                BookingLifecycleCorrection.booking_id == b2.id,
            )
            .order_by(BookingLifecycleCorrection.id.asc())
            .all()
        )
        assert [c.id for c in corrections] == [corr_start.id, corr_end.id]
        assert [c.field_name for c in corrections] == ["actual_start_time", "actual_end_time"]

        sms_jobs = (
            db.query(SmsOutboundJob)
            .filter(SmsOutboundJob.tenant_id == tenant.id)
            .all()
        )
        assert len(sms_jobs) >= 1
