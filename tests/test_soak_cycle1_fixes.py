"""Regression tests for Closed-Loop Soak Cycle 1 Root-Cause Fixes (P0-1..3, P1-1..2)."""

from __future__ import annotations

import asyncio
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.core.clock import virtual_clock_context
from app.core.state_machine import BookingStatus
from app.models import (
    AddOn,
    Booking,
    Client,
    Provider,
    ProviderWorkDay,
    Service,
    ServiceProvider,
    SimulationActor,
    SimulationEvent,
    SimulationSession,
    SmsAccount,
    SmsConversation,
    Tenant,
    TenantOperationalSettings,
)
from app.services.assistant.prompt_policy import PromptPolicyAssembler
from app.services.assistant.runtime_context import RuntimeContext
from app.services.assistant.tools import (
    check_availability_tool,
    check_exact_time_tool,
    get_assistant_tool_definitions,
    get_times_today_tool,
)
from app.services.scheduling_service import compute_availability
from app.services.simulation.lifecycle_runner import _progress_actors
from app.services.sms.operational_settings_service import (
    _INACTIVE_BOOKING_STATUSES,
    evaluate_audio_quiet_rules,
)
from app.services.sms.prompt_builder import format_structured_operational_data


def _make_tenant_fixture(db_session, *, suffix: str, tz: str = "Australia/Sydney"):
    tenant = Tenant(
        name=f"Cycle1 Salon {suffix}",
        subdomain=f"cycle1-{suffix}",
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

    svc_active = Service(
        tenant_id=tenant.id,
        name="60 Min Massage",
        duration=60,
        price=150,
        active=True,
    )
    svc_inactive = Service(
        tenant_id=tenant.id,
        name="Archived Massage",
        duration=60,
        price=150,
        active=False,
    )
    svc_deleted = Service(
        tenant_id=tenant.id,
        name="Deleted Massage",
        duration=60,
        price=150,
        active=True,
        deleted_at=datetime.now(timezone.utc),
    )
    db_session.add_all([svc_active, svc_inactive, svc_deleted])
    db_session.flush()

    db_session.add(
        ServiceProvider(
            tenant_id=tenant.id,
            service_id=svc_active.id,
            provider_id=provider.id,
        )
    )
    db_session.commit()
    return tenant, provider, svc_active


# ---------------------------------------------------------------------------
# P0-1: Service IDs in prompt catalog, self-healing error payload, Tier 2 hint
# ---------------------------------------------------------------------------


def test_p0_1_prompt_catalog_includes_service_and_addon_ids(db_session):
    tenant, provider, svc_active = _make_tenant_fixture(db_session, suffix="p01-catalog")
    addon = AddOn(
        tenant_id=tenant.id,
        name="Hot Stones",
        duration=15,
        price=35,
        active=True,
    )
    db_session.add(addon)
    db_session.commit()

    catalog = format_structured_operational_data(
        services=[svc_active],
        add_ons=[addon],
    )
    assert f"[service_id={svc_active.id}]" in catalog
    assert f"[add_on_id={addon.id}]" in catalog


def test_p0_1_invalid_service_id_returns_tenant_scoped_available_services(db_session):
    tenant_a, prov_a, svc_a = _make_tenant_fixture(db_session, suffix="p01-a")
    _tenant_b, _prov_b, svc_b = _make_tenant_fixture(db_session, suffix="p01-b")

    ctx = RuntimeContext(
        tenant_id=tenant_a.id,
        provider_id=prov_a.id,
        channel_type="sms",
    )

    # 1. check_availability_tool with cross-tenant / unknown service_id
    res_avail = check_availability_tool(
        context=ctx,
        service_id=svc_b.id,
        start_date="2026-12-28",
        end_date="2026-12-28",
        db=db_session,
    )
    assert res_avail["success"] is False
    assert res_avail["available_services"] == [{"service_id": svc_a.id, "name": svc_a.name}]
    assert res_avail["hint"] == "Use one of these valid service_ids or call list_booking_services()."

    # 2. _resolve_scoped_service_and_provider via check_exact_time_tool
    res_exact = check_exact_time_tool(
        context=ctx,
        service_id=999999,
        start_time="2026-12-28T13:30:00+11:00",
        db=db_session,
    )
    assert res_exact["success"] is False
    assert res_exact["available_services"] == [{"service_id": svc_a.id, "name": svc_a.name}]
    assert res_exact["hint"] == "Use one of these valid service_ids or call list_booking_services()."

    # 3. _resolve_scoped_service_and_provider via get_times_today_tool (non-numeric ID)
    res_today = get_times_today_tool(
        context=ctx,
        service_id="bad-id",
        db=db_session,
    )
    assert res_today["success"] is False
    assert res_today["available_services"] == [{"service_id": svc_a.id, "name": svc_a.name}]
    assert res_today["hint"] == "Use one of these valid service_ids or call list_booking_services()."


def test_p0_1_tier2_prompt_policy_enforces_exact_service_id_and_precheck():
    engine = PromptPolicyAssembler()
    ctx = RuntimeContext(tenant_id=1, provider_id=1, channel_type="sms")
    assembled = engine.assemble(context=ctx)
    tier2 = assembled.sections["tier_2_tool_truth"]
    assert (
        "Always use the exact service_id shown in Services Offered, and always call "
        "check_exact_time (or get_times_today/check_availability) in the current turn "
        "before calling propose_booking."
    ) in tier2


# ---------------------------------------------------------------------------
# P0-2: Scheduling grid anchor alignment across consecutive minutes
# ---------------------------------------------------------------------------


def test_p0_2_scheduling_grid_snaps_to_anchor_across_consecutive_minutes(db_session):
    tz = ZoneInfo("Australia/Sydney")
    tenant, provider, service = _make_tenant_fixture(db_session, suffix="p02-grid", tz="Australia/Sydney")

    # Monday 2026-12-28 09:00..17:00 local
    workday = ProviderWorkDay(
        tenant_id=tenant.id,
        provider_id=provider.id,
        weekday=0,  # Monday
        is_working=True,
        start_time="09:00",
        end_time="17:00",
    )
    op_settings = TenantOperationalSettings(
        tenant_id=tenant.id,
        min_booking_notice_minutes=30,
    )
    db_session.add_all([workday, op_settings])
    db_session.commit()

    day_start = datetime(2026, 12, 28, 0, 0, tzinfo=tz).astimezone(timezone.utc)
    day_end = datetime(2026, 12, 28, 23, 59, tzinfo=tz).astimezone(timezone.utc)

    # At 09:31 local (+30m notice = 10:01) and 09:32 local (+30m notice = 10:02),
    # both must snap up to 10:15 local (aligned to 09:00 grid anchor).
    now_0931 = datetime(2026, 12, 28, 9, 31, tzinfo=tz).astimezone(timezone.utc)
    now_0932 = datetime(2026, 12, 28, 9, 32, tzinfo=tz).astimezone(timezone.utc)
    now_0945 = datetime(2026, 12, 28, 9, 45, tzinfo=tz).astimezone(timezone.utc)

    with virtual_clock_context(now_0931, tenant.id):
        slots_1 = compute_availability(
            db=db_session,
            service=service,
            start_time=day_start,
            end_time=day_end,
            provider=provider,
            enforce_min_notice=True,
        )
    with virtual_clock_context(now_0932, tenant.id):
        slots_2 = compute_availability(
            db=db_session,
            service=service,
            start_time=day_start,
            end_time=day_end,
            provider=provider,
            enforce_min_notice=True,
        )
    with virtual_clock_context(now_0945, tenant.id):
        slots_3 = compute_availability(
            db=db_session,
            service=service,
            start_time=day_start,
            end_time=day_end,
            provider=provider,
            enforce_min_notice=True,
        )

    assert slots_1, "Expected available slots at 09:31"
    starts_1 = [datetime.fromisoformat(s["start_time"]).astimezone(tz).time() for s in slots_1[:4]]
    starts_2 = [datetime.fromisoformat(s["start_time"]).astimezone(tz).time() for s in slots_2[:4]]
    starts_3 = [datetime.fromisoformat(s["start_time"]).astimezone(tz).time() for s in slots_3[:4]]

    assert starts_1 == [time(10, 15), time(10, 30), time(10, 45), time(11, 0)]
    assert starts_2 == starts_1
    assert starts_3 == starts_1


# ---------------------------------------------------------------------------
# P0-3: BookingStatus enum members in evaluate_audio_quiet_rules
# ---------------------------------------------------------------------------


def test_p0_3_inactive_booking_statuses_are_valid_enum_members_and_filter_properly(db_session):
    assert set(_INACTIVE_BOOKING_STATUSES) == {BookingStatus.CANCELLED, BookingStatus.NO_SHOW}
    for member in _INACTIVE_BOOKING_STATUSES:
        assert isinstance(member, BookingStatus)

    tenant, provider, service = _make_tenant_fixture(db_session, suffix="p03-quiet")
    op_settings = TenantOperationalSettings(
        tenant_id=tenant.id,
        mute_audio_during_active_booking=True,
        notify_only_during_scheduled_hours=False,
    )
    client = Client(tenant_id=tenant.id, name="Test Client", phone="+61491570011")
    db_session.add_all([op_settings, client])
    db_session.flush()

    now_utc = datetime(2026, 12, 28, 2, 30, tzinfo=timezone.utc)
    cancelled_booking = Booking(
        tenant_id=tenant.id,
        provider_id=provider.id,
        service_id=service.id,
        client_id=client.id,
        start_time=now_utc - timedelta(minutes=20),
        end_time=now_utc + timedelta(minutes=40),
        status=BookingStatus.CANCELLED,
    )
    noshow_booking = Booking(
        tenant_id=tenant.id,
        provider_id=provider.id,
        service_id=service.id,
        client_id=client.id,
        start_time=now_utc - timedelta(minutes=15),
        end_time=now_utc + timedelta(minutes=45),
        status=BookingStatus.NO_SHOW,
    )
    db_session.add_all([cancelled_booking, noshow_booking])
    db_session.commit()

    # Neither CANCELLED nor NO_SHOW should suppress audio
    res_inactive = evaluate_audio_quiet_rules(db_session, tenant.id, "inbound_sms", now_utc=now_utc)
    assert res_inactive == {"suppressed": False, "reason": None}

    # An active CONFIRMED booking MUST suppress audio
    active_booking = Booking(
        tenant_id=tenant.id,
        provider_id=provider.id,
        service_id=service.id,
        client_id=client.id,
        start_time=now_utc - timedelta(minutes=10),
        end_time=now_utc + timedelta(minutes=50),
        status=BookingStatus.CONFIRMED,
    )
    db_session.add(active_booking)
    db_session.commit()

    res_active = evaluate_audio_quiet_rules(db_session, tenant.id, "inbound_sms", now_utc=now_utc)
    assert res_active == {"suppressed": True, "reason": "active_booking"}


# ---------------------------------------------------------------------------
# P1-1: 24-hour ISO-8601 timezone offset guidance on check_exact_time & propose_booking
# ---------------------------------------------------------------------------


def test_p1_1_tool_descriptions_include_24h_iso_reminder():
    defs = {
        d["function"]["name"]: d["function"]["parameters"]["properties"]["start_time"]["description"]
        for d in get_assistant_tool_definitions(allow_booking_mutations=True)
        if d["function"]["name"] in {"check_exact_time", "propose_booking"}
    }
    expected = (
        "Use 24-hour ISO-8601 time with timezone offset "
        "(e.g., 1:30 PM = 13:30:00+11:00, 11:20 PM = 23:20:00+11:00 — never 01:30 for 1:30 PM)."
    )
    assert expected in defs["check_exact_time"]
    assert expected in defs["propose_booking"]


# ---------------------------------------------------------------------------
# P1-2: Escalated needs-review inquiring actors transition to abandoned
# ---------------------------------------------------------------------------


def test_p1_2_needs_review_inquiring_actor_abandoned_to_free_concurrency_slot(db_session):
    tenant, provider, _service = _make_tenant_fixture(db_session, suffix="p12-sim")
    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        display_name="Sim Line",
        transport_type="simulator",
        sender_address="+61491570000",
        is_enabled=True,
    )
    db_session.add(account)
    db_session.flush()

    vnow = datetime(2026, 12, 28, 0, 30, tzinfo=timezone.utc)
    sim_session = SimulationSession(
        tenant_id=tenant.id,
        status="running",
        virtual_now=vnow,
    )
    db_session.add(sim_session)
    db_session.flush()

    conv_escalated = SmsConversation(
        tenant_id=tenant.id,
        sms_account_id=account.id,
        provider_id=provider.id,
        customer_address="+61491570101",
        state="needs-review",
    )
    conv_active = SmsConversation(
        tenant_id=tenant.id,
        sms_account_id=account.id,
        provider_id=provider.id,
        customer_address="+61491570102",
        state="auto-reply",
    )
    db_session.add_all([conv_escalated, conv_active])
    db_session.flush()

    actor_escalated = SimulationActor(
        tenant_id=tenant.id,
        session_id=sim_session.id,
        persona_key="polite_planner",
        display_name="Escalated Client",
        phone="+61491570101",
        behavior_profile="on_time",
        stage="inquiring",
        conversation_id=conv_escalated.id,
    )
    actor_active = SimulationActor(
        tenant_id=tenant.id,
        session_id=sim_session.id,
        persona_key="polite_planner",
        display_name="Active Client",
        phone="+61491570102",
        behavior_profile="on_time",
        stage="inquiring",
        conversation_id=conv_active.id,
    )
    db_session.add_all([actor_escalated, actor_active])
    db_session.commit()

    asyncio.run(_progress_actors(db_session, sim_session, account, vnow))
    db_session.refresh(actor_escalated)
    db_session.refresh(actor_active)

    assert actor_escalated.stage == "abandoned"
    assert actor_active.stage == "inquiring"

    warn_events = (
        db_session.query(SimulationEvent)
        .filter(
            SimulationEvent.session_id == sim_session.id,
            SimulationEvent.actor_id == actor_escalated.id,
            SimulationEvent.level == "warn",
            SimulationEvent.category == "inbound_sms",
        )
        .all()
    )
    assert len(warn_events) == 1
    assert "needs-review" in warn_events[0].summary
