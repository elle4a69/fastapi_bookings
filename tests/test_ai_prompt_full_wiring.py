"""Regression tests covering all 6 Live SMS AI prompt full-wiring gaps.

1. Main prompt precedence: active SmsPromptProfile (account > provider > tenant)
   beats SmsBootcampSettings.system_prompt_template.
2. Live DB Services (active, non-deleted) + Add-ons in Tier 5 (never skipped by
   "Services Offered:") and in list_booking_services / service_lookup tools.
3. Turn 1 ProviderWorkDay weekly hours, upcoming 14-day ProviderSpecialDay
   overrides, and TenantOperationalSettings.min_booking_notice_minutes in Tier 5.
4. Auto-injected Business Facts & Variables block in Tier 5, registered
   arrival_address variable, Tenant.timezone + tenant_now() in current_date /
   current_time, RuntimeContext.location populated in run_assistant_runtime_sms_turn,
   virtual-clock Daily Agent Note expiry, and zero Tier 9 duplication.
5. Clean raw-text retrieval_query passed from run_assistant_runtime_sms_turn for
   detect_style_intent + knowledge_gateway.retrieve, plus behavioural_rules &
   examples injected into Tier 7 / Tier 8.
6. Approved AiPhotoAsset (ok_to_share=True only) injected into Tier 5 and
   send_ai_photos registered in TOOL_SERVER_BOUND_KEYS.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import uuid

import openai

from app.core import clock as clock_mod
from app.models.addon import AddOn
from app.models.location import Location, LocationProvider
from app.models.operational_settings import AiPhotoAsset, TenantOperationalSettings
from app.models.provider import Provider
from app.models.schedule import ProviderSpecialDay, ProviderWorkDay
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_account import SmsAccount
from app.models.sms_bootcamp import SmsBootcampSettings
from app.models.sms_conversation import SmsConversation
from app.models.sms_knowledge import SmsPromptProfile
from app.models.sms_message import SmsMessage
from app.models.tenant import Tenant
from app.services.assistant.prompt_policy import PromptPolicyAssembler
from app.services.assistant.runtime_context import LocationInfo, RuntimeContext
from app.services.assistant.runtime_service import (
    TOOL_SERVER_BOUND_KEYS,
    AssistantRuntimeService,
)
from app.services.assistant.tools import (
    list_booking_services_tool,
    service_lookup_tool,
)
from app.services.assistant.variable_registry import default_variable_registry
from app.services.knowledge.gateway import knowledge_gateway
from app.services.knowledge.types import RetrievalResult
from app.services.sms.ai_orchestrator import run_assistant_runtime_sms_turn
from app.services.sms.operational_settings_service import get_active_daily_agent_note


def _install_fake_openai(monkeypatch, reply_text: str = "Thanks, happy to help!"):
    captured: list[dict] = []

    class _Completions:
        def create(self, **kwargs):
            captured.append(kwargs)
            msg = SimpleNamespace(content=reply_text, tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    class _FakeOpenAI:
        def __init__(self, *args, **kwargs):
            self.chat = SimpleNamespace(completions=_Completions())

    def _factory(*args, **kwargs):
        return _FakeOpenAI(*args, **kwargs)

    monkeypatch.setattr(openai, "OpenAI", _factory)
    return captured


def _seed_base(db_session, *, tz: str = "Australia/Sydney"):
    uid = uuid.uuid4().hex[:6]
    tenant = Tenant(
        name=f"Wiring Studio {uid}",
        subdomain=f"wiring-{uid}",
        timezone=tz,
        website=f"https://studio-{uid}.example.com",
    )
    db_session.add(tenant)
    db_session.flush()

    provider = Provider(
        tenant_id=tenant.id,
        name=f"Tori {uid}",
        email=f"tori-{uid}@example.test",
        active=True,
    )
    db_session.add(provider)
    db_session.flush()

    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        display_name="Tori Primary Line",
        public_id=f"line-{uid}",
        transport_type="simulator",
        sender_address="+61400000188",
        is_enabled=True,
        ai_enabled=True,
        ai_mode="autopilot",
    )
    db_session.add(account)
    db_session.flush()

    return tenant, provider, account


# ---------------------------------------------------------------------------
# Gap 1: Main Prompt Precedence
# ---------------------------------------------------------------------------

def test_gap1_active_sms_prompt_profile_beats_bootcamp_settings(db_session, monkeypatch):
    _install_fake_openai(monkeypatch)
    tenant, provider, account = _seed_base(db_session)

    # Seed SmsBootcampSettings with a non-empty template that must NOT shadow active SmsPromptProfile
    db_session.add(
        SmsBootcampSettings(
            tenant_id=tenant.id,
            provider_id=provider.id,
            system_prompt_template="BOOTCAMP_SHADOW_PROMPT_SHOULD_NOT_WIN",
        )
    )
    # Seed tenant-wide, provider-wide, and account-specific active SmsPromptProfile rows
    db_session.add_all(
        [
            SmsPromptProfile(
                tenant_id=tenant.id,
                provider_id=None,
                sms_account_id=None,
                name="Tenant Wide",
                system_prompt="TENANT_WIDE_PROFILE_PROMPT",
                is_active=True,
            ),
            SmsPromptProfile(
                tenant_id=tenant.id,
                provider_id=provider.id,
                sms_account_id=None,
                name="Provider Wide",
                system_prompt="PROVIDER_WIDE_PROFILE_PROMPT",
                is_active=True,
            ),
            SmsPromptProfile(
                tenant_id=tenant.id,
                provider_id=provider.id,
                sms_account_id=account.id,
                name="Account Specific",
                system_prompt="ACCOUNT_SPECIFIC_PROFILE_PROMPT",
                is_active=True,
            ),
        ]
    )
    db_session.flush()

    # 1. With matching sms_account_id -> account-specific SmsPromptProfile wins
    ctx_acct = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=account.id,
    )
    res_acct = AssistantRuntimeService.execute_turn(db_session, ctx_acct, "Hello there")
    tier5_acct = res_acct.sections["tier_5_provider_overlay"]
    assert "ACCOUNT_SPECIFIC_PROFILE_PROMPT" in tier5_acct
    assert "BOOTCAMP_SHADOW_PROMPT_SHOULD_NOT_WIN" not in tier5_acct

    # 2. Without sms_account_id -> provider-wide SmsPromptProfile wins over bootcamp settings
    ctx_prov = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=None,
    )
    res_prov = AssistantRuntimeService.execute_turn(db_session, ctx_prov, "Hello there")
    tier5_prov = res_prov.sections["tier_5_provider_overlay"]
    assert "PROVIDER_WIDE_PROFILE_PROMPT" in tier5_prov
    assert "BOOTCAMP_SHADOW_PROMPT_SHOULD_NOT_WIN" not in tier5_prov

    # 3. Deactivate all SmsPromptProfile rows -> cleanly falls back to Bootcamp template
    db_session.query(SmsPromptProfile).filter(
        SmsPromptProfile.tenant_id == tenant.id
    ).update({"is_active": False})
    db_session.flush()

    ctx_fallback = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=account.id,
    )
    res_fallback = AssistantRuntimeService.execute_turn(db_session, ctx_fallback, "Hello there")
    assert "BOOTCAMP_SHADOW_PROMPT_SHOULD_NOT_WIN" in res_fallback.sections["tier_5_provider_overlay"]


# ---------------------------------------------------------------------------
# Gap 2: Live DB Services + Add-ons in Prompt & Tools
# ---------------------------------------------------------------------------

def test_gap2_services_and_addons_injected_without_fragile_skip_and_match_tools(
    db_session, monkeypatch
):
    _install_fake_openai(monkeypatch)
    tenant, provider, account = _seed_base(db_session)

    active_svc = Service(
        tenant_id=tenant.id,
        name="Signature Relaxation",
        description="Full body tailored session",
        duration=60,
        price=Decimal("250.00"),
        active=True,
    )
    deleted_svc = Service(
        tenant_id=tenant.id,
        name="Archived Deleted Service",
        duration=30,
        price=Decimal("99.00"),
        active=True,
        deleted_at=datetime.now(timezone.utc),
    )
    inactive_svc = Service(
        tenant_id=tenant.id,
        name="Disabled Hidden Service",
        duration=30,
        price=Decimal("80.00"),
        active=False,
    )
    db_session.add_all([active_svc, deleted_svc, inactive_svc])
    db_session.flush()

    for svc in (active_svc, deleted_svc, inactive_svc):
        db_session.add(
            ServiceProvider(
                tenant_id=tenant.id,
                service_id=svc.id,
                provider_id=provider.id,
            )
        )

    active_addon = AddOn(
        tenant_id=tenant.id,
        name="Hot Stone Upgrade",
        description="Heated basalt stones",
        price=Decimal("45.00"),
        duration=15,
        active=True,
    )
    inactive_addon = AddOn(
        tenant_id=tenant.id,
        name="Retired Add-On",
        price=Decimal("20.00"),
        duration=10,
        active=False,
    )
    db_session.add_all([active_addon, inactive_addon])

    # Prompt intentionally contains the literal phrase "Services Offered:" to prove the old skip is gone
    db_session.add(
        SmsPromptProfile(
            tenant_id=tenant.id,
            provider_id=provider.id,
            sms_account_id=None,
            name="Prompt With Phrase",
            system_prompt="Services Offered: see menu below and always quote accurately.",
            is_active=True,
        )
    )
    db_session.flush()

    ctx = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=account.id,
    )
    res = AssistantRuntimeService.execute_turn(db_session, ctx, "What services and extras do you offer?")
    tier5 = res.sections["tier_5_provider_overlay"]

    assert "Signature Relaxation" in tier5
    assert "250.00" in tier5
    assert "Archived Deleted Service" not in tier5
    assert "Disabled Hidden Service" not in tier5
    assert "Available Add-Ons:" in tier5
    assert "Hot Stone Upgrade" in tier5
    assert "45.00" in tier5
    assert "Heated basalt stones" in tier5
    assert "Retired Add-On" not in tier5

    # Tools match Turn 1 prompt 1:1
    list_res = list_booking_services_tool(ctx, db=db_session)
    assert list_res["success"] is True
    assert [s["name"] for s in list_res["services"]] == ["Signature Relaxation"]
    assert [a["name"] for a in list_res["add_ons"]] == ["Hot Stone Upgrade"]
    assert list_res["add_on_count"] == 1
    assert list_res["add_ons"][0]["price"] == 45.0
    assert list_res["add_ons"][0]["duration_minutes"] == 15

    lookup_res = service_lookup_tool(ctx, "Hot Stone", db=db_session)
    assert lookup_res["success"] is True
    assert [a["name"] for a in lookup_res["add_ons"]] == ["Hot Stone Upgrade"]
    assert lookup_res["add_on_count"] == 1


# ---------------------------------------------------------------------------
# Gap 3: Turn 1 Working Hours, Special Days & Min Booking Notice
# ---------------------------------------------------------------------------

def test_gap3_turn1_working_hours_special_days_and_min_booking_notice(
    db_session, monkeypatch
):
    _install_fake_openai(monkeypatch)
    tenant, provider, account = _seed_base(db_session, tz="Australia/Sydney")

    fixed_now = datetime(2026, 7, 1, 2, 0, 0, tzinfo=timezone.utc)  # 12:00 PM AEST on 2026-07-01
    monkeypatch.setattr(clock_mod, "tenant_now", lambda tid=None, db=None: fixed_now)

    db_session.add_all(
        [
            ProviderWorkDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                weekday=0,
                start_time="10:00",
                end_time="19:00",
                is_working=True,
            ),
            ProviderWorkDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                weekday=6,
                is_working=False,
            ),
            # Within 14 days -> MUST appear
            ProviderSpecialDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                date=date(2026, 7, 5),
                is_working=False,
                reason="Public Holiday",
            ),
            # Beyond 14 days -> MUST NOT appear
            ProviderSpecialDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                date=date(2026, 7, 25),
                is_working=False,
                reason="Far Future Leave",
            ),
            TenantOperationalSettings(
                tenant_id=tenant.id,
                min_booking_notice_minutes=90,
            ),
        ]
    )
    db_session.flush()

    ctx = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=account.id,
    )
    res = AssistantRuntimeService.execute_turn(db_session, ctx, "What are your hours?")
    tier5 = res.sections["tier_5_provider_overlay"]

    assert "Minimum Booking Advance Notice: 90 mins" in tier5
    assert "Weekly Working Hours:" in tier5
    assert "Monday: 10:00 - 19:00" in tier5
    assert "Sunday: Closed / Off" in tier5
    assert "Upcoming Schedule Overrides (Next 14 Days):" in tier5
    assert "2026-07-05: Closed / Unavailable (Public Holiday)" in tier5
    assert "Far Future Leave" not in tier5


# ---------------------------------------------------------------------------
# Gap 4: Auto-Injected Business Facts & Variables, arrival_address,
#        RuntimeContext.location, Tenant.timezone + virtual-clock Daily Note
# ---------------------------------------------------------------------------

def test_gap4_business_facts_arrival_address_location_timezone_and_daily_note(
    db_session, monkeypatch
):
    _install_fake_openai(monkeypatch)
    tenant, provider, account = _seed_base(db_session, tz="Australia/Sydney")

    # 2026-07-01 02:30 UTC == 2026-07-01 12:30 PM AEST (Australia/Sydney)
    virtual_now = datetime(2026, 7, 1, 2, 30, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(clock_mod, "tenant_now", lambda tid=None, db=None: virtual_now)

    loc = Location(
        tenant_id=tenant.id,
        name="Surry Hills Studio",
        address="42 Crown St, Surry Hills NSW",
        timezone=None,  # Intentionally None so Tenant.timezone must win
        active=True,
    )
    db_session.add(loc)
    db_session.flush()
    db_session.add(
        LocationProvider(
            tenant_id=tenant.id,
            location_id=loc.id,
            provider_id=provider.id,
        )
    )

    op = TenantOperationalSettings(
        tenant_id=tenant.id,
        client_manage_cutoff_minutes=120,
        arrival_address="Suite 8, 42 Crown St, Surry Hills",
        arrival_parking_instructions="Free 2hr street parking on Collins St",
        custom_variables_json={
            "dress_code": "Smart casual",
            "payment_methods": "Cash or PayID",
            "empty_var": "",
        },
        daily_agent_note="Running 10 mins behind after 2pm today.",
        daily_agent_note_expires_at=virtual_now + timedelta(hours=4),
    )
    db_session.add(op)

    # Prompt with {location_name}, {arrival_address}, {current_date}, {current_time}
    # and NO {dress_code} / {payment_methods} / {information_url} placeholders
    db_session.add(
        SmsPromptProfile(
            tenant_id=tenant.id,
            provider_id=provider.id,
            sms_account_id=account.id,
            name="Vars Test Profile",
            system_prompt=(
                "Location: {location_name} ({location_address}) area={service_area}. "
                "Arrival: {arrival_address}. Date={current_date} Time={current_time}."
            ),
            is_active=True,
        )
    )

    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61411000011",
        state="auto-reply",
    )
    db_session.add(conv)
    db_session.flush()

    # 1. Verify arrival_address registered and current_date/time prefer Tenant.timezone over UTC location
    probe_ctx = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        location=LocationInfo(id=loc.id, name=loc.name, address=loc.address, timezone="UTC"),
    )
    ok_addr, val_addr = default_variable_registry.resolve_variable("arrival_address", probe_ctx, db_session)
    assert ok_addr is True
    assert val_addr == "Suite 8, 42 Crown St, Surry Hills"

    ok_time, val_time = default_variable_registry.resolve_variable("current_time", probe_ctx, db_session)
    assert ok_time is True
    assert "12:30 PM" in val_time and "AEST" in val_time

    ok_date, val_date = default_variable_registry.resolve_variable("current_date", probe_ctx, db_session)
    assert ok_date is True
    assert "July 01, 2026" in val_date

    # 2. Live SMS turn populates RuntimeContext.location, auto-injects Business Facts & Variables,
    #    and renders daily_agent_note ONLY in Tier 3 (not duplicated in Tier 9)
    res = run_assistant_runtime_sms_turn(
        db=db_session,
        account=account,
        conversation=conv,
        message_body="Where are you located and how do I pay?",
        turn_ref="turn-gap4",
    )
    assert res.runtime_context is not None
    assert res.runtime_context.location is not None
    assert res.runtime_context.location.name == "Surry Hills Studio"

    tier5 = res.sections["tier_5_provider_overlay"]
    assert "Surry Hills Studio" in tier5
    assert "42 Crown St, Surry Hills NSW" in tier5
    assert "Business Facts & Variables:" in tier5
    assert f"Information URL: {tenant.website}" in tier5
    assert "Cancellation Window: 2 hours" in tier5
    assert "Arrival Address: Suite 8, 42 Crown St, Surry Hills" in tier5
    assert "Arrival Parking Instructions: Free 2hr street parking on Collins St" in tier5
    assert "dress_code: Smart casual" in tier5
    assert "payment_methods: Cash or PayID" in tier5
    assert "empty_var:" not in tier5

    tier3 = res.sections["tier_3_tenant_policy"]
    tier9 = res.sections["tier_9_state"]
    assert "Running 10 mins behind after 2pm today." in tier3
    assert "daily_agent_note" not in tier9

    # 3. Virtual-clock expiry check on get_active_daily_agent_note
    assert get_active_daily_agent_note(db_session, tenant.id) == "Running 10 mins behind after 2pm today."
    expired_virtual_now = virtual_now + timedelta(hours=5)
    monkeypatch.setattr(clock_mod, "tenant_now", lambda tid=None, db=None: expired_virtual_now)
    assert get_active_daily_agent_note(db_session, tenant.id) is None


# ---------------------------------------------------------------------------
# Gap 5: Clean Raw-Text Retrieval + behavioural_rules & examples Injection
# ---------------------------------------------------------------------------

def test_gap5_clean_retrieval_query_and_behavioural_rules_examples_injection(
    db_session, monkeypatch
):
    _install_fake_openai(monkeypatch)
    tenant, provider, account = _seed_base(db_session)

    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address="+61411000012",
        state="auto-reply",
    )
    db_session.add(conv)
    db_session.flush()

    msg = SmsMessage(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        conversation_id=conv.id,
        direction="inbound",
        author_type="customer",
        body="Hi there!",
        status="received",
        customer_turn_ref="turn-gap5",
        occurred_at=datetime.now(timezone.utc),
    )
    db_session.add(msg)
    db_session.flush()

    seen_queries: list[str] = []
    seen_intents: list[str | None] = []

    def _fake_retrieve(req, db=None):
        seen_queries.append(req.query)
        return RetrievalResult(
            facts=["Studio is 2 mins from Central Station."],
            behavioural_rules=["Always sign off warmly with Tori's first name."],
            examples=["Client: Hey! -> Assistant: Hey lovely, how can I help today?"],
        )

    from app.services.knowledge import example_service

    orig_retrieve_style = example_service.retrieve_style_examples

    def _spy_style_examples(*args, **kwargs):
        seen_intents.append(kwargs.get("detected_intent"))
        return orig_retrieve_style(*args, **kwargs)

    monkeypatch.setattr(knowledge_gateway, "retrieve", _fake_retrieve)
    monkeypatch.setattr(example_service, "retrieve_style_examples", _spy_style_examples)

    res = run_assistant_runtime_sms_turn(
        db=db_session,
        account=account,
        conversation=conv,
        message_body="Hi there!",
        turn_ref="turn-gap5",
        burst_messages=[msg],
    )

    # Retrieval received unwrapped customer text (no "Newest inbound turn" / "[Received:")
    assert seen_queries == ["Hi there!"]
    assert not any("Newest inbound turn" in q or "[Received:" in q for q in seen_queries)
    # Leading-anchor ^hi regex matched "greeting" because retrieval_query was unwrapped
    assert seen_intents == ["greeting"]

    # Facts + behavioural_rules in Tier 7, retrieved examples in Tier 8
    tier7 = res.sections["tier_7_knowledge"]
    tier8 = res.sections["tier_8_examples"]
    assert "Studio is 2 mins from Central Station." in tier7
    assert "[BEHAVIOUR RULE] Always sign off warmly with Tori's first name." in tier7
    assert "Client: Hey! -> Assistant: Hey lovely, how can I help today?" in tier8


# ---------------------------------------------------------------------------
# Gap 6: Approved AI Photos Awareness
# ---------------------------------------------------------------------------

def test_gap6_approved_ai_photos_injected_and_unapproved_excluded(db_session, monkeypatch):
    _install_fake_openai(monkeypatch)
    tenant, provider, account = _seed_base(db_session)
    other_tenant, _, _ = _seed_base(db_session)

    approved_photo = AiPhotoAsset(
        tenant_id=tenant.id,
        provider_id=provider.id,
        filename="studio_lobby.jpg",
        content_type="image/jpeg",
        file_path="ai_photos/studio_lobby.jpg",
        size_bytes=12345,
        label="Sunlit Studio Room",
        ok_to_share=True,
    )
    unapproved_photo = AiPhotoAsset(
        tenant_id=tenant.id,
        provider_id=provider.id,
        filename="private_pic.jpg",
        content_type="image/jpeg",
        file_path="ai_photos/private_pic.jpg",
        size_bytes=12345,
        label="Private Unapproved Shot",
        ok_to_share=False,
    )
    other_tenant_photo = AiPhotoAsset(
        tenant_id=other_tenant.id,
        provider_id=None,
        filename="other_tenant.jpg",
        content_type="image/jpeg",
        file_path="ai_photos/other_tenant.jpg",
        size_bytes=12345,
        label="Other Tenant Photo",
        ok_to_share=True,
    )
    db_session.add_all([approved_photo, unapproved_photo, other_tenant_photo])
    db_session.flush()

    assert "send_ai_photos" in TOOL_SERVER_BOUND_KEYS

    ctx = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        channel_account_id=account.id,
    )
    res = AssistantRuntimeService.execute_turn(db_session, ctx, "Can you send me a photo?")
    tier5 = res.sections["tier_5_provider_overlay"]

    assert "Approved Photos Available for `send_ai_photos`:" in tier5
    assert f"- id={approved_photo.id}: Sunlit Studio Room" in tier5
    assert "Private Unapproved Shot" not in tier5
    assert "Other Tenant Photo" not in tier5
