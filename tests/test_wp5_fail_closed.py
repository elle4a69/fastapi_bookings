"""WP5-B (B-SF2) fail-closed regression tests.

Covers:
1. Diagnostics metrics endpoint fails closed with HTTP 503 when DB query fails.
2. Public client placeholder endpoints (/terms and /password-reset/request) fail closed with HTTP 501.
3. Platform billing portal-session fails closed with HTTP 502 when Stripe raises an exception,
   even if FLEXPRICE_SANDBOX_PORTAL_URL is configured.
4. Production environment rejects non-empty FLEXPRICE_SANDBOX_PORTAL_URL at config validation
   and never uses sandbox portal URL in runtime billing portal handler.
"""

from datetime import datetime, timezone
from unittest.mock import MagicMock
import sys
import types

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.core.config import Settings, settings
from app.core.security import create_access_token, get_password_hash
from app.db.database import get_db
from app.main import app
from app.models.tenant import Tenant
from app.models.user import User
from app.services.platform_billing.flexprice_client import flexprice_client


def _seed_tenant_and_owner(db_session: Session, slug: str) -> tuple[Tenant, User, str]:
    tenant = Tenant(
        name=f"FailClosed {slug}",
        subdomain=f"fc-{slug}",
        subscription_tier="starter",
        status="active",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(tenant)
    db_session.commit()
    db_session.refresh(tenant)

    owner = User(
        login=f"owner_{slug}",
        email=f"owner_{slug}@example.com",
        password_hash=get_password_hash("Password123!"),
        role="owner",
        tenant_id=tenant.id,
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(owner)
    db_session.commit()
    db_session.refresh(owner)

    token = create_access_token(data={"sub": str(owner.id), "tenant_id": tenant.id})
    return tenant, owner, token


def test_diagnostics_metrics_returns_503_on_db_failure(client: TestClient):
    """GET /api/public/diagnostics/metrics must fail closed with 503 on DB error."""
    broken_db = MagicMock()
    broken_db.query.side_effect = RuntimeError("database connection lost")

    prev_override = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = lambda: broken_db
    try:
        resp = client.get("/api/public/diagnostics/metrics")
    finally:
        if prev_override is not None:
            app.dependency_overrides[get_db] = prev_override
        else:
            app.dependency_overrides.pop(get_db, None)

    assert resp.status_code == 503
    body = resp.json()
    assert body["status"] == "unhealthy"
    assert body["detail"] == "Diagnostics database query failed"
    assert body["metrics"] is None
    assert "rollout_mode" in body


def test_diagnostics_metrics_healthy_path_returns_200(client: TestClient):
    """GET /api/public/diagnostics/metrics preserves 200 healthy dict response when DB succeeds."""
    resp = client.get("/api/public/diagnostics/metrics")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "healthy"
    assert body["rollout_mode"] == "pgvector_primary"
    assert isinstance(body["metrics"], dict)
    assert "active_memories" in body["metrics"]
    assert "indexed_memories" in body["metrics"]


def test_public_clients_terms_returns_501(client: TestClient):
    """GET /api/public/clients/terms must fail closed with HTTP 501."""
    resp = client.get("/api/public/clients/terms")
    assert resp.status_code == 501


def test_public_clients_password_reset_requires_tenant_and_returns_501(
    client: TestClient, db_session: Session
):
    """POST /api/public/clients/password-reset/request resolves tenant then fails closed with 501."""
    tenant, _, _ = _seed_tenant_and_owner(db_session, "pwreset")

    # Missing tenant header is still rejected before reaching 501
    no_tenant_resp = client.post(
        "/api/public/clients/password-reset/request",
        json={"email": "client@example.com", "password": "secret"},
    )
    assert no_tenant_resp.status_code in (400, 404)

    # Valid tenant returns 501 Not Implemented
    resp = client.post(
        "/api/public/clients/password-reset/request",
        json={"email": "client@example.com", "password": "secret"},
        headers={"X-Tenant": tenant.subdomain},
    )
    assert resp.status_code == 501


def test_billing_portal_stripe_failure_fails_closed_502_even_with_sandbox_url(
    client: TestClient, db_session: Session, monkeypatch
):
    """When STRIPE_SECRET_KEY is configured and Stripe fails, return 502 without falling back."""
    tenant, _, token = _seed_tenant_and_owner(db_session, "stripe502")

    monkeypatch.setattr(flexprice_client, "_mock_handler", None)
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "sk_test_configured_key")
    monkeypatch.setattr(
        settings,
        "FLEXPRICE_SANDBOX_PORTAL_URL",
        "https://sandbox.example.com/should-never-be-used",
    )

    fake_stripe = types.SimpleNamespace(
        api_key=None,
        Customer=types.SimpleNamespace(
            list=MagicMock(side_effect=RuntimeError("Stripe API timeout"))
        ),
        billing_portal=types.SimpleNamespace(
            Session=types.SimpleNamespace(create=MagicMock())
        ),
    )
    monkeypatch.setitem(sys.modules, "stripe", fake_stripe)

    resp = client.post(
        "/api/billing/portal-session",
        json={"return_url": "https://example.com/billing"},
        headers={"Authorization": f"Bearer {token}", "X-Tenant": tenant.subdomain},
    )
    assert resp.status_code == 502
    assert "Billing portal provider error" in resp.text


def test_billing_portal_production_blocks_sandbox_portal_url(
    client: TestClient, db_session: Session, monkeypatch
):
    """In production, FLEXPRICE_SANDBOX_PORTAL_URL is never returned when STRIPE_SECRET_KEY is unset."""
    tenant, _, token = _seed_tenant_and_owner(db_session, "prodsandbox")

    monkeypatch.setattr(flexprice_client, "_mock_handler", None)
    monkeypatch.setattr(settings, "STRIPE_SECRET_KEY", "")
    monkeypatch.setattr(settings, "APP_ENV", "production")
    monkeypatch.setattr(
        settings,
        "FLEXPRICE_SANDBOX_PORTAL_URL",
        "https://sandbox.example.com/disallowed-in-prod",
    )

    def _fail_create_customer(*args, **kwargs):
        from app.services.platform_billing.flexprice_client import FlexpriceOutageError

        raise FlexpriceOutageError("upstream unreachable")

    monkeypatch.setattr(flexprice_client, "create_customer", _fail_create_customer)

    resp = client.post(
        "/api/billing/portal-session",
        json={"return_url": "https://example.com/billing"},
        headers={"Authorization": f"Bearer {token}", "X-Tenant": tenant.subdomain},
    )
    assert resp.status_code == 503
    assert "disallowed-in-prod" not in resp.text


@pytest.mark.parametrize("env_name", ["production", "prod"])
def test_config_rejects_flexprice_sandbox_portal_url_in_production(env_name: str):
    """Settings.validate_production_security must reject non-empty FLEXPRICE_SANDBOX_PORTAL_URL in prod."""
    with pytest.raises(ValueError, match="FLEXPRICE_SANDBOX_PORTAL_URL"):
        Settings(
            _env_file=None,
            APP_ENV=env_name,
            DATABASE_URL="postgresql://user:pass@localhost:5432/prod_db",
            SECRET_KEY="prod-strong-secret-key",
            PUBLIC_API_KEY="prod-public-api-key",
            FLEXPRICE_WEBHOOK_SECRET="prod-webhook-secret",
            FLEXPRICE_API_KEY="prod-flexprice-api-key",
            CODEX_CONTROL_CENTRE_TOKEN="prod-ccc-token",
            FLEXPRICE_SANDBOX_PORTAL_URL="https://billing.stripe.com/p/session/sandbox",
        )
