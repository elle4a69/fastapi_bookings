import json
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from app.core.security import create_access_token
from app.main import app
from app.models.addon import AddOn, ServiceAddOn
from app.models.service import Service
from app.models.tenant import Tenant
from app.models.user import User
from app.schemas.embed_configuration import EmbedRuntimeSettings
from app.services.embed_configuration import runtime_manifest


ROOT = Path(__file__).resolve().parents[1]


def test_authoritative_booking_form_paths_and_deprecations():
    schema = app.openapi()
    for path in (
        "/api/admin/booking-forms",
        "/api/admin/booking-forms/{form_id}/preview",
        "/api/public/booking-forms/{slug}",
        "/api/public/booking-forms/{slug}/resolve",
        "/api/public/booking-forms/{slug}/availability",
        "/api/public/booking-forms/{slug}/bookings",
    ):
        assert path in schema["paths"]
    assert schema["paths"]["/api/public/ui-config"]["get"]["deprecated"] is True
    assert schema["paths"]["/api/public/services"]["get"]["deprecated"] is True


def test_manifest_booking_form_paths_exist_in_openapi():
    schema_paths = set(app.openapi()["paths"])
    manifest = json.loads((ROOT / "contracts" / "route-manifest.json").read_text(encoding="utf-8"))
    for group in ("public", "admin"):
        for name, path in manifest[group].items():
            if "BookingForm" in name:
                assert path in schema_paths


def test_editorial_steps_and_crimson_noir_in_configuration_catalogue_and_manifest(client, db_session):
    tenant = Tenant(name="Editorial Studio", subdomain="editorial-studio", timezone="Australia/Melbourne")
    db_session.add(tenant)
    db_session.flush()

    admin_user = User(
        tenant_id=tenant.id,
        login="editorial_admin",
        email="admin@editorial-studio.test",
        password_hash="hashed-password",
        role="admin",
        is_active=True,
    )
    db_session.add(admin_user)
    db_session.commit()

    token = create_access_token(
        {"sub": str(admin_user.id), "role": "admin", "tenant_id": tenant.id}
    )
    resp = client.get(
        "/api/admin/booking-forms/configuration-catalogue",
        headers={"X-Token": token, "X-Tenant": tenant.subdomain},
    )
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert "editorial_steps" in data["layouts"]
    assert "crimson_noir" in data["themes"]

    runtime = EmbedRuntimeSettings(layout="editorial_steps")
    assert runtime.layout == "editorial_steps"

    form = SimpleNamespace(
        slug="editorial-intake",
        module_order=["service", "addons", "datetime", "client", "outcome"],
        enabled_modules={"service": True, "addons": True, "datetime": True, "client": True, "outcome": True},
        provider_selection_mode="optional",
        predefined_values={},
        appearance={"theme": "crimson_noir"},
        settings={"layout": "editorial_steps", "layout_mode": "editorial_steps"},
        clear_session_on_start=False,
        allow_switch_to_ada=False,
    )
    manifest = runtime_manifest(form, script_url="/static/booking-widget.js", tenant_key=tenant.subdomain)
    assert manifest["runtime"]["layout"] == "editorial_steps"
    assert manifest["appearance"]["theme"] == "crimson_noir"


def test_public_bootstrap_returns_tenant_scoped_addons_and_logo_url(client, db_session):
    tenant_a = Tenant(
        name="Tenant Alpha",
        subdomain="alpha-boot",
        timezone="Australia/Melbourne",
        logo_url="https://cdn.example.test/alpha-logo.png",
    )
    tenant_b = Tenant(
        name="Tenant Beta",
        subdomain="beta-boot",
        timezone="UTC",
        logo_url="https://cdn.example.test/beta-logo.png",
    )
    db_session.add_all([tenant_a, tenant_b])
    db_session.flush()

    svc_a = Service(tenant_id=tenant_a.id, name="Signature Session", duration=60, price=Decimal("250.00"), active=True)
    svc_b = Service(tenant_id=tenant_b.id, name="Beta Session", duration=30, price=Decimal("100.00"), active=True)
    db_session.add_all([svc_a, svc_b])
    db_session.flush()

    addon_visible = AddOn(
        tenant_id=tenant_a.id,
        name="Aromatherapy",
        description="Essential oil blend",
        price=Decimal("45.50"),
        duration=15,
        active=True,
        is_visible=True,
    )
    addon_hidden = AddOn(
        tenant_id=tenant_a.id,
        name="Hidden Extra",
        price=Decimal("20.00"),
        duration=10,
        active=True,
        is_visible=False,
    )
    addon_inactive = AddOn(
        tenant_id=tenant_a.id,
        name="Archived Extra",
        price=Decimal("30.00"),
        duration=10,
        active=False,
        is_visible=True,
    )
    addon_other_tenant = AddOn(
        tenant_id=tenant_b.id,
        name="Beta Only Extra",
        price=Decimal("99.00"),
        duration=20,
        active=True,
        is_visible=True,
    )
    db_session.add_all([addon_visible, addon_hidden, addon_inactive, addon_other_tenant])
    db_session.flush()

    db_session.add_all([
        ServiceAddOn(tenant_id=tenant_a.id, service_id=svc_a.id, add_on_id=addon_visible.id),
        ServiceAddOn(tenant_id=tenant_b.id, service_id=svc_b.id, add_on_id=addon_other_tenant.id),
    ])
    db_session.commit()

    resp = client.get("/api/public/bootstrap", headers={"X-Tenant": tenant_a.subdomain})
    assert resp.status_code == 200
    payload = resp.json()["data"]

    assert payload["tenant"]["logo_url"] == "https://cdn.example.test/alpha-logo.png"
    assert len(payload["addons"]) == 1
    returned_addon = payload["addons"][0]
    assert returned_addon["id"] == addon_visible.id
    assert returned_addon["name"] == "Aromatherapy"
    assert returned_addon["description"] == "Essential oil blend"
    assert returned_addon["price"] == 45.5
    assert returned_addon["extra_duration_minutes"] == 15
    assert returned_addon["is_visible"] is True
    assert returned_addon["service_ids"] == [svc_a.id]
