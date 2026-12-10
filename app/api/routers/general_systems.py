"""Plugin state and GDPR consent routes.

Plugin states allow admins to toggle feature flags at runtime without
redeploying.  GDPR consent logs record each client consent decision
with an IP address for compliance auditing.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.orm import Session

from ..deps import get_current_admin, get_current_tenant, get_db, DatabaseId
from ...core.config import settings
from ...models.general_systems import GdprConsent, PluginState
from ...models.client import Client
from ...models.tenant import Tenant
from ...schemas.general_systems import (
    ChatwootGovernanceLinksResponse,
    GdprConsentCreate,
    GdprConsentListResponse,
    GdprConsentOut,
    GdprConsentResponse,
    PluginStateCreate,
    PluginStateListResponse,
    PluginStateOut,
    PluginStateResponse,
    PluginStateUpdate,
)

router = APIRouter(tags=["system"])
public_router = APIRouter(tags=["public-gdpr"])


# ─── Plugin States ────────────────────────────────────────────────────────────

@router.get("/api/admin/plugin-states", response_model=PluginStateListResponse)
def list_plugin_states(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
) -> dict:
    """Return all plugin state toggles."""
    states = db.query(PluginState).filter(PluginState.tenant_id == tenant.id).order_by(PluginState.name.asc()).all()
    return {"ok": True, "data": states}


@router.post("/api/admin/plugin-states", response_model=PluginStateResponse, status_code=status.HTTP_201_CREATED)
def upsert_plugin_state(
    state_in: PluginStateCreate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
) -> dict:
    """Create or update a plugin state toggle."""
    existing = db.query(PluginState).filter(
        PluginState.name == state_in.name,
        PluginState.tenant_id == tenant.id,
    ).first()
    if existing:
        existing.is_enabled = state_in.is_enabled
        db.commit()
        db.refresh(existing)
        return {"ok": True, "data": existing}
    state = PluginState(**state_in.model_dump(), tenant_id=tenant.id)
    db.add(state)
    db.commit()
    db.refresh(state)
    return {"ok": True, "data": state}


@router.put("/api/admin/plugin-states/{name}", response_model=PluginStateResponse)
def toggle_plugin_state(
    name: str,
    update: PluginStateUpdate,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
) -> dict:
    """Toggle a plugin on or off by name."""
    state = db.query(PluginState).filter(
        PluginState.name == name,
        PluginState.tenant_id == tenant.id,
    ).first()
    if not state:
        raise HTTPException(status_code=404, detail="Plugin state not found")
    state.is_enabled = update.is_enabled
    db.commit()
    db.refresh(state)
    return {"ok": True, "data": state}


# ─── GDPR Consent ─────────────────────────────────────────────────────────────

@public_router.post("/api/public/gdpr-consent", response_model=GdprConsentResponse, status_code=status.HTTP_201_CREATED)
def record_gdpr_consent(
    consent_in: GdprConsentCreate,
    request: Request,
    db: Session = Depends(get_db),
) -> dict:
    """Record a client's GDPR or privacy consent decision.

    The IP address is taken from the incoming request if not supplied.
    """
    client = db.query(Client).filter(Client.id == consent_in.client_id).first()
    if not client:
        raise HTTPException(status_code=404, detail="Client not found")
    ip = consent_in.ip_address or (request.client.host if request.client else "unknown")
    consent = GdprConsent(
        tenant_id=client.tenant_id,
        client_id=consent_in.client_id,
        consent_type=consent_in.consent_type,
        is_approved=consent_in.is_approved,
        ip_address=ip,
    )
    db.add(consent)
    db.commit()
    db.refresh(consent)
    return {"ok": True, "data": consent}


@router.get("/api/admin/gdpr-consents", response_model=GdprConsentListResponse)
def list_gdpr_consents(
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin),
    current_tenant: Tenant = Depends(get_current_tenant),
) -> dict:
    """Return all GDPR consent log entries (admin only)."""
    consents = (
        db.query(GdprConsent)
        .filter(GdprConsent.tenant_id == current_tenant.id)
        .order_by(GdprConsent.created_at.desc())
        .all()
    )
    return {"ok": True, "data": consents}


@router.get("/api/admin/gdpr-consents/{client_id}", response_model=GdprConsentListResponse)
def list_gdpr_consents_for_client(
    client_id: DatabaseId,
    db: Session = Depends(get_db),
    current_user=Depends(get_current_admin),
    current_tenant: Tenant = Depends(get_current_tenant),
) -> dict:
    """Return all GDPR consent entries for a specific client."""
    consents = (
        db.query(GdprConsent)
        .filter(
            GdprConsent.tenant_id == current_tenant.id,
            GdprConsent.client_id == client_id,
        )
        .order_by(GdprConsent.created_at.desc())
        .all()
    )
    return {"ok": True, "data": consents}
 
 
 # ─── Platform Governance ──────────────────────────────────────────────────────
 
@router.get(
    "/api/admin/governance/chatwoot-links",
    response_model=ChatwootGovernanceLinksResponse,
    tags=["governance", "system"],
)
def get_governance_chatwoot_links(
    tenant: Tenant = Depends(get_current_tenant),
    current_user=Depends(get_current_admin),
) -> dict:
    """Return platform governance deep links for Chatwoot SuperAdmin and tenant account console."""
    base_url = (settings.CHATWOOT_BASE_URL or "http://localhost:4000").rstrip("/")
    super_admin_url = f"{base_url}/super_admin"
    account_url = (
        f"{base_url}/app/accounts/{tenant.chatwoot_account_id}"
        if tenant.chatwoot_account_id
        else None
    )
    return {
        "ok": True,
        "super_admin_url": super_admin_url,
        "account_url": account_url,
        "chatwoot_account_id": tenant.chatwoot_account_id,
        "base_url": base_url,
    }
