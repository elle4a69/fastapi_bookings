"""Regression tests for tenant-aliased login via /api/public/auth/config."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.core.security import get_password_hash
from app.models.tenant import Tenant
from app.models.user import User


def _seed_tenant_and_user(db_session, subdomain: str, login: str, password: str) -> tuple[Tenant, User]:
    tenant = Tenant(name=f"Tenant {subdomain}", subdomain=subdomain)
    db_session.add(tenant)
    db_session.commit()
    db_session.refresh(tenant)

    user = User(
        tenant_id=tenant.id,
        login=login,
        email=login,
        password_hash=get_password_hash(password),
        role="owner",
        is_active=True,
    )
    db_session.add(user)
    db_session.commit()
    db_session.refresh(user)
    return tenant, user


def test_public_auth_config_returns_resolved_tenant_subdomain_and_admin_login_enforces_match(
    client: TestClient,
    db_session,
):
    """GET /api/public/auth/config exposes server-resolved tenant_subdomain; POST /api/admin/auth accepts it and rejects mismatches."""
    password = "SyntheticTestPassword!42"
    tenant, user = _seed_tenant_and_user(
        db_session,
        subdomain="alias-canonical",
        login="owner@alias-canonical.test",
        password=password,
    )

    # 1. Resolve via X-Tenant (simulating reverse-proxy host/header rewrite)
    cfg_resp = client.get(
        "/api/public/auth/config",
        headers={"X-Tenant": tenant.subdomain},
    )
    assert cfg_resp.status_code == 200, cfg_resp.text
    cfg_body = cfg_resp.json()
    assert cfg_body["ok"] is True
    assert cfg_body["data"]["tenant_subdomain"] == tenant.subdomain

    # 2. Also verify host-based resolution (e.g. proxy sets Host/X-Forwarded-Host)
    host_cfg_resp = client.get(
        "/api/public/auth/config",
        headers={
            "Host": f"{tenant.subdomain}.passistant.biz",
            "X-Forwarded-Host": f"{tenant.subdomain}.passistant.biz",
            "X-Tenant": tenant.subdomain,
        },
    )
    assert host_cfg_resp.status_code == 200, host_cfg_resp.text
    assert host_cfg_resp.json()["data"]["tenant_subdomain"] == tenant.subdomain

    # 3. POST /api/admin/auth succeeds when company matches the resolved tenant_subdomain
    ok_resp = client.post(
        "/api/admin/auth",
        headers={"X-Tenant": tenant.subdomain},
        json={
            "company": cfg_body["data"]["tenant_subdomain"],
            "login": user.login,
            "password": password,
        },
    )
    assert ok_resp.status_code == 200, ok_resp.text
    ok_body = ok_resp.json()
    assert ok_body["ok"] is True
    assert ok_body["data"]["access_token"]

    # 4. POST /api/admin/auth still rejects a mismatched company (e.g. unmapped alias) with HTTP 400
    bad_resp = client.post(
        "/api/admin/auth",
        headers={"X-Tenant": tenant.subdomain},
        json={
            "company": f"{tenant.subdomain}-test",
            "login": user.login,
            "password": password,
        },
    )
    assert bad_resp.status_code == 400, bad_resp.text
    assert tenant.subdomain in bad_resp.text
