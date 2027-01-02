"""Phase 4 verification tests: Multi-Booking Disruption Engine & Versioned Operations Policy."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, inspect
from sqlalchemy.exc import IntegrityError

from app.core.security import create_access_token
from app.core.state_machine import BookingStatus
from app.models.appointment_workflow import AppointmentWorkflowCase
from app.models.booking import Booking, ServiceMode
from app.models.booking_slot_allocation import BookingSlotAllocation
from app.models.client import Client
from app.models.disruption import (
    BookingOperationsPolicy,
    DisruptionCase,
    DisruptionParticipant,
    DisruptionPlan,
)
from app.models.outbox import BookingEvent, OutboxEvent
from app.models.provider import Provider
from app.models.resource import Resource, ServiceResourceRequirement
from app.models.schedule import BlockedTime, ProviderWorkDay
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.itinerary import ItineraryConflict, ItineraryRecalculationResult
from app.services.booking import BookingCommandService
from app.services.booking.disruption_engine import (
    DisruptionAuthorityError,
    DisruptionConflictError,
    commit_disruption_plan,
    detect_or_update_disruption,
    evaluate_and_rank_candidate_plans,
    pause_disruption_case,
    preview_disruption_impact,
    resume_disruption_case,
)
from app.services.booking.operations_policy_service import (
    CONSERVATIVE_POLICY_DEFAULTS,
    PolicyNotFoundError,
    PolicyValidationError,
    get_effective_policy,
    upsert_policy,
)
from app.services.booking.schedule_projection_service import project_provider_schedule


def _auth_headers(tenant: Tenant, user: User) -> dict[str, str]:
    return {
        "X-Tenant": tenant.subdomain,
        "X-Token": create_access_token({"sub": str(user.id)}),
    }


def _seed_env(
    db_session,
    *,
    subdomain: str,
    tz: str = "UTC",
    buffer_before: int = 0,
    buffer_after: int = 0,
):
    tenant = Tenant(
        name=f"SYNTHETIC {subdomain}",
        subdomain=subdomain,
        timezone=tz,
        allow_in_call=True,
        allow_out_call=True,
        address="100 Macquarie St, Hobart TAS 7000",
    )
    db_session.add(tenant)
    db_session.flush()

    owner = User(
        tenant_id=tenant.id,
        login=f"owner-{subdomain}",
        email=f"owner-{subdomain}@example.com",
        password_hash="x",
        role="owner",
        is_active=True,
    )
    provider = Provider(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Provider {subdomain}",
        active=True,
        allow_in_call=True,
        allow_out_call=True,
        in_call_address="100 Macquarie St, Hobart TAS 7000",
        ignore_company_hours=True,
    )
    service = Service(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Service {subdomain}",
        duration=60,
        price=150.0,
        active=True,
        allow_in_call=True,
        allow_out_call=True,
        buffer_before=buffer_before,
        buffer_after=buffer_after,
        outcall_buffer_before=15,
        outcall_buffer_after=15,
        deposit_amount=0.0,
    )
    client = Client(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Client {subdomain}",
        phone="0411222333",
        active=True,
    )
    db_session.add_all([owner, provider, service, client])
    db_session.flush()

    provider_user = User(
        tenant_id=tenant.id,
        provider_id=provider.id,
        login=f"prov-{subdomain}",
        email=f"prov-{subdomain}@example.com",
        password_hash="x",
        role="provider",
        is_active=True,
    )
    db_session.add(provider_user)
    db_session.add(
        ServiceProvider(
            tenant_id=tenant.id, provider_id=provider.id, service_id=service.id
        )
    )
    for wd in range(7):
        db_session.add(
            ProviderWorkDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                weekday=wd,
                is_working=True,
                start_time="08:00",
                end_time="20:00",
            )
        )
    db_session.commit()
    return {
        "tenant": tenant,
        "owner": owner,
        "provider_user": provider_user,
        "provider": provider,
        "service": service,
        "client": client,
    }


def _make_booking(
    db_session,
    *,
    env: dict,
    start_dt: datetime,
    end_dt: datetime,
    status: BookingStatus = BookingStatus.CONFIRMED,
    actual_end_time: datetime | None = None,
) -> Booking:
    b = BookingCommandService.create_booking(
        db_session,
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=start_dt,
        end_time=end_dt,
        status=status,
        service_mode=ServiceMode.IN_CALL.value,
        source="test",
    )
    if actual_end_time is not None:
        b.actual_end_time = actual_end_time
    db_session.commit()
    db_session.refresh(b)
    return b


def test_alembic_v7f8a9b0c127_up_down_and_partial_unique_indexes(tmp_path, monkeypatch):
    """Verify u6e7f8a9b026 <-> v7f8a9b0c127 up/down parity and partial unique indexes."""
    from app.core.config import settings
    from app.db.database import Base

    db_file = tmp_path / "alembic_p4.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setattr(settings, "DATABASE_URL", db_url)
    eng = create_engine(db_url)
    phase4_tables = {
        "booking_operations_policies",
        "disruption_cases",
        "disruption_participants",
        "disruption_plans",
        "client_commitments",
        "booking_lifecycle_corrections",
        "operator_scheduled_actions",
    }
    Base.metadata.create_all(
        eng,
        tables=[t for t in Base.metadata.sorted_tables if t.name not in phase4_tables],
    )
    cfg = AlembicConfig(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", db_url)

    alembic_command.stamp(cfg, "u6e7f8a9b026")
    alembic_command.upgrade(cfg, "v7f8a9b0c127")
    insp = inspect(eng)
    tables = set(insp.get_table_names())
    assert {
        "booking_operations_policies",
        "disruption_cases",
        "disruption_participants",
        "disruption_plans",
    }.issubset(tables)

    policy_indexes = {idx["name"] for idx in insp.get_indexes("booking_operations_policies")}
    assert "uq_booking_ops_policy_tenant_default" in policy_indexes
    assert "uq_booking_ops_policy_tenant_provider" in policy_indexes

    case_indexes = {idx["name"] for idx in insp.get_indexes("disruption_cases")}
    assert "uq_disruption_cases_active_provider_day" in case_indexes

    alembic_command.downgrade(cfg, "u6e7f8a9b026")
    insp_after = inspect(eng)
    tables_after = set(insp_after.get_table_names())
    assert "booking_operations_policies" not in tables_after
    assert "disruption_cases" not in tables_after
    assert "disruption_participants" not in tables_after
    assert "disruption_plans" not in tables_after

    alembic_command.upgrade(cfg, "v7f8a9b0c127")
    eng.dispose()


def test_policy_resolution_provider_null_uniqueness_and_validation(db_session):
    """Verify stack defaults, tenant default, provider override, NULL uniqueness, and validation."""
    env = _seed_env(db_session, subdomain="p4-pol")
    tenant = env["tenant"]
    provider = env["provider"]

    eff = get_effective_policy(db_session, tenant_id=tenant.id, provider_id=provider.id)
    assert eff.source == "stack_default"
    assert eff.policy_version == 0
    assert eff.autonomy_level == CONSERVATIVE_POLICY_DEFAULTS["autonomy_level"]
    assert eff.delay_intervention_threshold_minutes == 15
    assert eff.delay_threshold_strict_gt is True

    # Two tenant-default rows (provider_id=NULL) must be rejected by partial unique index
    db_session.add(BookingOperationsPolicy(tenant_id=tenant.id, provider_id=None))
    db_session.flush()
    with pytest.raises(IntegrityError):
        with db_session.begin_nested():
            db_session.add(BookingOperationsPolicy(tenant_id=tenant.id, provider_id=None))
            db_session.flush()

    # Upsert bumps policy_version and emits OutboxEvent
    t_pol = upsert_policy(
        db_session,
        tenant_id=tenant.id,
        provider_id=None,
        updates={"autonomy_level": "propose", "max_auto_pushback_minutes": 45},
        actor_user_id=env["owner"].id,
    )
    assert t_pol.policy_version == 2

    eff_t = get_effective_policy(db_session, tenant_id=tenant.id, provider_id=provider.id)
    assert eff_t.source == "tenant_default"
    assert eff_t.autonomy_level == "propose"
    assert eff_t.max_auto_pushback_minutes == 45

    # Provider override takes precedence
    upsert_policy(
        db_session,
        tenant_id=tenant.id,
        provider_id=provider.id,
        updates={"autonomy_level": "auto_reschedule_with_consent"},
        actor_user_id=env["owner"].id,
    )
    eff_p = get_effective_policy(db_session, tenant_id=tenant.id, provider_id=provider.id)
    assert eff_p.source == "provider_override"
    assert eff_p.autonomy_level == "auto_reschedule_with_consent"
    assert eff_p.policy_version == 1

    # Validation & cross-tenant provider rejection
    with pytest.raises(PolicyValidationError):
        upsert_policy(
            db_session,
            tenant_id=tenant.id,
            updates={"autonomy_level": "yolo"},
        )
    with pytest.raises(PolicyValidationError):
        upsert_policy(
            db_session,
            tenant_id=tenant.id,
            updates={"delay_intervention_threshold_minutes": True},
        )
    with pytest.raises(PolicyNotFoundError):
        upsert_policy(
            db_session,
            tenant_id=tenant.id,
            provider_id=999999,
            updates={"autonomy_level": "observe"},
        )


def test_t03_delay_threshold_boundary_14_15_16(db_session):
    """T-03: 14m and 15m do not trigger when strict_gt=True; 16m triggers; 15m triggers when strict_gt=False."""
    env = _seed_env(db_session, subdomain="p4-t03")
    d = date(2027, 2, 10)
    b1 = _make_booking(
        db_session,
        env=env,
        start_dt=datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 10, 10, 0, tzinfo=timezone.utc),
        status=BookingStatus.IN_PROGRESS,
        actual_end_time=datetime(2027, 2, 10, 10, 14, tzinfo=timezone.utc),
    )
    _make_booking(
        db_session,
        env=env,
        start_dt=datetime(2027, 2, 10, 10, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 10, 11, 0, tzinfo=timezone.utc),
    )

    # 14m -> None
    assert (
        detect_or_update_disruption(
            db_session,
            tenant_id=env["tenant"].id,
            provider_id=env["provider"].id,
            target_local_date=d,
            trigger_source="test_14m",
        )
        is None
    )

    # 15m with strict_gt=True -> None
    b1.actual_end_time = datetime(2027, 2, 10, 10, 15, tzinfo=timezone.utc)
    db_session.commit()
    assert (
        detect_or_update_disruption(
            db_session,
            tenant_id=env["tenant"].id,
            provider_id=env["provider"].id,
            target_local_date=d,
            trigger_source="test_15m_strict",
        )
        is None
    )

    # 15m with strict_gt=False -> triggers!
    upsert_policy(
        db_session,
        tenant_id=env["tenant"].id,
        updates={"delay_threshold_strict_gt": False},
    )
    db_session.commit()
    case_15 = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=d,
        trigger_source="test_15m_nonstrict",
    )
    assert case_15 is not None

    # Restore strict_gt=True and test 16m -> triggers!
    case_15.state = "closed"
    upsert_policy(
        db_session,
        tenant_id=env["tenant"].id,
        updates={"delay_threshold_strict_gt": True},
    )
    b1.actual_end_time = datetime(2027, 2, 10, 10, 16, tzinfo=timezone.utc)
    db_session.commit()
    case_16 = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=d,
        trigger_source="test_16m",
    )
    assert case_16 is not None
    assert case_16.id != case_15.id


def test_t07_t09_converging_disruptions_merge_and_max_depth_escalation(db_session):
    """T-07 & T-09: Converging disruptions merge into one active case; exceeding max_affected_bookings escalates."""
    env = _seed_env(db_session, subdomain="p4-t07")
    upsert_policy(
        db_session,
        tenant_id=env["tenant"].id,
        updates={
            "autonomy_level": "propose",
            "max_affected_bookings": 2,
            "max_auto_pushback_minutes": 45,
        },
    )
    d = date(2027, 2, 11)
    b1 = _make_booking(
        db_session,
        env=env,
        start_dt=datetime(2027, 2, 11, 9, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 11, 10, 0, tzinfo=timezone.utc),
        status=BookingStatus.IN_PROGRESS,
        actual_end_time=datetime(2027, 2, 11, 10, 20, tzinfo=timezone.utc),
    )
    _make_booking(
        db_session,
        env=env,
        start_dt=datetime(2027, 2, 11, 10, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 11, 11, 0, tzinfo=timezone.utc),
    )

    c1 = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=d,
        trigger_source="overrun_1",
    )
    db_session.commit()
    assert c1 is not None
    assert c1.state == "awaiting_consent"

    # Second converging disruption on same provider/day merges into c1
    b1.actual_end_time = datetime(2027, 2, 11, 10, 25, tzinfo=timezone.utc)
    db_session.commit()
    c2 = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=d,
        trigger_source="overrun_2",
    )
    db_session.commit()
    assert c2.id == c1.id
    assert len(c2.plans) == 2

    # Add two more back-to-back bookings -> 3 downstream affected > max_affected_bookings(2) -> escalated
    _make_booking(
        db_session,
        env=env,
        start_dt=datetime(2027, 2, 11, 11, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 11, 12, 0, tzinfo=timezone.utc),
    )
    _make_booking(
        db_session,
        env=env,
        start_dt=datetime(2027, 2, 11, 12, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 11, 13, 0, tzinfo=timezone.utc),
    )
    c3 = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=d,
        trigger_source="overrun_3",
    )
    db_session.commit()
    assert c3.id == c1.id
    assert c3.state == "escalated"
    assert c3.escalation_reason == "exceeds_max_affected_bookings"


def test_t34_t53_atomic_multi_booking_commit_and_rollback_on_collision(db_session):
    """T-34 & T-53: Swap-safe multi-booking commit updates slots/resources/outbox; collision rolls back atomically."""
    env = _seed_env(db_session, subdomain="p4-t34")
    room = Resource(
        tenant_id=env["tenant"].id,
        name="Room 1",
        type="room",
        capacity=1,
        active=True,
    )
    db_session.add(room)
    db_session.flush()
    db_session.add(
        ServiceResourceRequirement(
            service_id=env["service"].id, resource_type="room", quantity=1
        )
    )
    upsert_policy(
        db_session,
        tenant_id=env["tenant"].id,
        updates={
            "autonomy_level": "auto_reschedule_with_consent",
            "max_auto_pushback_minutes": 45,
            "max_affected_bookings": 3,
        },
    )
    db_session.commit()

    d = date(2027, 2, 12)
    b1 = BookingCommandService.create_booking(
        db_session,
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime(2027, 2, 12, 9, 0),
        end_time=datetime(2027, 2, 12, 10, 0),
        status=BookingStatus.IN_PROGRESS,
        service_mode=ServiceMode.IN_CALL.value,
        source="test",
    )
    b1.actual_end_time = datetime(2027, 2, 12, 10, 30)
    b2 = BookingCommandService.create_booking(
        db_session,
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime(2027, 2, 12, 10, 0),
        end_time=datetime(2027, 2, 12, 11, 0),
        status=BookingStatus.CONFIRMED,
        service_mode=ServiceMode.IN_CALL.value,
        source="test",
    )
    b3 = BookingCommandService.create_booking(
        db_session,
        tenant_id=env["tenant"].id,
        client_id=env["client"].id,
        provider_id=env["provider"].id,
        service_id=env["service"].id,
        start_time=datetime(2027, 2, 12, 11, 0),
        end_time=datetime(2027, 2, 12, 12, 0),
        status=BookingStatus.CONFIRMED,
        service_mode=ServiceMode.IN_CALL.value,
        source="test",
    )
    db_session.commit()

    wf_case = AppointmentWorkflowCase(
        tenant_id=env["tenant"].id,
        booking_id=b2.id,
        provider_id=env["provider"].id,
        client_id=env["client"].id,
        state="monitoring",
    )
    db_session.add(wf_case)
    db_session.commit()

    case = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=d,
        trigger_source="cascade_test",
    )
    db_session.commit()
    assert case is not None

    # Grant consent for b2 and b3, and mark latest plan feasible
    for part in case.participants:
        if part.booking_id in (b2.id, b3.id):
            part.consent_status = "granted"
    latest_plan = case.plans[0]
    latest_plan.hard_constraint_violations_json = []
    latest_plan.feasible = True
    db_session.commit()

    # T-53: Simulate itinerary conflict during Phase C -> must roll back atomically!
    b2_orig_start = b2.start_time
    b2_orig_ver = b2.version
    conflict_res = ItineraryRecalculationResult(
        provider_id=env["provider"].id,
        target_date=d.isoformat(),
        conflicts=[
            ItineraryConflict(
                booking_id=b2.id,
                provider_id=env["provider"].id,
                target_date=d.isoformat(),
                conflict_type="SHIFT_OVERRUN",
                reason="Simulated post-move conflict",
            )
        ],
        has_conflicts=True,
    )
    with patch(
        "app.services.booking.disruption_engine.recalculate_provider_itinerary",
        return_value=conflict_res,
    ):
        with pytest.raises(DisruptionConflictError):
            commit_disruption_plan(
                db_session,
                tenant_id=env["tenant"].id,
                case_id=case.id,
                expected_plan_version=latest_plan.plan_version,
                is_autonomous=True,
            )
    db_session.rollback()
    db_session.refresh(b2)
    assert b2.start_time == b2_orig_start
    assert b2.version == b2_orig_ver

    # Now commit cleanly without mock conflict (b2 moves into b3's old 11:00 slot!)
    committed = commit_disruption_plan(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        expected_plan_version=latest_plan.plan_version,
        is_autonomous=True,
    )
    db_session.commit()
    assert committed.state == "resolved"

    db_session.refresh(b2)
    db_session.refresh(b3)
    db_session.refresh(wf_case)
    assert b2.start_time.replace(tzinfo=timezone.utc) == datetime(2027, 2, 12, 10, 30, tzinfo=timezone.utc)
    assert b3.start_time.replace(tzinfo=timezone.utc) == datetime(2027, 2, 12, 11, 30, tzinfo=timezone.utc)
    assert b2.version == b2_orig_ver + 1
    assert wf_case.next_check_at.replace(tzinfo=timezone.utc) == datetime(2027, 2, 12, 10, 30, tzinfo=timezone.utc)

    outbox_rescheduled = (
        db_session.query(OutboxEvent)
        .filter(
            OutboxEvent.tenant_id == env["tenant"].id,
            OutboxEvent.type == "booking.rescheduled",
        )
        .count()
    )
    assert outbox_rescheduled == 2


def test_t49_t50_t52_policy_invalidation_pause_resume_preview_and_observe_guard(db_session):
    """T-49, T-50, T-52, and observe autonomy fail-closed guard."""
    env = _seed_env(db_session, subdomain="p4-t49")
    d = date(2027, 2, 13)
    b1 = _make_booking(
        db_session,
        env=env,
        start_dt=datetime(2027, 2, 13, 9, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 13, 10, 0, tzinfo=timezone.utc),
        status=BookingStatus.IN_PROGRESS,
        actual_end_time=datetime(2027, 2, 13, 10, 20, tzinfo=timezone.utc),
    )
    b2 = _make_booking(
        db_session,
        env=env,
        start_dt=datetime(2027, 2, 13, 10, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 13, 11, 0, tzinfo=timezone.utc),
    )

    # T-52: preview_disruption_impact is strictly read-only even with simulated delay
    preview = preview_disruption_impact(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=d,
        trigger_booking_id=b1.id,
        simulated_delay_minutes=20,
    )
    assert preview["total_predicted_wait_minutes"] >= 20
    assert db_session.query(DisruptionCase).filter(DisruptionCase.tenant_id == env["tenant"].id).count() == 0
    db_session.refresh(b1)
    assert b1.actual_end_time.replace(tzinfo=timezone.utc) == datetime(2027, 2, 13, 10, 20, tzinfo=timezone.utc)

    # Stack default autonomy_level="observe" -> autonomous commit raises DisruptionAuthorityError
    case = detect_or_update_disruption(
        db_session,
        tenant_id=env["tenant"].id,
        provider_id=env["provider"].id,
        target_local_date=d,
        trigger_source="observe_test",
    )
    db_session.commit()
    plan = case.plans[0]
    plan.feasible = True
    plan.hard_constraint_violations_json = []
    db_session.commit()

    with pytest.raises(DisruptionAuthorityError):
        commit_disruption_plan(
            db_session,
            tenant_id=env["tenant"].id,
            case_id=case.id,
            expected_plan_version=plan.plan_version,
            is_autonomous=True,
        )

    # T-49: Policy update bumps policy_version and invalidates stale case plan
    upsert_policy(
        db_session,
        tenant_id=env["tenant"].id,
        updates={"autonomy_level": "auto_reschedule_with_consent"},
    )
    db_session.commit()
    with pytest.raises(DisruptionConflictError):
        commit_disruption_plan(
            db_session,
            tenant_id=env["tenant"].id,
            case_id=case.id,
            expected_plan_version=plan.plan_version,
            is_autonomous=True,
        )

    # T-50: Pause and resume refreshes live state (and auto-resolves if disruption cleared)
    paused = pause_disruption_case(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
        actor_user_id=env["owner"].id,
    )
    db_session.commit()
    assert paused.state == "paused"

    # Clear disruption while paused
    b1.actual_end_time = datetime(2027, 2, 13, 10, 0, tzinfo=timezone.utc)
    db_session.commit()
    resumed = resume_disruption_case(
        db_session,
        tenant_id=env["tenant"].id,
        case_id=case.id,
    )
    db_session.commit()
    assert resumed.state == "resolved"


def test_booking_operations_api_rbac_tenant_isolation_and_workflow(client, db_session):
    """Verify /api/admin/booking-operations/* RBAC, cross-tenant 404s, preview, and actions."""
    env_a = _seed_env(db_session, subdomain="p4-api-a")
    env_b = _seed_env(db_session, subdomain="p4-api-b")

    owner_headers_a = _auth_headers(env_a["tenant"], env_a["owner"])
    prov_headers_a = _auth_headers(env_a["tenant"], env_a["provider_user"])

    # Provider role rejected with 403
    res_rbac = client.get("/api/admin/booking-operations/policy", headers=prov_headers_a)
    assert res_rbac.status_code == 403

    # Cross-tenant provider_id rejected with 404
    res_cross = client.get(
        f"/api/admin/booking-operations/policy?provider_id={env_b['provider'].id}",
        headers=owner_headers_a,
    )
    assert res_cross.status_code == 404

    # GET & PUT policy
    res_get = client.get("/api/admin/booking-operations/policy", headers=owner_headers_a)
    assert res_get.status_code == 200
    assert res_get.json()["source"] == "stack_default"

    res_put = client.put(
        "/api/admin/booking-operations/policy",
        headers=owner_headers_a,
        json={"autonomy_level": "propose", "max_auto_pushback_minutes": 45},
    )
    assert res_put.status_code == 200
    assert res_put.json()["policy_version"] == 1
    assert res_put.json()["autonomy_level"] == "propose"

    # Invalid enum -> 422
    res_bad = client.put(
        "/api/admin/booking-operations/policy",
        headers=owner_headers_a,
        json={"autonomy_level": "invalid_mode"},
    )
    assert res_bad.status_code == 422

    # Seed disruption & test preview + actions
    d = date(2027, 2, 14)
    b1 = _make_booking(
        db_session,
        env=env_a,
        start_dt=datetime(2027, 2, 14, 9, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 14, 10, 0, tzinfo=timezone.utc),
        status=BookingStatus.IN_PROGRESS,
        actual_end_time=datetime(2027, 2, 14, 10, 20, tzinfo=timezone.utc),
    )
    b2 = _make_booking(
        db_session,
        env=env_a,
        start_dt=datetime(2027, 2, 14, 10, 0, tzinfo=timezone.utc),
        end_dt=datetime(2027, 2, 14, 11, 0, tzinfo=timezone.utc),
    )

    res_prev = client.post(
        "/api/admin/booking-operations/disruptions/preview",
        headers=owner_headers_a,
        json={
            "provider_id": env_a["provider"].id,
            "target_local_date": d.isoformat(),
            "trigger_booking_id": b1.id,
            "simulated_delay_minutes": 10,
        },
    )
    assert res_prev.status_code == 200
    assert b2.id in res_prev.json()["disrupted_booking_ids"]

    # Cross-tenant preview -> 404
    res_prev_cross = client.post(
        "/api/admin/booking-operations/disruptions/preview",
        headers=owner_headers_a,
        json={
            "provider_id": env_b["provider"].id,
            "target_local_date": d.isoformat(),
        },
    )
    assert res_prev_cross.status_code == 404

    case = detect_or_update_disruption(
        db_session,
        tenant_id=env_a["tenant"].id,
        provider_id=env_a["provider"].id,
        target_local_date=d,
        trigger_source="api_test",
    )
    db_session.commit()

    res_list = client.get("/api/admin/booking-operations/disruptions", headers=owner_headers_a)
    assert res_list.status_code == 200
    assert res_list.json()["total"] == 1

    res_detail = client.get(
        f"/api/admin/booking-operations/disruptions/{case.id}",
        headers=owner_headers_a,
    )
    assert res_detail.status_code == 200
    plan_ver = res_detail.json()["plans"][0]["plan_version"]

    # Approve with consent_updates
    res_approve = client.post(
        f"/api/admin/booking-operations/disruptions/{case.id}/actions",
        headers=owner_headers_a,
        json={
            "action": "approve",
            "expected_plan_version": plan_ver,
            "consent_updates": [
                {
                    "booking_id": b2.id,
                    "consent_status": "granted",
                    "consent_evidence_ref": "sms:123",
                }
            ],
        },
    )
    assert res_approve.status_code == 200
    assert res_approve.json()["state"] == "resolved"
