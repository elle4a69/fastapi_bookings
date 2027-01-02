"""Phase 7 verification tests: Business Assistant booking_operations tools & voice schema preservation."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from app.core.state_machine import BookingStatus
from app.models.booking import Booking, ServiceMode
from app.models.client import Client
from app.models.disruption import (
    BookingLifecycleCorrection,
    DisruptionCase,
    OperatorScheduledAction,
)
from app.models.provider import Provider
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.tenant import Tenant
from app.models.user import User
from app.services.business_assistant.adapters import BusinessAssistantReadAdapters
from app.services.business_assistant.tool_registry import (
    ALL_BUSINESS_ASSISTANT_TOOLS,
    ALL_TOOL_PACKS,
    BOOKING_OPERATIONS_TOOLS,
    VOICE_BUSINESS_ASSISTANT_TOOLS,
    BusinessAssistantToolRegistry,
)


def _seed_phase7_env(db_session, *, subdomain: str):
    tenant = Tenant(
        name=f"SYNTHETIC {subdomain}",
        subdomain=subdomain,
        timezone="UTC",
        allow_in_call=True,
        allow_out_call=True,
        address="100 Macquarie St, Hobart TAS 7000",
    )
    db_session.add(tenant)
    db_session.flush()

    owner = User(
        tenant_id=tenant.id,
        login=f"owner_{subdomain}",
        password_hash="synthetic-not-a-credential",
        role="owner",
        is_active=True,
    )
    provider_user = User(
        tenant_id=tenant.id,
        login=f"provider_{subdomain}",
        password_hash="synthetic-not-a-credential",
        role="provider",
        is_active=True,
    )
    client_user = User(
        tenant_id=tenant.id,
        login=f"client_{subdomain}",
        password_hash="synthetic-not-a-credential",
        role="client",
        is_active=True,
    )
    provider = Provider(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Provider {subdomain}",
        active=True,
        in_call_address="100 Macquarie St, Hobart TAS 7000",
        weekly_schedule={
            "monday": {"enabled": True, "start": "08:00", "end": "18:00"},
            "tuesday": {"enabled": True, "start": "08:00", "end": "18:00"},
            "wednesday": {"enabled": True, "start": "08:00", "end": "18:00"},
            "thursday": {"enabled": True, "start": "08:00", "end": "18:00"},
            "friday": {"enabled": True, "start": "08:00", "end": "18:00"},
            "saturday": {"enabled": True, "start": "08:00", "end": "18:00"},
            "sunday": {"enabled": True, "start": "08:00", "end": "18:00"},
        },
    )
    service = Service(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Service {subdomain}",
        duration=60,
        price=150.0,
        active=True,
        allow_in_call=True,
        allow_out_call=True,
        buffer_before=0,
        buffer_after=0,
    )
    client = Client(
        tenant_id=tenant.id,
        name=f"SYNTHETIC Client {subdomain}",
        phone="+61400000777",
        email=f"synthetic_{subdomain}@example.invalid",
    )
    db_session.add_all([owner, provider_user, client_user, provider, service, client])
    db_session.flush()

    db_session.add(
        ServiceProvider(tenant_id=tenant.id, service_id=service.id, provider_id=provider.id)
    )
    db_session.flush()

    start_dt = datetime.now(timezone.utc).replace(hour=10, minute=0, second=0, microsecond=0) + timedelta(days=1)
    booking = Booking(
        tenant_id=tenant.id,
        provider_id=provider.id,
        service_id=service.id,
        client_id=client.id,
        start_time=start_dt,
        end_time=start_dt + timedelta(minutes=60),
        status=BookingStatus.CONFIRMED,
        service_mode=ServiceMode.IN_CALL,
        version=1,
    )
    db_session.add(booking)
    db_session.commit()
    return tenant, owner, provider_user, client_user, provider, service, client, booking


def _registry(db_session, *, tenant_id: int, user_id: int | None) -> BusinessAssistantToolRegistry:
    adapters = BusinessAssistantReadAdapters(db_session, tenant_id, user_id)
    return BusinessAssistantToolRegistry(adapters, packs=ALL_TOOL_PACKS)


def test_booking_operations_pack_registered_and_voice_schema_preserved():
    assert "booking_operations" in ALL_TOOL_PACKS
    op_names = {t["function"]["name"] for t in BOOKING_OPERATIONS_TOOLS}
    assert op_names == {
        "get_today_operations_snapshot",
        "list_active_disruptions",
        "preview_disruption_impact",
        "schedule_operator_action",
        "record_lifecycle_correction",
    }
    all_names = {t["function"]["name"] for t in ALL_BUSINESS_ASSISTANT_TOOLS}
    assert op_names.issubset(all_names)
    assert len(VOICE_BUSINESS_ASSISTANT_TOOLS) == 16
    voice_names = {t["function"]["name"] for t in VOICE_BUSINESS_ASSISTANT_TOOLS}
    assert voice_names.isdisjoint(op_names)


def test_get_today_operations_snapshot_and_tenant_isolation(db_session):
    t1, owner1, _, _, prov1, _, _, b1 = _seed_phase7_env(db_session, subdomain="p7t1")
    t2, _, _, _, prov2, _, _, _ = _seed_phase7_env(db_session, subdomain="p7t2")

    reg = _registry(db_session, tenant_id=t1.id, user_id=owner1.id)
    target_date = b1.start_time.date().isoformat()
    res = reg.execute(
        "get_today_operations_snapshot",
        {"provider_id": prov1.id, "target_local_date": target_date},
    )
    assert res["status"] == "ok"
    assert res["target_local_date"] == target_date
    assert len(res["providers"]) == 1
    snap = res["providers"][0]
    assert snap["provider_id"] == prov1.id
    assert snap["policy"]["autonomy_level"] == "observe"
    assert len(snap["appointments"]) == 1
    appt = snap["appointments"][0]
    assert appt["booking_id"] == b1.id
    # Ensure no customer PII keys leak into snapshot
    assert "client_name" not in appt
    assert "client_phone" not in appt

    # Cross-tenant provider must be rejected
    cross = reg.execute("get_today_operations_snapshot", {"provider_id": prov2.id})
    assert cross["status"] == "rejected"

    # Invalid date must be rejected
    bad_date = reg.execute("get_today_operations_snapshot", {"target_local_date": "not-a-date"})
    assert bad_date["status"] == "rejected"


def test_list_active_disruptions_tenant_scoped(db_session):
    t1, owner1, _, _, prov1, _, _, b1 = _seed_phase7_env(db_session, subdomain="p7d1")
    t2, _, _, _, prov2, _, _, _ = _seed_phase7_env(db_session, subdomain="p7d2")

    open_case = DisruptionCase(
        tenant_id=t1.id,
        provider_id=prov1.id,
        target_local_date=b1.start_time.date(),
        state="open",
        trigger_source="manual_preview",
        policy_version=1,
    )
    closed_case = DisruptionCase(
        tenant_id=t1.id,
        provider_id=prov1.id,
        target_local_date=b1.start_time.date(),
        state="closed",
        trigger_source="manual_preview",
        policy_version=1,
    )
    other_tenant_case = DisruptionCase(
        tenant_id=t2.id,
        provider_id=prov2.id,
        target_local_date=b1.start_time.date(),
        state="open",
        trigger_source="manual_preview",
        policy_version=1,
    )
    db_session.add_all([open_case, closed_case, other_tenant_case])
    db_session.commit()

    reg = _registry(db_session, tenant_id=t1.id, user_id=owner1.id)
    res = reg.execute("list_active_disruptions", {})
    assert res["status"] == "ok"
    assert res["total"] == 1
    assert [d["id"] for d in res["disruptions"]] == [open_case.id]

    res_closed = reg.execute("list_active_disruptions", {"state": "closed"})
    assert res_closed["status"] == "ok"
    assert [d["id"] for d in res_closed["disruptions"]] == [closed_case.id]


def test_preview_disruption_impact_read_only_and_tenant_isolated(db_session):
    t1, owner1, _, _, prov1, _, _, b1 = _seed_phase7_env(db_session, subdomain="p7p1")
    t2, _, _, _, prov2, _, _, _ = _seed_phase7_env(db_session, subdomain="p7p2")

    reg = _registry(db_session, tenant_id=t1.id, user_id=owner1.id)
    res = reg.execute(
        "preview_disruption_impact",
        {
            "provider_id": prov1.id,
            "target_local_date": b1.start_time.date().isoformat(),
            "trigger_booking_id": b1.id,
            "simulated_delay_minutes": 25,
        },
    )
    assert res["status"] == "ok"
    preview = res["preview"]
    assert preview["provider_id"] == prov1.id
    assert len(preview["appointments"]) == 1
    assert len(preview["candidate_plans"]) >= 1
    assert db_session.query(DisruptionCase).filter(DisruptionCase.tenant_id == t1.id).count() == 0

    cross = reg.execute(
        "preview_disruption_impact",
        {
            "provider_id": prov2.id,
            "target_local_date": b1.start_time.date().isoformat(),
        },
    )
    assert cross["status"] == "rejected"


def test_schedule_operator_action_rbac_and_persistence(db_session):
    t1, owner1, provider_user1, client_user1, prov1, _, _, b1 = _seed_phase7_env(
        db_session, subdomain="p7s1"
    )
    t2, owner2, _, _, _, _, _, _ = _seed_phase7_env(db_session, subdomain="p7s2")

    due_at = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()

    # Non-operator roles & cross-tenant owner rejected
    for denied_user in (provider_user1, client_user1, owner2):
        denied_reg = _registry(db_session, tenant_id=t1.id, user_id=denied_user.id)
        denied_res = denied_reg.execute(
            "schedule_operator_action",
            {
                "action_type": "remind_operator",
                "due_at": due_at,
                "idempotency_key": f"denied-{denied_user.id}",
                "booking_id": b1.id,
            },
        )
        assert denied_res["status"] == "rejected"

    # Boolean int guard
    owner_reg = _registry(db_session, tenant_id=t1.id, user_id=owner1.id)
    bool_res = owner_reg.execute(
        "schedule_operator_action",
        {
            "action_type": "remind_operator",
            "due_at": due_at,
            "idempotency_key": "bool-guard-test",
            "booking_id": True,
        },
    )
    assert bool_res["status"] == "rejected"

    # Authorized owner persists real OperatorScheduledAction
    ok_res = owner_reg.execute(
        "schedule_operator_action",
        {
            "action_type": "remind_operator",
            "due_at": due_at,
            "idempotency_key": "phase7-remind-1",
            "provider_id": prov1.id,
            "booking_id": b1.id,
            "preconditions": {"require_not_arrived": True},
            "payload": {"note": "check arrival"},
        },
    )
    assert ok_res["status"] == "ok"
    action_id = ok_res["scheduled_action"]["id"]
    persisted = db_session.get(OperatorScheduledAction, action_id)
    assert persisted is not None
    assert persisted.tenant_id == t1.id
    assert persisted.action_type == "remind_operator"
    assert persisted.preconditions_json["require_not_arrived"] is True


def test_record_lifecycle_correction_rbac_and_persistence(db_session):
    t1, owner1, provider_user1, client_user1, _, _, _, b1 = _seed_phase7_env(
        db_session, subdomain="p7c1"
    )
    t2, _, _, _, _, _, _, b2 = _seed_phase7_env(db_session, subdomain="p7c2")

    corrected_at = (b1.start_time + timedelta(minutes=3)).isoformat()

    for denied_user in (provider_user1, client_user1):
        denied_reg = _registry(db_session, tenant_id=t1.id, user_id=denied_user.id)
        denied_res = denied_reg.execute(
            "record_lifecycle_correction",
            {
                "booking_id": b1.id,
                "field_name": "actual_arrival_time",
                "corrected_value": corrected_at,
                "reason": "Client arrived early",
                "idempotency_key": f"denied-corr-{denied_user.id}",
            },
        )
        assert denied_res["status"] == "rejected"

    owner_reg = _registry(db_session, tenant_id=t1.id, user_id=owner1.id)

    # Cross-tenant booking rejected
    cross_res = owner_reg.execute(
        "record_lifecycle_correction",
        {
            "booking_id": b2.id,
            "field_name": "actual_arrival_time",
            "corrected_value": corrected_at,
            "reason": "Cross tenant attempt",
            "idempotency_key": "cross-corr-1",
        },
    )
    assert cross_res["status"] == "rejected"

    # Version mismatch fails closed
    stale_res = owner_reg.execute(
        "record_lifecycle_correction",
        {
            "booking_id": b1.id,
            "field_name": "actual_arrival_time",
            "corrected_value": corrected_at,
            "reason": "Stale version test",
            "idempotency_key": "stale-corr-1",
            "expected_version": 99,
        },
    )
    assert stale_res["status"] == "rejected"

    # Valid correction persists
    ok_res = owner_reg.execute(
        "record_lifecycle_correction",
        {
            "booking_id": b1.id,
            "field_name": "actual_arrival_time",
            "corrected_value": corrected_at,
            "reason": "Front desk recorded arrival",
            "idempotency_key": "phase7-corr-1",
            "expected_version": b1.version,
        },
    )
    assert ok_res["status"] == "ok"
    corr_id = ok_res["lifecycle_correction"]["id"]
    persisted = db_session.get(BookingLifecycleCorrection, corr_id)
    assert persisted is not None
    assert persisted.booking_id == b1.id
    assert persisted.field_name == "actual_arrival_time"
    assert persisted.actor_user_id == owner1.id
