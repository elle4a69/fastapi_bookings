"""Security tests for deactivated users, platform-owner plugin states, and production config guards."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from app.core.config import Settings, settings
from app.core.security import create_access_token, get_password_hash
from app.models.tenant import Tenant
from app.models.user import User


def _seed_tenant(db_session, suffix: str) -> Tenant:
    tenant = Tenant(name=f"Sec Tenant {suffix}", subdomain=f"sec-{suffix}")
    db_session.add(tenant)
    db_session.commit()
    db_session.refresh(tenant)
    return tenant


def test_deactivated_user_rejected_on_admin_login_and_hs256(client: TestClient, db_session):
    """Deactivated users cannot log in via /api/admin/auth (403) or use existing HS256 JWTs (401)."""
    tenant = _seed_tenant(db_session, "deact-user")
    user = User(
        tenant_id=tenant.id,
        login="inactive-admin@example.com",
        password_hash=get_password_hash("CorrectHorseBatteryStaple!1"),
        role="owner",
        is_active=False,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)

    # 1. admin_login must reject deactivated user with 403
    login_resp = client.post(
        "/api/admin/auth",
        headers={"X-Tenant": tenant.subdomain},
        json={
            "company": tenant.subdomain,
            "login": user.login,
            "password": "CorrectHorseBatteryStaple!1",
        },
    )
    assert login_resp.status_code == 403
    assert "deactivated" in login_resp.text.lower()

    # 2. Existing HS256 JWT must be rejected with 401
    token = create_access_token({"sub": str(user.id), "tenant_id": tenant.id})
    me_resp = client.get(
        "/api/admin/auth/me",
        headers={"X-Tenant": tenant.subdomain, "X-Token": token},
    )
    assert me_resp.status_code == 401
    assert "deactivated" in me_resp.text.lower()


def test_deactivated_platform_owner_rejected_on_platform_endpoints(client: TestClient, db_session):
    """Deactivated platform owners are rejected on HS256 and ignored by LOCAL_AUTH_BYPASS."""
    po = User(
        tenant_id=None,
        login="inactive-po@example.com",
        password_hash=get_password_hash("SecretPass123!"),
        role="platform_owner",
        is_platform_owner=True,
        is_active=False,
    )
    db_session.add(po)
    db_session.commit()
    db_session.refresh(po)

    # 1. HS256 token for deactivated platform owner -> 401
    po_token = create_access_token({"sub": str(po.id), "role": "platform_owner"})
    resp = client.get(
        "/api/admin/platform/billing/tenants",
        headers={"Authorization": f"Bearer {po_token}"},
    )
    assert resp.status_code == 401
    assert "deactivated" in resp.text.lower()

    # 2. LOCAL_AUTH_BYPASS must not authenticate an inactive platform owner
    with patch.object(settings, "LOCAL_AUTH_BYPASS", True):
        bypass_resp = client.get(
            "/api/admin/platform/billing/tenants",
            headers={"X-Token": "local-development-bypass"},
        )
        # Either 503 (no active platform owner) or 200 only if another active PO exists in DB;
        # verify the inactive PO is never returned as active bypass user if no active PO exists.
        active_po_exists = (
            db_session.query(User)
            .filter(
                User.is_active.is_(True),
                (User.is_platform_owner.is_(True))
                | (User.is_superuser.is_(True))
                | (User.role == "platform_owner"),
            )
            .first()
            is not None
        )
        if not active_po_exists:
            assert bypass_resp.status_code == 503


def test_platform_owner_with_null_tenant_id_can_manage_plugin_states(client: TestClient, db_session):
    """Platform owner (tenant_id=None) manages plugin states scoped to resolved X-Tenant without crashing."""
    tenant = _seed_tenant(db_session, "po-plugins")
    po = User(
        tenant_id=None,
        login="active-po-plugins@example.com",
        password_hash=get_password_hash("SecretPass123!"),
        role="platform_owner",
        is_platform_owner=True,
        is_active=True,
    )
    db_session.add(po)
    db_session.commit()
    db_session.refresh(po)

    headers = {
        "X-Tenant": tenant.subdomain,
        "Authorization": f"Bearer {create_access_token({'sub': str(po.id), 'role': 'platform_owner'})}",
    }

    # POST plugin state
    post_resp = client.post(
        "/api/admin/plugin-states",
        headers=headers,
        json={"name": "sms_assistant", "is_enabled": True},
    )
    assert post_resp.status_code == 201, post_resp.text
    assert post_resp.json()["data"]["is_enabled"] is True

    # GET plugin states
    get_resp = client.get("/api/admin/plugin-states", headers=headers)
    assert get_resp.status_code == 200, get_resp.text
    names = [item["name"] for item in get_resp.json()["data"]]
    assert "sms_assistant" in names

    # PUT plugin state
    put_resp = client.put(
        "/api/admin/plugin-states/sms_assistant",
        headers=headers,
        json={"is_enabled": False},
    )
    assert put_resp.status_code == 200, put_resp.text
    assert put_resp.json()["data"]["is_enabled"] is False


def _base_prod_kwargs() -> dict:
    return {
        "APP_ENV": "production",
        "LOCAL_AUTH_BYPASS": False,
        "SECRET_KEY": "prod-super-strong-secret-key",
        "PUBLIC_API_KEY": "prod-public-api-key",
        "DATABASE_URL": "postgresql+psycopg2://user:pass@db:5432/bookings",
        "NEO4J_PASSWORD": "prod-neo4j-password",
        "FLEXPRICE_WEBHOOK_SECRET": "prod-flexprice-webhook-secret",
        "FLEXPRICE_API_KEY": "prod-flexprice-api-key",
        "CODEX_CONTROL_CENTRE_TOKEN": "prod-ccc-secret-token",
    }


@pytest.mark.parametrize(
    "field_name,bad_value",
    [
        ("FLEXPRICE_WEBHOOK_SECRET", ""),
        ("FLEXPRICE_WEBHOOK_SECRET", "test-flexprice-webhook-secret"),
        ("FLEXPRICE_API_KEY", ""),
        ("FLEXPRICE_API_KEY", "test-flexprice-api-key"),
        ("CODEX_CONTROL_CENTRE_TOKEN", ""),
        ("CODEX_CONTROL_CENTRE_TOKEN", "local_secret"),
    ],
)
def test_production_config_rejects_default_or_empty_flexprice_and_codex_secrets(field_name: str, bad_value: str):
    """Production Settings validator fails closed on default or empty Flexprice/Codex secrets."""
    kwargs = _base_prod_kwargs()
    kwargs[field_name] = bad_value
    with pytest.raises(ValueError, match=field_name):
        Settings(_env_file=None, **kwargs)


def test_production_config_accepts_non_default_secrets():
    """Production Settings validator succeeds when all required production secrets are set."""
    prod_settings = Settings(_env_file=None, **_base_prod_kwargs())
    assert prod_settings.APP_ENV == "production"
