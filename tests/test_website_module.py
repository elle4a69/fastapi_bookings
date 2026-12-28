"""Automated tests for Website Builder Module.

Verifies:
- Default starter website retrieval and initialization
- Draft configuration updates (template, theme, custom colors, sections, SEO)
- Publish and unpublish toggle behavior
- AI content and copy generation
- Public website endpoint behavior (unpublished 404, preview mode, published 200)
"""

from datetime import datetime, timezone
import pytest
from fastapi import status

from app.core.security import create_access_token
from app.models.tenant import Tenant
from app.models.tenant_website import TenantWebsite
from app.models.user import User


@pytest.fixture
def website_test_env(db_session):
    """Creates a test tenant and admin user with auth headers."""
    tenant = Tenant(
        name="Serenity Wellness Spa",
        subdomain="serenity-spa",
        email="info@serenityspa.com",
        phone="+1 555-987-6543",
        address="789 Blossom Avenue, Suite 10",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(tenant)
    db_session.commit()
    db_session.refresh(tenant)

    user = User(
        tenant_id=tenant.id,
        login="admin_user",
        password_hash="fake_hash",
        role="admin",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    token = create_access_token({"sub": str(user.id)})
    headers = {
        "X-Tenant": tenant.subdomain,
        "X-Token": token,
    }
    return {
        "tenant": tenant,
        "user": user,
        "headers": headers,
    }


def test_get_admin_website_creates_default_starter(client, website_test_env):
    """GET /api/admin/website should create and return default starter content if empty."""
    headers = website_test_env["headers"]
    response = client.get("/api/admin/website", headers=headers)
    assert response.status_code == status.HTTP_200_OK
    body = response.json()
    assert body["ok"] is True
    data = body["data"]
    assert data["template_id"] == "minimalist"
    assert data["theme_id"] == "ocean_slate"
    assert data["is_published"] is False
    assert "hero" in data["sections_data"]
    assert "Serenity Wellness Spa" in data["sections_data"]["hero"]["headline"]
    assert data["sections_data"]["contact"]["address"] == "789 Blossom Avenue, Suite 10"
    assert data["sections_data"]["testimonials"]["enabled"] is False
    assert data["sections_data"]["testimonials"]["items"] == []


def test_initial_draft_uses_authoritative_services_and_existing_images_once(client, website_test_env, db_session):
    """The automatic private draft prefers persisted tenant media and is idempotent."""
    from app.models.service import Service

    tenant = website_test_env["tenant"]
    tenant.logo_url = "https://tenant.example.test/media/logo.png"
    service = Service(
        tenant_id=tenant.id,
        name="Deep Tissue Massage",
        description="Targeted massage treatment.",
        duration=60,
        price=120,
        active=True,
        is_visible=True,
        image="https://tenant.example.test/media/deep-tissue.jpg",
    )
    db_session.add(service)
    db_session.commit()

    first = client.get("/api/admin/website", headers=website_test_env["headers"])
    assert first.status_code == status.HTTP_200_OK
    first_data = first.json()["data"]
    sections = first_data["sections_data"]
    assert sections["services"]["selected_service_ids"] == [service.id]
    assert sections["services"]["show_prices"] is False
    assert sections["hero"]["bg_image_url"] == tenant.logo_url
    assert sections["about"]["image_url"] == service.image
    assert sections["draft_meta"]["is_initial_system_draft"] is True
    assert sections["testimonials"]["enabled"] is False

    # A later read must not regenerate or replace the owner's existing draft.
    sections["hero"]["headline"] = "Owner-written headline"
    saved = client.put(
        "/api/admin/website",
        json={"sections_data": sections},
        headers=website_test_env["headers"],
    )
    assert saved.status_code == status.HTTP_200_OK
    second = client.get("/api/admin/website", headers=website_test_env["headers"])
    assert second.json()["data"]["sections_data"]["hero"]["headline"] == "Owner-written headline"


def test_initial_draft_never_overwrites_an_existing_published_site(client, website_test_env, db_session):
    tenant = website_test_env["tenant"]
    existing = TenantWebsite(
        tenant_id=tenant.id,
        sections_data={"hero": {"headline": "Already live", "enabled": True}},
        is_published=True,
        seo_title="Already live",
    )
    db_session.add(existing)
    db_session.commit()

    response = client.get("/api/admin/website", headers=website_test_env["headers"])
    assert response.status_code == status.HTTP_200_OK
    assert response.json()["data"]["is_published"] is True
    assert response.json()["data"]["sections_data"]["hero"]["headline"] == "Already live"


def test_update_admin_website_draft(client, website_test_env):
    """PUT /api/admin/website should persist draft modifications."""
    headers = website_test_env["headers"]

    # First initialize
    client.get("/api/admin/website", headers=headers)

    update_payload = {
        "template_id": "wellness",
        "theme_id": "emerald_oasis",
        "custom_colors": {"primary": "#10B981", "secondary": "#064E3B"},
        "seo_title": "Serenity Wellness Spa - Organic Treatments",
        "seo_description": "Award-winning organic treatments and massages in Suite 10.",
        "sections_data": {
            "hero": {
                "headline": "Reclaim Your Inner Harmony",
                "subhead": "Deep tissue, aromatherapy, and mindfulness sessions.",
                "cta_text": "Book Session Now",
                "enabled": True,
            }
        },
    }

    put_resp = client.put("/api/admin/website", json=update_payload, headers=headers)
    assert put_resp.status_code == status.HTTP_200_OK
    data = put_resp.json()["data"]
    assert data["template_id"] == "wellness"
    assert data["theme_id"] == "emerald_oasis"
    assert data["custom_colors"]["primary"] == "#10B981"
    assert data["seo_title"] == "Serenity Wellness Spa - Organic Treatments"
    assert data["sections_data"]["hero"]["headline"] == "Reclaim Your Inner Harmony"


def test_publish_and_unpublish_website(client, website_test_env):
    """POST /api/admin/website/publish toggles live publication status."""
    headers = website_test_env["headers"]

    # Publish
    pub_resp = client.post("/api/admin/website/publish", json={"is_published": True}, headers=headers)
    assert pub_resp.status_code == status.HTTP_200_OK
    pub_data = pub_resp.json()["data"]
    assert pub_data["is_published"] is True
    assert pub_data["published_at"] is not None

    # Verify via get
    get_resp = client.get("/api/admin/website", headers=headers)
    assert get_resp.json()["data"]["is_published"] is True

    # Unpublish
    unpub_resp = client.post("/api/admin/website/publish", json={"is_published": False}, headers=headers)
    assert unpub_resp.status_code == status.HTTP_200_OK
    unpub_data = unpub_resp.json()["data"]
    assert unpub_data["is_published"] is False
    assert unpub_data["published_at"] is None


def test_ai_generate_endpoint(client, website_test_env):
    """POST /api/admin/website/ai-generate generates intelligent suggestions and copy."""
    headers = website_test_env["headers"]

    # 1. Full generation for wellness spa
    payload_wellness = {
        "prompt": "We are a serene luxury massage and wellness spa offering holistic rejuvenation",
        "action": "generate_full",
    }
    resp1 = client.post("/api/admin/website/ai-generate", json=payload_wellness, headers=headers)
    assert resp1.status_code == status.HTTP_200_OK
    data1 = resp1.json()
    assert data1["ok"] is True
    assert data1["suggested_template"] in ["wellness", "luxury"]
    assert data1["suggested_theme"] in ["emerald_oasis", "rose_gold"]
    assert "hero" in data1["generated_sections"]
    assert data1["generated_sections"]["testimonials"]["items"] == []
    assert data1["generated_sections"]["testimonials"]["enabled"] is False

    # 2. Section rewrite
    payload_rewrite = {
        "prompt": "Rewrite about section for our clinic",
        "action": "rewrite_section",
        "section_key": "about",
    }
    resp2 = client.post("/api/admin/website/ai-generate", json=payload_rewrite, headers=headers)
    assert resp2.status_code == status.HTTP_200_OK
    data2 = resp2.json()
    assert data2["rewritten_text"] is not None
    assert len(data2["rewritten_text"]) > 10

    # 3. Suggest theme
    payload_theme = {
        "prompt": "A modern medical clinic with board-certified physicians",
        "action": "suggest_theme",
    }
    resp3 = client.post("/api/admin/website/ai-generate", json=payload_theme, headers=headers)
    assert resp3.status_code == status.HTTP_200_OK
    assert resp3.json()["suggested_template"] == "clinical"
    assert resp3.json()["suggested_theme"] == "royal_indigo"


def test_public_website_endpoint(client, website_test_env):
    """GET /api/public/website enforces published status while supporting preview mode."""
    tenant = website_test_env["tenant"]
    admin_headers = website_test_env["headers"]
    public_headers = {"X-Tenant": tenant.subdomain}

    # Unpublished site without preview -> 404
    resp_404 = client.get("/api/public/website", headers=public_headers)
    assert resp_404.status_code == status.HTTP_404_NOT_FOUND

    # Unpublished site with preview=true -> 200
    resp_preview = client.get("/api/public/website?preview=true", headers=public_headers)
    assert resp_preview.status_code == status.HTTP_200_OK
    data_preview = resp_preview.json()["data"]
    assert data_preview["tenant_name"] == tenant.name
    assert data_preview["config"]["is_published"] is False

    # Publish site via admin
    client.post("/api/admin/website/publish", json={"is_published": True}, headers=admin_headers)

    # Published site -> 200
    resp_live = client.get("/api/public/website", headers=public_headers)
    assert resp_live.status_code == status.HTTP_200_OK
    data_live = resp_live.json()["data"]
    assert data_live["tenant_name"] == tenant.name
    assert data_live["config"]["is_published"] is True


def test_chat_widget_configuration_and_defaults(client, website_test_env):
    """Verifies default chat_widget configuration and updates via admin builder."""
    headers = website_test_env["headers"]

    # Initial get creates default starter config
    resp = client.get("/api/admin/website", headers=headers)
    assert resp.status_code == status.HTTP_200_OK
    sections = resp.json()["data"]["sections_data"]
    assert "chat_widget" in sections
    widget_conf = sections["chat_widget"]
    assert widget_conf["enabled"] is True
    assert "booking" in widget_conf["invitation_title"].lower()
    assert widget_conf["invitation_delay_seconds"] == 3
    assert widget_conf["show_sms_fallback"] is True

    # Update chat widget settings
    update_payload = {
        "sections_data": {
            **sections,
            "chat_widget": {
                "enabled": True,
                "invitation_title": "Have questions about our treatments?",
                "invitation_message": "Our spa specialists are here to assist you live!",
                "invitation_delay_seconds": 5,
                "show_sms_fallback": False,
            },
        },
    }
    put_resp = client.put("/api/admin/website", json=update_payload, headers=headers)
    assert put_resp.status_code == status.HTTP_200_OK
    updated_widget = put_resp.json()["data"]["sections_data"]["chat_widget"]
    assert updated_widget["invitation_title"] == "Have questions about our treatments?"
    assert updated_widget["invitation_delay_seconds"] == 5
    assert updated_widget["show_sms_fallback"] is False


def test_public_website_chat_endpoint(client, website_test_env, db_session):
    """POST /api/public/website/chat creates conversation with source 'web_chat' and returns assistant reply."""
    from app.models.sms_conversation import SmsConversation
    from app.models.service import Service

    tenant = website_test_env["tenant"]
    public_headers = {"X-Tenant": tenant.subdomain}

    # Add an active service for the tenant
    service = Service(
        tenant_id=tenant.id,
        name="Aromatherapy Massage",
        duration=60,
        price=120.0,
        active=True,
    )
    db_session.add(service)
    db_session.commit()

    # 1. Ask about opening hours
    chat_payload_1 = {
        "visitor_name": "Sarah Connor",
        "visitor_contact": "+15552349999",
        "message": "What are your opening hours?",
    }
    resp1 = client.post("/api/public/website/chat", json=chat_payload_1, headers=public_headers)
    assert resp1.status_code == status.HTTP_200_OK
    data1 = resp1.json()
    assert data1["ok"] is True
    assert data1["conversation_id"] > 0
    assert len(data1["reply"]) > 0
    assert any("hour" in data1["reply"].lower() or "open" in data1["reply"].lower() for _ in [1])
    assert len(data1["messages"]) >= 2  # Inbound visitor msg + Outbound AI reply

    conv_id = data1["conversation_id"]

    # Verify conversation in database has source 'web_chat'
    conv = db_session.query(SmsConversation).filter(SmsConversation.id == conv_id).first()
    assert conv is not None
    assert conv.source == "web_chat"
    assert conv.customer_address.startswith("web_")
    assert conv.client_id is None

    # 2. Continue conversation: ask about pricing/services
    chat_payload_2 = {
        "conversation_id": conv_id,
        "visitor_name": "Sarah Connor",
        "message": "What are your prices and services?",
    }
    resp2 = client.post("/api/public/website/chat", json=chat_payload_2, headers={**public_headers, "X-Chat-Session-Token": data1["session_token"]})
    assert resp2.status_code == status.HTTP_200_OK
    data2 = resp2.json()
    assert data2["conversation_id"] == conv_id
    assert "Aromatherapy Massage" in data2["reply"] or "services" in data2["reply"].lower()
    assert len(data2["messages"]) >= 4

    # 3. Retrieve chat history via GET /api/public/website/chat/{conversation_id}
    session_token = data2.get("session_token")
    get_resp = client.get(
        f"/api/public/website/chat/{conv_id}",
        headers={**public_headers, "X-Chat-Session-Token": session_token},
    )
    assert get_resp.status_code == status.HTTP_200_OK
    assert len(get_resp.json()["messages"]) >= 4

    # 4. Also test passing tenant_id directly in body without X-Tenant header
    direct_payload = {
        "tenant_id": tenant.id,
        "visitor_name": "John Doe",
        "visitor_contact": "john@example.com",
        "message": "Hi, I have a quick question about bookings",
    }
    resp3 = client.post("/api/public/website/chat", json=direct_payload)
    assert resp3.status_code == status.HTTP_200_OK
    assert resp3.json()["ok"] is True
    assert resp3.json()["conversation_id"] > 0


def test_public_website_chat_handoff_and_error_fail_closed(
    client, website_test_env, db_session, monkeypatch
):
    """Unmatched/handoff web chat routes to staff review as system message; engine errors return 503."""
    from app.models.sms_conversation import SmsConversation
    from app.models.sms_message import SmsMessage
    from app.models.sms_outbox import SmsConversationEvent

    tenant = website_test_env["tenant"]
    tenant.phone = None
    db_session.commit()
    public_headers = {"X-Tenant": tenant.subdomain}

    # 1. Handoff / unmatched general inquiry -> state=needs-review, author_type=system, no fake phone
    handoff_payload = {
        "visitor_name": "Alex Morgan",
        "visitor_contact": "alex@example.test",
        "message": "Can you advise on a complex post-surgery custom protocol?",
    }
    resp_handoff = client.post(
        "/api/public/website/chat", json=handoff_payload, headers=public_headers
    )
    assert resp_handoff.status_code == status.HTTP_200_OK
    data_handoff = resp_handoff.json()
    assert data_handoff["ok"] is True
    assert "+1 (555) 234-5678" not in data_handoff["reply"]

    conv = (
        db_session.query(SmsConversation)
        .filter(SmsConversation.id == data_handoff["conversation_id"])
        .first()
    )
    assert conv is not None
    assert conv.state == "needs-review"

    outbound_msgs = (
        db_session.query(SmsMessage)
        .filter(SmsMessage.conversation_id == conv.id, SmsMessage.direction == "outbound")
        .all()
    )
    assert len(outbound_msgs) == 1
    assert outbound_msgs[0].author_type == "system"

    handoff_event = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == conv.id,
            SmsConversationEvent.type == "web_chat_handoff_required",
        )
        .first()
    )
    assert handoff_event is not None

    # 2. Rules engine exception -> state=needs-review, web_chat_error event, HTTP 503, no AI message
    def _boom(*args, **kwargs):
        raise RuntimeError("Rules engine DB failure")

    monkeypatch.setattr("app.api.routers.website._resolve_public_website_static_faq", _boom)

    err_payload = {
        "visitor_name": "Jordan Lee",
        "visitor_contact": "jordan@example.test",
        "message": "Do you support custom team bookings for large events?",
    }
    resp_err = client.post(
        "/api/public/website/chat", json=err_payload, headers=public_headers
    )
    assert resp_err.status_code == status.HTTP_503_SERVICE_UNAVAILABLE

    err_conv = (
        db_session.query(SmsConversation)
        .join(SmsConversationEvent, SmsConversationEvent.conversation_id == SmsConversation.id)
        .filter(SmsConversationEvent.type == "web_chat_error")
        .first()
    )
    assert err_conv is not None
    assert err_conv.state == "needs-review"

    ai_msgs = (
        db_session.query(SmsMessage)
        .filter(
            SmsMessage.conversation_id == err_conv.id,
            SmsMessage.author_type == "ai",
        )
        .all()
    )
    assert ai_msgs == []

    err_event = (
        db_session.query(SmsConversationEvent)
        .filter(
            SmsConversationEvent.conversation_id == err_conv.id,
            SmsConversationEvent.type == "web_chat_error",
        )
        .first()
    )
    assert err_event is not None


def test_website_chat_session_ownership(client, website_test_env, db_session):
    from app.models.client import Client
    from app.models.sms_conversation import SmsConversation
    from app.models.sms_message import SmsMessage
    from app.models.sms_outbox import SmsConversationEvent
    tenant = website_test_env["tenant"]
    existing = Client(tenant_id=tenant.id, phone="+61400111222", name="old alias")
    db_session.add(existing)
    db_session.commit()
    headers = {"X-Tenant": tenant.subdomain}
    payload = {"visitor_contact": existing.phone, "message": "What are your hours?"}
    first = client.post("/api/public/website/chat", json=payload, headers=headers)
    second = client.post("/api/public/website/chat", json=payload, headers=headers)
    assert first.status_code == second.status_code == 200
    one, two = first.json(), second.json()
    assert one["conversation_id"] != two["conversation_id"]
    assert db_session.get(SmsConversation, one["conversation_id"]).client_id is None
    event = db_session.query(SmsConversationEvent).filter_by(conversation_id=one["conversation_id"], type="web_chat_message").one()
    assert event.meta["visitor_contact_unverified"] == existing.phone
    staff_path = f"/api/admin/sms/conversations/{one['conversation_id']}/website-contact"
    assert client.get(staff_path, headers=headers).status_code in (401, 403)
    staff_response = client.get(staff_path, headers=website_test_env["headers"])
    assert staff_response.status_code == 200
    assert staff_response.json() == {"contact_unverified": existing.phone}
    before = db_session.query(SmsMessage).filter_by(conversation_id=one["conversation_id"]).count()
    continuing = {"conversation_id": one["conversation_id"], "message": "What are your hours?"}
    assert client.post("/api/public/website/chat", json=continuing, headers=headers).status_code == 403
    assert client.post("/api/public/website/chat", json=continuing, headers={**headers, "X-Chat-Session-Token": two["session_token"]}).status_code == 403
    assert client.get(f"/api/public/website/chat/{one['conversation_id']}", headers={**headers, "X-Chat-Session-Token": two["session_token"]}).status_code == 403
    assert db_session.query(SmsMessage).filter_by(conversation_id=one["conversation_id"]).count() == before
    ok = client.post("/api/public/website/chat", json=continuing, headers={**headers, "X-Chat-Session-Token": one["session_token"]})
    assert ok.status_code == 200
    assert len(ok.json()["messages"]) == before + 2
    other = Tenant(name="Other synthetic tenant", subdomain="other-chat", email="other@example.test")
    db_session.add(other)
    db_session.commit()
    other_user = User(tenant_id=other.id, login="other-chat-admin", password_hash="fake_hash", role="admin")
    db_session.add(other_user)
    db_session.commit()
    other_headers = {"X-Tenant": other.subdomain, "X-Token": create_access_token({"sub": str(other_user.id)})}
    assert client.get(staff_path, headers=other_headers).status_code == 404
    assert client.post("/api/public/website/chat", json={**continuing, "tenant_id": other.id}, headers={"X-Chat-Session-Token": one["session_token"]}).status_code == 403
    assert client.get(f"/api/public/website/chat/{one['conversation_id']}", headers={"X-Tenant": other.subdomain, "X-Chat-Session-Token": one["session_token"]}).status_code == 404


def test_editorial_noir_template_and_default_booking_form_slug(client, website_test_env, db_session):
    """Verifies editorial_noir, crimson_noir, header/gallery/booking_form_slug persistence and default_booking_form_slug."""
    from app.models.booking_form import BookingForm
    from app.schemas.booking_form import DEFAULT_ENABLED_MODULES, DEFAULT_MODULE_ORDER

    tenant = website_test_env["tenant"]
    admin_headers = website_test_env["headers"]
    public_headers = {"X-Tenant": tenant.subdomain}

    # Before any booking form exists, preview returns default_booking_form_slug=None
    preview_empty = client.get("/api/public/website?preview=true", headers=public_headers)
    assert preview_empty.status_code == status.HTTP_200_OK
    assert preview_empty.json()["data"]["default_booking_form_slug"] is None

    # Create an inactive form and a soft-deleted form (must be ignored)
    inactive_form = BookingForm(
        tenant_id=tenant.id,
        name="Inactive Form",
        slug="inactive-form",
        active=False,
        module_order=list(DEFAULT_MODULE_ORDER),
        enabled_modules=dict(DEFAULT_ENABLED_MODULES),
        predefined_values={},
    )
    deleted_form = BookingForm(
        tenant_id=tenant.id,
        name="Deleted Form",
        slug="deleted-form",
        active=True,
        deleted_at=datetime.now(timezone.utc),
        module_order=list(DEFAULT_MODULE_ORDER),
        enabled_modules=dict(DEFAULT_ENABLED_MODULES),
        predefined_values={},
    )
    first_active = BookingForm(
        tenant_id=tenant.id,
        name="Editorial Steps Form",
        slug="editorial-book",
        active=True,
        module_order=list(DEFAULT_MODULE_ORDER),
        enabled_modules=dict(DEFAULT_ENABLED_MODULES),
        predefined_values={},
    )
    second_active = BookingForm(
        tenant_id=tenant.id,
        name="Secondary Form",
        slug="secondary-book",
        active=True,
        module_order=list(DEFAULT_MODULE_ORDER),
        enabled_modules=dict(DEFAULT_ENABLED_MODULES),
        predefined_values={},
    )
    db_session.add_all([inactive_form, deleted_form, first_active, second_active])
    db_session.commit()

    # Save Editorial Noir configuration with header, gallery, and explicit booking_form_slug
    update_payload = {
        "template_id": "editorial_noir",
        "theme_id": "crimson_noir",
        "sections_data": {
            "header": {
                "show_admin_login": True,
                "admin_login_label": "Staff Sign In",
            },
            "hero": {
                "eyebrow": "Private Studio",
                "headline": "Serenity Wellness",
                "subhead": "Tailored restorative sessions.",
                "bg_image_url": "https://images.unsplash.com/photo-1540555700478-4be289fbecef",
                "enabled": True,
            },
            "about": {
                "headline": "About Us",
                "story": "Calm, unhurried care.\n\nBook your session below.",
                "enabled": True,
            },
            "gallery": {
                "enabled": True,
                "headline": "Selected moments.",
                "note": "Photos & film",
                "items": [
                    {
                        "type": "image",
                        "url": "https://images.unsplash.com/photo-1519494026892-80bbd2d6fd0d",
                        "alt": "Studio interior",
                    },
                    {
                        "type": "video",
                        "url": "/api/public/media/studio-reel.mp4",
                        "alt": "Studio film",
                    },
                ],
            },
            "booking": {
                "enabled": True,
                "headline": "Ready when you are.",
                "subhead": "Choose your treatment and preferred time.",
                "booking_mode": "fastapi",
                "booking_form_slug": "editorial-book",
            },
        },
    }

    put_resp = client.put("/api/admin/website", json=update_payload, headers=admin_headers)
    assert put_resp.status_code == status.HTTP_200_OK
    saved = put_resp.json()["data"]
    assert saved["template_id"] == "editorial_noir"
    assert saved["theme_id"] == "crimson_noir"
    assert saved["sections_data"]["header"]["show_admin_login"] is True
    assert len(saved["sections_data"]["gallery"]["items"]) == 2
    assert saved["sections_data"]["booking"]["booking_form_slug"] == "editorial-book"

    # Publish and verify GET /api/public/website returns default_booking_form_slug + config
    pub_resp = client.post("/api/admin/website/publish", json={"is_published": True}, headers=admin_headers)
    assert pub_resp.status_code == status.HTTP_200_OK

    pub_site = client.get("/api/public/website", headers=public_headers)
    assert pub_site.status_code == status.HTTP_200_OK
    pub_data = pub_site.json()["data"]
    assert pub_data["default_booking_form_slug"] == "editorial-book"
    assert pub_data["config"]["template_id"] == "editorial_noir"
    assert pub_data["config"]["theme_id"] == "crimson_noir"
    assert pub_data["config"]["sections_data"]["header"]["show_admin_login"] is True
    assert pub_data["config"]["sections_data"]["gallery"]["items"][1]["type"] == "video"
    assert pub_data["config"]["sections_data"]["booking"]["booking_form_slug"] == "editorial-book"


def test_website_sanitiser_validates_gallery_video_and_media_urls():
    """website_sanitiser enforces domain and scheme rules on gallery, video, and media fields."""
    from app.services.business_assistant.website_sanitiser import (
        WebsiteContentSafetyError,
        validate_and_sanitise_website_content,
    )

    # Valid relative and approved CDN URLs pass
    valid_payload = {
        "sections_data": {
            "gallery": {
                "items": [
                    {"type": "image", "url": "https://images.unsplash.com/photo-123", "alt": "Portrait"},
                    {"type": "video", "url": "/api/public/media/clip.mp4", "alt": "Clip"},
                ]
            },
            "video_url": "https://cdn.fastapibookings.com/tenant/reel.mp4",
            "media_url": "https://assets.fastapibookings.com/tenant/hero.webp",
        }
    }
    assert validate_and_sanitise_website_content(valid_payload) == valid_payload

    # Untrusted external host in gallery item fails closed
    with pytest.raises(WebsiteContentSafetyError, match="Unauthorized asset domain"):
        validate_and_sanitise_website_content(
            {
                "sections_data": {
                    "gallery": {
                        "items": [
                            {"type": "image", "url": "https://evil-untrusted.example/pic.jpg"},
                        ]
                    }
                }
            }
        )

    # Untrusted external host in video field fails closed
    with pytest.raises(WebsiteContentSafetyError, match="Unauthorized asset domain"):
        validate_and_sanitise_website_content(
            {"sections_data": {"hero": {"video_url": "https://malicious.example/vid.mp4"}}}
        )

    # Untrusted external host in media field fails closed
    with pytest.raises(WebsiteContentSafetyError, match="Unauthorized asset domain"):
        validate_and_sanitise_website_content(
            {"sections_data": {"about": {"media_url": "https://malicious.example/asset.png"}}}
        )

    # Dangerous javascript: scheme in gallery item fails closed
    with pytest.raises(WebsiteContentSafetyError):
        validate_and_sanitise_website_content(
            {
                "sections_data": {
                    "gallery": {
                        "items": [
                            {"type": "video", "url": "javascript:alert(1)"},
                        ]
                    }
                }
            }
        )

