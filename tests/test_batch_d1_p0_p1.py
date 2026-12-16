"""Comprehensive regression tests for Batch D1 (P0/P1 Operational Settings,
Booking Lead-Time, Audio Quiet Rules, Presence & Remote Alarm, Daily Agent Note,
AI Photo Gallery & send_ai_photos, Editable Business Variables, Custom Q&A Rules,
5-Turn Anti-Banter Guardrail, and Bulk Operational Utilities).
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import io
import uuid

import pytest

from app.api.routers.mobile_app import build_declarative_alert_envelope
from app.core.config import settings
from app.core.security import create_access_token, get_password_hash
from app.models.addon import AddOn
from app.models.booking import Booking
from app.models.client import Client
from app.models.operational_settings import AiPhotoAsset, TenantOperationalSettings
from app.models.provider import Provider
from app.models.schedule import ProviderWorkDay
from app.models.service import Service
from app.models.service_provider import ServiceProvider
from app.models.sms_account import SmsAccount
from app.models.sms_conversation import SmsConversation
from app.models.sms_message import SmsMessage
from app.models.sms_outbox import SmsAiJob, SmsConversationEvent
from app.models.tenant import Tenant
from app.models.user import User
from app.services.assistant.prompt_policy import PromptPolicyAssembler
from app.services.assistant.runtime_context import RuntimeContext
from app.services.assistant.tools import (
    AssistantToolEngine,
    get_assistant_tool_definitions,
    send_ai_photos_tool,
)
from app.services.assistant.variable_registry import default_variable_registry
from app.services.booking.conversational_booking_service import propose_sms_booking
from app.services.scheduling_service import compute_availability
from app.services.sms import ai_orchestrator, bootcamp_service
from app.services.sms.arrival_event_broker import arrival_event_broker
from app.services.sms.operational_settings_service import (
    evaluate_audio_quiet_rules,
    get_active_daily_agent_note,
    get_min_booking_notice_minutes,
    get_or_create_operational_settings,
    save_daily_agent_note,
    update_operational_settings,
)
from app.services.sms.outbound_service import (
    ANTI_BANTER_WINDUP_REPLY,
    enqueue_outbound_message_transactional,
    evaluate_anti_banter_windup,
)
from app.services.sms.user_presence_service import (
    UserPresenceStorageError,
    get_tenant_presence,
    record_session_event,
    register_connection,
    reset_local_presence_state,
    unregister_connection,
)


def _make_png_bytes() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    img = Image.new("RGB", (32, 32), color=(40, 120, 200))
    img.save(buf, format="PNG")
    return buf.getvalue()


def _seed_tenant_admin(db_session, suffix: str, *, tz: str = "UTC"):
    tenant = Tenant(
        name=f"Batch D1 Studio {suffix}",
        subdomain=f"bd1-{suffix.lower()}-{uuid.uuid4().hex[:6]}",
        status="active",
        timezone=tz,
    )
    db_session.add(tenant)
    db_session.flush()

    admin = User(
        tenant_id=tenant.id,
        login=f"admin-{suffix}@example.test",
        email=f"admin-{suffix}@example.test",
        password_hash=get_password_hash("AdminPass123!"),
        role="owner",
        is_active=True,
    )
    db_session.add(admin)
    db_session.commit()
    db_session.refresh(tenant)
    db_session.refresh(admin)

    token = create_access_token(
        {
            "sub": str(admin.id),
            "role": admin.role,
            "provider_id": admin.provider_id,
            "tenant_id": tenant.id,
        }
    )
    headers = {
        "X-Tenant": tenant.subdomain,
        "Authorization": f"Bearer {token}",
    }
    return tenant, admin, headers


def _seed_provider_and_service(db_session, tenant: Tenant, suffix: str = "1"):
    provider = Provider(
        tenant_id=tenant.id,
        name=f"Provider {suffix}",
        email=f"prov-{suffix}-{uuid.uuid4().hex[:6]}@example.test",
        active=True,
    )
    db_session.add(provider)
    db_session.flush()

    service = Service(
        tenant_id=tenant.id,
        name=f"Relaxation Massage {suffix}",
        duration=60,
        price=120.0,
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
    for wd in range(7):
        db_session.add(
            ProviderWorkDay(
                tenant_id=tenant.id,
                provider_id=provider.id,
                weekday=wd,
                start_time="00:00",
                end_time="23:59",
                is_working=True,
            )
        )
    db_session.commit()
    db_session.refresh(provider)
    db_session.refresh(service)
    return provider, service


def _seed_sms_conversation(
    db_session,
    tenant: Tenant,
    provider: Provider,
    *,
    ai_mode: str = "autopilot",
    state: str = "auto-reply",
    phone: str = "+61400111222",
):
    account = SmsAccount(
        tenant_id=tenant.id,
        provider_id=provider.id,
        transport_type="android_gateway",
        display_name=f"{provider.name} Line",
        sender_address="+61499000111",
        is_enabled=True,
        ai_enabled=True,
        ai_mode=ai_mode,
    )
    db_session.add(account)
    db_session.flush()

    conv = SmsConversation(
        tenant_id=tenant.id,
        provider_id=provider.id,
        sms_account_id=account.id,
        customer_address=phone,
        state=state,
        ai_enabled=True,
        is_blocked=False,
    )
    db_session.add(conv)
    db_session.commit()
    db_session.refresh(account)
    db_session.refresh(conv)
    return account, conv


# ---------------------------------------------------------------------------
# 1. Operational Settings, Chime=0, Min Booking Notice & Past-Date Preservation
# ---------------------------------------------------------------------------


def test_operational_settings_chime_zero_and_min_booking_notice(client, db_session):
    tenant, _admin, headers = _seed_tenant_admin(db_session, "ops-chime")
    provider, service = _seed_provider_and_service(db_session, tenant, "notice")

    # PUT new_booking_chime_count=0 and min_booking_notice_minutes=120
    resp = client.put(
        "/api/admin/operational-settings",
        json={
            "new_booking_chime_count": 0,
            "min_booking_notice_minutes": 120,
            "user_assistant_ai_enabled": False,
            "notify_only_during_scheduled_hours": False,
            "audio_notify_before_shift_minutes": 45,
            "mute_audio_during_active_booking": False,
            "show_message_avatars": False,
        },
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["new_booking_chime_count"] == 0
    assert data["min_booking_notice_minutes"] == 120
    assert data["user_assistant_ai_enabled"] is False
    assert data["notify_only_during_scheduled_hours"] is False
    assert data["audio_notify_before_shift_minutes"] == 45
    assert data["mute_audio_during_active_booking"] is False
    assert data["show_message_avatars"] is False
    assert get_min_booking_notice_minutes(db_session, tenant.id) == 120

    # enforce_min_notice=True excludes slots starting within 120 minutes
    now_utc = datetime.now(timezone.utc)
    near_slots = compute_availability(
        db_session,
        service=service,
        provider=provider,
        start_time=now_utc,
        end_time=now_utc + timedelta(minutes=90),
        enforce_min_notice=True,
    )
    assert near_slots == []

    # enforce_min_notice=False (default) preserves past-date / unconstrained scheduling unit tests
    past_start = (now_utc - timedelta(days=2)).replace(hour=9, minute=0, second=0, microsecond=0)
    past_end = past_start + timedelta(hours=3)
    past_slots = compute_availability(
        db_session,
        service=service,
        provider=provider,
        start_time=past_start,
        end_time=past_end,
    )
    assert len(past_slots) > 0

    # Conversational booking enforces tenant's 120-min notice (not hardcoded 30-min)
    _acct, conv = _seed_sms_conversation(db_session, tenant, provider, ai_mode="draft")
    too_soon = now_utc + timedelta(minutes=60)
    booking_res = propose_sms_booking(
        db_session,
        tenant_id=tenant.id,
        provider_id=provider.id,
        conversation_id=conv.id,
        service_id=service.id,
        start_time_iso=too_soon.isoformat(),
        created_turn_ref="notice-turn-1",
        client_name="Soon Client",
    )
    assert booking_res["success"] is False
    assert "120 minutes in advance" in booking_res["error"]

    # Public bookings router enforces tenant's 120-min notice
    pub_resp = client.post(
        "/api/public/bookings",
        json={
            "service_id": service.id,
            "provider_id": provider.id,
            "start_time": too_soon.isoformat(),
            "end_time": (too_soon + timedelta(minutes=60)).isoformat(),
            "client_name": "Public Soon",
            "client_email": "pubsoon@example.test",
            "client_phone": "+61422222222",
        },
        headers={"X-Tenant": tenant.subdomain},
    )
    assert pub_resp.status_code == 400
    assert "120 minutes in advance" in pub_resp.json()["detail"]


# ---------------------------------------------------------------------------
# 2. user_assistant_ai_enabled=False (Blocker 3 HTTP 200, no 500)
# ---------------------------------------------------------------------------


def test_user_assistant_ai_disabled_returns_none_no_500(client, db_session, monkeypatch):
    tenant, _admin, headers = _seed_tenant_admin(db_session, "user-ai-off")
    update_operational_settings(db_session, tenant.id, {"user_assistant_ai_enabled": False})
    db_session.commit()

    # Fail test if OpenAI were ever called
    async def _fail_openai(*args, **kwargs):
        raise AssertionError("OpenAI must not be called when user_assistant_ai_enabled=False")

    monkeypatch.setattr(
        "app.services.booking.appointment_workflow_service._call_openai_chat",
        _fail_openai,
    )

    resp = client.post(
        "/api/admin/appointment-workflows/assistant/message",
        json={"text": "Who is next on the schedule?"},
        headers=headers,
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["user_message"]["text"] == "Who is next on the schedule?"
    assert body["assistant_message"] is None
    assert body["ai_enabled"] is False


# ---------------------------------------------------------------------------
# 3. Audio Quiet Rules & Config Updated SSE Envelope (Advisory 2)
# ---------------------------------------------------------------------------


def test_audio_quiet_rules_and_config_updated_envelope(db_session):
    tenant, _admin, _headers = _seed_tenant_admin(db_session, "quiet", tz="UTC")
    provider = Provider(tenant_id=tenant.id, name="Quiet Prov", email="q@example.test", active=True)
    db_session.add(provider)
    db_session.flush()

    # Working hours: Wednesday 10:00-18:00 UTC
    # 2026-12-16 is a Wednesday (weekday=2)
    db_session.add(
        ProviderWorkDay(
            tenant_id=tenant.id,
            provider_id=provider.id,
            weekday=2,
            start_time="10:00",
            end_time="18:00",
            is_working=True,
        )
    )
    update_operational_settings(
        db_session,
        tenant.id,
        {
            "notify_only_during_scheduled_hours": True,
            "audio_notify_before_shift_minutes": 30,
            "mute_audio_during_active_booking": True,
        },
    )
    db_session.commit()

    # 08:00 UTC -> outside scheduled hours (before 09:30)
    t_early = datetime(2026, 12, 16, 8, 0, tzinfo=timezone.utc)
    res_early = evaluate_audio_quiet_rules(db_session, tenant.id, "arrival", now_utc=t_early)
    assert res_early == {"suppressed": True, "reason": "outside_scheduled_hours"}

    # Hard bypass: booking_end_warning & manual_user_alarm NEVER suppressed
    assert evaluate_audio_quiet_rules(
        db_session, tenant.id, "booking_end_warning", now_utc=t_early
    ) == {"suppressed": False, "reason": None}
    assert evaluate_audio_quiet_rules(
        db_session, tenant.id, "manual_user_alarm", now_utc=t_early
    ) == {"suppressed": False, "reason": None}

    # 09:40 UTC -> inside 30-min before-shift margin (09:30..18:00)
    t_margin = datetime(2026, 12, 16, 9, 40, tzinfo=timezone.utc)
    assert evaluate_audio_quiet_rules(
        db_session, tenant.id, "new_booking", now_utc=t_margin
    ) == {"suppressed": False, "reason": None}

    # Active booking 11:00-12:00 -> mute non-critical audio during active booking
    service = Service(tenant_id=tenant.id, name="Svc", duration=60, price=100.0, active=True)
    client_rec = Client(tenant_id=tenant.id, name="Client Q", email="cq@example.test")
    db_session.add_all([service, client_rec])
    db_session.flush()
    db_session.add(
        Booking(
            tenant_id=tenant.id,
            provider_id=provider.id,
            service_id=service.id,
            client_id=client_rec.id,
            start_time=datetime(2026, 12, 16, 11, 0, tzinfo=timezone.utc),
            end_time=datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc),
            status="confirmed",
        )
    )
    db_session.commit()

    t_active = datetime(2026, 12, 16, 11, 30, tzinfo=timezone.utc)
    assert evaluate_audio_quiet_rules(
        db_session, tenant.id, "arrival", now_utc=t_active
    ) == {"suppressed": True, "reason": "active_booking"}
    # Hard bypass still holds during active booking
    assert evaluate_audio_quiet_rules(
        db_session, tenant.id, "booking_end_warning", now_utc=t_active
    ) == {"suppressed": False, "reason": None}
    assert evaluate_audio_quiet_rules(
        db_session, tenant.id, "manual_user_alarm", now_utc=t_active
    ) == {"suppressed": False, "reason": None}

    # Advisory 2: config_updated SSE envelope passes through all 5 Batch D1 fields
    env = build_declarative_alert_envelope(
        "config_updated",
        {
            "configVersion": 7,
            "voiceTriggerEnabled": True,
            "userAssistantAiEnabled": False,
            "notifyOnlyDuringScheduledHours": True,
            "audioNotifyBeforeShiftMinutes": 45,
            "muteAudioDuringActiveBooking": False,
            "showMessageAvatars": False,
        },
    )
    assert env["eventType"] == "config_updated"
    assert env["userAssistantAiEnabled"] is False
    assert env["notifyOnlyDuringScheduledHours"] is True
    assert env["audioNotifyBeforeShiftMinutes"] == 45
    assert env["muteAudioDuringActiveBooking"] is False
    assert env["showMessageAvatars"] is False


# ---------------------------------------------------------------------------
# 4. Live User Presence (Fail-Closed Redis) & Remote Manual User Alarm
# ---------------------------------------------------------------------------


def test_user_presence_and_remote_manual_alarm(client, db_session, monkeypatch):
    tenant, admin, headers = _seed_tenant_admin(db_session, "presence")

    # Local store mode when REDIS_URL is empty
    monkeypatch.setattr(settings, "REDIS_URL", "")
    reset_local_presence_state()

    conn_id = register_connection(
        tenant.id, user_id=admin.id, username=admin.login, client_type="web"
    )
    record_session_event(tenant.id, "login", user_id=admin.id, username=admin.login)

    resp = client.get("/api/admin/operational-settings/user-presence", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert body["online"] is True
    assert body["active_connections"] == 1
    assert len(body["active_users"]) == 1
    assert any(ev["event_type"] == "connect" for ev in body["recent_events"])
    assert any(ev["event_type"] == "login" for ev in body["recent_events"])

    unregister_connection(tenant.id, conn_id)
    after = get_tenant_presence(tenant.id)
    assert after["online"] is False
    assert after["active_connections"] == 0
    assert after["recent_events"][0]["event_type"] == "disconnect"

    # Fail closed (503) when REDIS_URL is set to an unreachable endpoint
    monkeypatch.setattr(settings, "REDIS_URL", "redis://127.0.0.1:1/0")
    with pytest.raises(UserPresenceStorageError):
        get_tenant_presence(tenant.id)
    err_resp = client.get("/api/admin/operational-settings/user-presence", headers=headers)
    assert err_resp.status_code == 503

    # Remote Manual User Alarm trigger & silence
    monkeypatch.setattr(settings, "REDIS_URL", "")
    published: list[tuple[int, str, dict]] = []
    orig_pub = arrival_event_broker.publish_tenant_event

    def _capture_pub(tid, ev_type, data):
        published.append((tid, ev_type, data))
        return orig_pub(tid, ev_type, data)

    monkeypatch.setattr(arrival_event_broker, "publish_tenant_event", _capture_pub)

    trig = client.post(
        "/api/admin/operational-settings/user-alarm/trigger",
        json={"message": "Call reception now", "tone": "piezo"},
        headers=headers,
    )
    assert trig.status_code == 200
    assert trig.json()["tone"] == "piezo"

    sil = client.post(
        "/api/admin/operational-settings/user-alarm/silence",
        headers=headers,
    )
    assert sil.status_code == 200
    assert len(published) == 2
    assert published[0][1] == "manual_user_alarm"
    assert published[1][1] == "manual_user_alarm_silenced"

    alarm_env = build_declarative_alert_envelope(published[0][1], published[0][2])
    assert alarm_env["category"] == "manual_user_alarm"
    assert alarm_env["behavior"] == "continuous_until_ack"
    assert alarm_env["tone"] == "piezo"
    sil_env = build_declarative_alert_envelope(published[1][1], published[1][2])
    assert sil_env["behavior"] == "silence"


# ---------------------------------------------------------------------------
# 5. Daily Agent Note CRUD, Auto-Expiry & Prompt Injection
# ---------------------------------------------------------------------------


def test_daily_agent_note_crud_expiry_and_prompt_injection(client, db_session):
    tenant, _admin, headers = _seed_tenant_admin(db_session, "note")

    put_resp = client.put(
        "/api/admin/operational-settings/daily-agent-note",
        json={"note": "Only accepting cash today; elevator under maintenance.", "expire_preset": "24h"},
        headers=headers,
    )
    assert put_resp.status_code == 200
    body = put_resp.json()
    assert body["is_active"] is True
    assert "elevator under maintenance" in body["note"]

    get_resp = client.get("/api/admin/operational-settings/daily-agent-note", headers=headers)
    assert get_resp.status_code == 200
    assert get_resp.json()["is_active"] is True

    # Prompt injection via PromptPolicyAssembler Tier 3
    assembler = PromptPolicyAssembler()
    ctx = RuntimeContext(tenant_id=tenant.id, channel_type="sms")
    assembled = assembler.assemble(context=ctx, db=db_session)
    assert "DAILY AGENT NOTE (ACTIVE TODAY):" in assembled.system_prompt
    assert "elevator under maintenance" in assembled.system_prompt

    # Auto-expiry check
    future_now = datetime.now(timezone.utc) + timedelta(hours=25)
    assert get_active_daily_agent_note(db_session, tenant.id, now_utc=future_now) is None

    # Clear note
    clear_resp = client.put(
        "/api/admin/operational-settings/daily-agent-note",
        json={"clear": True},
        headers=headers,
    )
    assert clear_resp.status_code == 200
    assert clear_resp.json()["is_active"] is False
    assert get_active_daily_agent_note(db_session, tenant.id) is None


# ---------------------------------------------------------------------------
# 6. AI Photo Gallery CRUD, Path Traversal Rejection & send_ai_photos Tool
# ---------------------------------------------------------------------------


def test_ai_photo_gallery_and_send_ai_photos_tool(client, db_session, tmp_path, monkeypatch):
    monkeypatch.setenv("MMS_MEDIA_DIR", str(tmp_path))
    tenant, _admin, headers = _seed_tenant_admin(db_session, "photos")
    provider, _service = _seed_provider_and_service(db_session, tenant, "photos")
    account, conv = _seed_sms_conversation(db_session, tenant, provider, ai_mode="draft")

    png_bytes = _make_png_bytes()

    # Reject invalid magic bytes
    bad_upload = client.post(
        "/api/admin/operational-settings/ai-photos",
        files={"file": ("evil.txt", b"not an image at all", "text/plain")},
        headers=headers,
    )
    assert bad_upload.status_code == 400

    # Upload unapproved photo (ok_to_share=False)
    up1 = client.post(
        "/api/admin/operational-settings/ai-photos",
        files={"file": ("private.png", png_bytes, "image/png")},
        data={"label": "Private Room", "ok_to_share": "false"},
        headers=headers,
    )
    assert up1.status_code == 201, up1.text
    p1 = up1.json()
    assert p1["ok_to_share"] is False

    # Upload approved photo (ok_to_share=True)
    up2 = client.post(
        "/api/admin/operational-settings/ai-photos",
        files={"file": ("lobby.png", png_bytes, "image/png")},
        data={"label": "Studio Lobby", "ok_to_share": "true"},
        headers=headers,
    )
    assert up2.status_code == 201, up2.text
    p2 = up2.json()
    assert p2["ok_to_share"] is True

    # List & serve image
    lst = client.get("/api/admin/operational-settings/ai-photos", headers=headers)
    assert lst.status_code == 200
    assert lst.json()["total"] == 2

    img_resp = client.get(p2["image_url"], headers=headers)
    assert img_resp.status_code == 200
    assert img_resp.headers["content-type"].startswith("image/png")

    # Path traversal rejection if DB row were tampered
    tampered = db_session.query(AiPhotoAsset).filter(AiPhotoAsset.id == p1["id"]).first()
    orig_path = tampered.file_path
    tampered.file_path = "../../etc/passwd"
    db_session.commit()
    trav_resp = client.get(p1["image_url"], headers=headers)
    assert trav_resp.status_code == 400
    tampered.file_path = orig_path
    db_session.commit()

    # Tool definition present only when allow_booking_mutations=True
    assert any(
        d["function"]["name"] == "send_ai_photos"
        for d in get_assistant_tool_definitions(allow_booking_mutations=True)
    )
    assert not any(
        d["function"]["name"] == "send_ai_photos"
        for d in get_assistant_tool_definitions(allow_booking_mutations=False)
    )

    # send_ai_photos refuses unapproved photo_id
    ctx = RuntimeContext(
        tenant_id=tenant.id,
        provider_id=provider.id,
        channel_type="sms",
        conversation_id=str(conv.id),
    )
    ctx.set_flag("customer_turn_ref", "turn-photo-1")
    unapproved_res = send_ai_photos_tool(ctx, photo_ids=[p1["id"]], db=db_session)
    assert unapproved_res["success"] is False

    # send_ai_photos succeeds with empty caption AND does NOT deduplicate the AI text reply for the same turn!
    approved_res = send_ai_photos_tool(ctx, photo_ids=[p2["id"]], caption="", db=db_session)
    assert approved_res["success"] is True
    assert approved_res["sent_count"] == 1
    assert approved_res["photo_ids"] == [p2["id"]]
    assert "file_path" not in approved_res

    photo_msg = db_session.query(SmsMessage).filter(SmsMessage.id == approved_res["message_id"]).first()
    assert photo_msg is not None
    assert photo_msg.body == ""
    assert photo_msg.status == "draft"
    assert photo_msg.customer_turn_ref == "turn-photo-1:photos"
    assert len(photo_msg.ai_metadata["attachments"]) == 1

    # Now enqueue the AI's text reply for the same turn_ref -> must NOT be deduplicated!
    text_msg = enqueue_outbound_message_transactional(
        db_session,
        account=account,
        conversation=conv,
        body="Here is a photo of our studio lobby!",
        author_type="ai",
        status="draft",
        customer_turn_ref="turn-photo-1",
    )
    assert text_msg.id != photo_msg.id
    assert text_msg.body == "Here is a photo of our studio lobby!"

    # Patch & delete photo
    patch_resp = client.patch(
        f"/api/admin/operational-settings/ai-photos/{p1['id']}",
        json={"label": "Updated Label", "ok_to_share": True},
        headers=headers,
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["ok_to_share"] is True

    del_resp = client.delete(
        f"/api/admin/operational-settings/ai-photos/{p1['id']}",
        headers=headers,
    )
    assert del_resp.status_code == 200


# ---------------------------------------------------------------------------
# 7. Editable Business Variables, New Tokens & Safe Single-Brace Substitution
# ---------------------------------------------------------------------------


def test_editable_business_variables_and_safe_single_brace(client, db_session):
    tenant, _admin, headers = _seed_tenant_admin(db_session, "vars", tz="UTC")
    db_session.add(AddOn(tenant_id=tenant.id, name="Hot Stones", price=30.0, active=True))
    update_operational_settings(
        db_session,
        tenant.id,
        {"arrival_parking_instructions": "Free parking behind Building B."},
    )
    db_session.commit()

    put_resp = client.put(
        "/api/admin/assistant-studio/variables",
        json={
            "custom_variables": {"parking_code": "4829", "dress_code": "Smart casual"},
            "information_url": "https://studio.example.com/info",
        },
        headers=headers,
    )
    assert put_resp.status_code == 200, put_resp.text
    items_by_name = {item["name"]: item for item in put_resp.json()}
    assert items_by_name["{{information_url}}"]["resolved_value"] == "https://studio.example.com/info"
    assert items_by_name["{{information_url}}"]["editable"] is True
    assert items_by_name["{{parking_code}}"]["resolved_value"] == "4829"
    assert items_by_name["{{parking_code}}"]["source"] == "custom"
    assert items_by_name["{{parking_code}}"]["editable"] is True
    assert items_by_name["{{service_addons}}"]["resolved_value"] == "Hot Stones"
    assert items_by_name["{{booking_arrival_notes}}"]["resolved_value"] == "Free parking behind Building B."
    assert items_by_name["{{when}}"]["resolved_value"] == "today"
    assert items_by_name["{{when_day_part}}"]["resolved_value"] in ("morning", "afternoon", "evening")
    assert items_by_name["{{clock_time}}"]["resolved_value"]

    # Advisory 3: Single-brace {var} substitutes ONLY known registered/custom keys;
    # unknown {json_key} is untouched and NEVER added to unresolved_vars!
    ctx = RuntimeContext(tenant_id=tenant.id, channel_type="sms")
    unresolved: list[str] = []
    template = (
        "Info: {information_url}, Code: {parking_code}, "
        "KeepUnknownSingle: {unknown_json_key}, MissingDouble: {{missing_double}}"
    )
    rendered = default_variable_registry.interpolate(
        template, ctx, db=db_session, unresolved_vars=unresolved
    )
    assert "Info: https://studio.example.com/info" in rendered
    assert "Code: 4829" in rendered
    assert "KeepUnknownSingle: {unknown_json_key}" in rendered
    assert "MissingDouble: {{missing_double}}" in rendered
    assert unresolved == ["missing_double"]


# ---------------------------------------------------------------------------
# 8. Custom Q&A Rules, 5-Turn Anti-Banter Guardrail & Bulk Operational Utilities
# ---------------------------------------------------------------------------


def test_custom_qa_rules_anti_banter_and_bulk_utilities(client, db_session, monkeypatch):
    tenant_a, _admin_a, headers_a = _seed_tenant_admin(db_session, "qa-a")
    tenant_b, _admin_b, _headers_b = _seed_tenant_admin(db_session, "qa-b")
    prov_a, _ = _seed_provider_and_service(db_session, tenant_a, "qa-a")
    prov_b, _ = _seed_provider_and_service(db_session, tenant_b, "qa-b")

    acct_a, conv_a = _seed_sms_conversation(db_session, tenant_a, prov_a, ai_mode="draft")
    acct_b, conv_b = _seed_sms_conversation(db_session, tenant_b, prov_b, ai_mode="draft")

    # Configure Custom Q&A rule on Tenant A
    put_qa = client.put(
        "/api/admin/operational-settings",
        json={
            "custom_qa_rules": [
                {
                    "id": "rule-parking",
                    "trigger": "where do i park",
                    "reply": "Park in the rear lot off Oak St.",
                    "enabled": True,
                }
            ]
        },
        headers=headers_a,
    )
    assert put_qa.status_code == 200

    # Ensure OpenAI is NOT configured -> proves Custom Q&A matches deterministically pre-LLM!
    monkeypatch.setattr(settings, "OPENAI_API_KEY", "")
    in_msg = SmsMessage(
        tenant_id=tenant_a.id,
        provider_id=prov_a.id,
        sms_account_id=acct_a.id,
        conversation_id=conv_a.id,
        body="Hey where do I park when I arrive?",
        normalized_body="hey where do i park when i arrive?",
        direction="inbound",
        author_type="customer",
        status="received",
        customer_turn_ref="qa-turn-1",
        occurred_at=datetime.now(timezone.utc),
        received_at=datetime.now(timezone.utc),
    )
    db_session.add(in_msg)
    db_session.commit()

    ran = asyncio.run(
        ai_orchestrator.run_ai_orchestration(
            db_session,
            account=acct_a,
            conversation=conv_a,
            turn_ref="qa-turn-1",
            ai_mode="draft",
            source_message_id=in_msg.id,
        )
    )
    assert ran is True
    qa_draft = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == conv_a.id,
            SmsMessage.customer_turn_ref == "qa-turn-1",
            SmsMessage.author_type == "ai",
        )
        .first()
    )
    assert qa_draft is not None
    assert "rear lot off Oak St" in qa_draft.body

    # 5-Turn Anti-Banter Wind-Up Guardrail (both SMS & BootCamp dicts)
    banter_history = [
        {"role": "persona", "text": "Hey how is the weather?"},
        {"role": "tori", "text": "Pretty nice today!"},
        {"role": "persona", "text": "Do you like dogs?"},
        {"role": "tori", "text": "Yes, dogs are great."},
        {"role": "persona", "text": "My neighbor has a golden retriever."},
        {"role": "tori", "text": "Sounds lovely!"},
        {"role": "persona", "text": "Have you watched any good movies lately?"},
        {"role": "tori", "text": "I mostly focus on appointments here."},
        {"role": "persona", "text": "Anyway just bored and chatting haha"},
    ]
    assert evaluate_anti_banter_windup(banter_history, banter_history[-1]["text"]) == ANTI_BANTER_WINDUP_REPLY
    # Reset if latest turn has booking intent
    assert evaluate_anti_banter_windup(banter_history, "Can I book tomorrow at 2pm?") is None

    # BootCamp wiring (Advisory 1): fires AFTER _is_openai_available() check
    monkeypatch.setattr(bootcamp_service, "_is_openai_available", lambda: True)
    bc_reply, bc_note = bootcamp_service.generate_bootcamp_tori_reply(
        history=banter_history,
        style_profile={},
        settings_data={},
        scenario={},
    )
    assert bc_reply == ANTI_BANTER_WINDUP_REPLY
    assert bc_note is None

    # Bulk operational utilities: tenant-isolated clear-pending-drafts & clear-review-tags
    draft_b = SmsMessage(
        tenant_id=tenant_b.id,
        provider_id=prov_b.id,
        sms_account_id=acct_b.id,
        conversation_id=conv_b.id,
        body="Tenant B draft must survive",
        normalized_body="tenant b draft must survive",
        direction="draft",
        author_type="ai",
        status="draft",
        occurred_at=datetime.now(timezone.utc),
        received_at=datetime.now(timezone.utc),
    )
    conv_a.state = "needs-review"
    conv_b.state = "needs-review"
    db_session.add(draft_b)
    db_session.commit()

    clr_drafts = client.post(
        "/api/admin/sms/conversations/clear-pending-drafts",
        headers=headers_a,
    )
    assert clr_drafts.status_code == 200
    assert clr_drafts.json()["cleared_drafts"] >= 1
    db_session.refresh(qa_draft)
    db_session.refresh(draft_b)
    assert qa_draft.status == "discarded"
    assert draft_b.status == "draft"  # Tenant B untouched!

    clr_tags = client.post(
        "/api/admin/sms/conversations/clear-review-tags",
        headers=headers_a,
    )
    assert clr_tags.status_code == 200
    assert clr_tags.json()["cleared_conversations"] == 1
    db_session.refresh(conv_a)
    db_session.refresh(conv_b)
    assert conv_a.state == "auto-reply"
    assert conv_b.state == "needs-review"  # Tenant B untouched!
