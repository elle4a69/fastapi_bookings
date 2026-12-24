from typing import Annotated, Optional

from fastapi import Depends, Header, HTTPException, Path, status, Request
from sqlalchemy.orm import Session

# Maximum positive signed 64-bit integer supported by SQLite/PostgreSQL BIGINT
MAX_DATABASE_ID: int = 9_223_372_036_854_775_807
MAX_INT32_ID: int = 2_147_483_647

# Shared bounded database identifier path parameter
DatabaseId = Annotated[
    int,
    Path(ge=1, le=MAX_DATABASE_ID, description="Unique positive database identifier"),
]

# Shared HttpOnly session cookie issued by /api/auth/login and /api/mobile/auth/login
SESSION_COOKIE_NAME: str = "assistant_ui_admin_session"

from opentelemetry import trace

from ..core.security import decode_access_token
from ..core.config import settings
from ..db.database import get_db
from ..models.user import User
from ..models.tenant import Tenant
from ..models.client import Client


def _tenant_subdomain_from_host(hostname: str | None) -> str | None:
    """Return a tenant slug only from an unambiguous tenant host.

    RFC 6761 ``*.localhost`` is supported for local development (e.g.,
    ``simplydemo.localhost``, ``clinic.localhost:7080``). Deployed hosts
    must have a tenant label plus a base domain (at least three labels), so a
    root host such as ``example.com`` cannot be mistaken for a tenant named
    ``example``. Cloud Run hosts are platform routing names, never tenants.
    """
    hostname = (hostname or "").rstrip(".").lower().strip()
    if not hostname:
        return None

    # Strip port if present (e.g. simplydemo.localhost:7080 -> simplydemo.localhost)
    if ":" in hostname:
        hostname = hostname.split(":", 1)[0].strip()

    if not hostname or hostname.endswith(".run.app"):
        return None

    labels = hostname.split(".")
    # RFC 6761: *.localhost (e.g., simplydemo.localhost, clinic.localhost)
    if len(labels) == 2 and labels[1] == "localhost":
        candidate = labels[0]
    elif len(labels) >= 3:
        # e.g., simplydemo.dev.localhost or tenant.example.com
        candidate = labels[0]
    else:
        return None

    if candidate in {"www", "api", "localhost", "127"}:
        return None
    return candidate


async def get_current_tenant(
    request: Request,
    db: Session = Depends(get_db),
) -> Tenant:
    """Resolve the active tenant from the request host subdomain.

    Prefer an unambiguous tenant hostname (including RFC 6761 *.localhost with ports).
    When no tenant hostname is present, fall back to X-Tenant or the ``tenant`` query parameter
    for isolated test and development proxies.
    """
    supplied_subdomain = request.headers.get("X-Tenant") or request.query_params.get("tenant")
    raw_host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.hostname
    host_subdomain = _tenant_subdomain_from_host(raw_host)

    if host_subdomain and supplied_subdomain:
        if host_subdomain != supplied_subdomain.lower():
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Tenant host and supplied tenant context do not match.",
            )

    subdomain = host_subdomain or supplied_subdomain

    if not subdomain:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tenant subdomain is missing or invalid. Please access via [subdomain].localhost or provide X-Tenant header.",
        )

    tenant = db.query(Tenant).filter(Tenant.subdomain == subdomain.lower()).first()
    if not tenant:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Tenant '{subdomain}' not found.",
        )
    if getattr(tenant, "status", "active") != "active":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Tenant '{subdomain}' is suspended.",
        )
    span = trace.get_current_span()
    if span and span.is_recording():
        span.set_attribute("tenant_id", str(tenant.id))
        if hasattr(tenant, "subdomain") and tenant.subdomain:
            span.set_attribute("tenant_subdomain", str(tenant.subdomain))
    if getattr(tenant, "is_sandbox", False):
        from ..core.clock import bind_request_sandbox_clock
        bind_request_sandbox_clock(db, tenant.id)
    return tenant


async def get_current_user(
    request: Request,
    x_token: Optional[str] = Header(None, alias="X-Token"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> User:
    """Retrieve the current authenticated user from Authorization, X-Token header,
    or the HttpOnly ``assistant_ui_admin_session`` cookie.

    Supports both internal HS256 tokens and Logto RS256 organization-scoped tokens.
    Scopes the lookup to the active tenant to ensure proper multi-tenant boundary isolation.
    """
    raw_token = x_token
    if isinstance(authorization, str) and authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            raw_token = parts[1]
        elif authorization:
            raw_token = authorization
    if not raw_token:
        cookie_token = request.cookies.get(SESSION_COOKIE_NAME)
        if isinstance(cookie_token, str) and cookie_token.strip():
            raw_token = cookie_token.strip()

    if settings.LOCAL_AUTH_BYPASS and raw_token == "local-development-bypass":
        user = (
            db.query(User)
            .filter(
                User.tenant_id == tenant.id,
                User.is_active.is_(True),
                User.is_platform_owner.is_(True),
            )
            .order_by(User.id)
            .first()
        )
        if user:
            return user
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Local authentication bypass is unavailable for the active tenant.",
        )

    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing access token")

    # 1. Try Logto RS256 token validation
    from ..services.identity import logto_validator, LogtoValidationError, identity_service
    from ..models.external_identity import ExternalOrganizationLink

    try:
        logto_claims = logto_validator.validate_token(raw_token, verify_aud=False)
        sub = logto_claims.get("sub")
        if not sub:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token missing subject claim")

        user = identity_service.get_user_by_external_identity(db, provider="logto", external_subject_id=sub)
        if not user:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="External identity not linked")
        if not user.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User account is deactivated")

        is_platform = (
            bool(getattr(user, "is_platform_owner", False))
            or bool(getattr(user, "is_superuser", False))
            or (getattr(user, "role", "") or "").lower() == "platform_owner"
        )
        if is_platform:
            return user

        # Check organization claim if present in Logto token
        org_id = logto_claims.get("normalized_org_id")
        if org_id:
            org_link = (
                db.query(ExternalOrganizationLink)
                .filter(
                    ExternalOrganizationLink.provider == "logto",
                    ExternalOrganizationLink.external_organization_id == org_id,
                )
                .first()
            )
            if not org_link:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Organization not linked to any active tenant",
                )
            if org_link.tenant_id != tenant.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Token organization does not match active tenant",
                )

        if user.tenant_id != tenant.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="User not found in this tenant",
            )

        return user
    except LogtoValidationError:
        # Not a Logto token or Logto validation failed, fall back to internal token decoding
        pass

    # 2. Internal HS256 JWT decoding
    payload = decode_access_token(raw_token)
    if not payload or "sub" not in payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")
    try:
        user_id = int(payload["sub"])
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload")

    # A portal-client token is not a staff identity, even when numeric IDs overlap.
    if str(payload.get("role", "")).lower() == "client" or payload.get("scope") == "client":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid staff token")

    # Enforce tenant isolation from token claim
    token_tenant_id = payload.get("tenant_id")
    if token_tenant_id is not None and token_tenant_id != tenant.id:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token not valid for active tenant")

    # Query user within active tenant scope (or platform owner for cross-tenant)
    user = db.query(User).filter(User.id == user_id, User.tenant_id == tenant.id).first()
    if not user:
        candidate = db.query(User).filter(User.id == user_id).first()
        is_platform = (
            candidate is not None
            and (
                bool(getattr(candidate, "is_platform_owner", False))
                or bool(getattr(candidate, "is_superuser", False))
                or (getattr(candidate, "role", "") or "").lower() == "platform_owner"
            )
        )
        if is_platform:
            user = candidate
        else:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found in this tenant")

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User account is deactivated")

    return user


def require_role(allowed_roles: list[str]):
    """Ensure the current user has one of the specified roles.

    'owner' and 'admin' are treated as equivalent for backward compatibility.
    If 'provider' is required or matched, ensures current_user.provider_id is present.
    """
    async def _role_checker(
        current_user: User = Depends(get_current_user),
    ) -> User:
        user_role = (current_user.role or "").lower()
        effective_roles = {r.lower() for r in allowed_roles}
        if "owner" in effective_roles:
            effective_roles.add("admin")
            effective_roles.add("platform_owner")

        if getattr(current_user, "is_platform_owner", False) and ("owner" in effective_roles or "admin" in effective_roles):
            effective_roles.add(user_role)

        if user_role not in effective_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{current_user.role}' is not authorized to perform this action.",
            )

        if user_role == "provider" and not current_user.provider_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Provider user account is not linked to an active provider record.",
            )

        return current_user

    return _role_checker


async def get_current_owner(
    current_user: User = Depends(require_role(["owner"])),
) -> User:
    """Ensure the user is an owner (or legacy admin)."""
    return current_user


async def get_current_platform_owner(
    x_token: Optional[str] = Header(None, alias="X-Token"),
    authorization: Optional[str] = Header(None, alias="Authorization"),
    db: Session = Depends(get_db),
) -> User:
    """Retrieve the current platform owner from Authorization or X-Token header without requiring an X-Tenant context.

    Strictly requires is_platform_owner=True, is_superuser=True, or role='platform_owner'.
    Tenant-level owners (role='owner' without platform flag) are strictly rejected with 403 Forbidden.
    """
    raw_token = x_token
    if isinstance(authorization, str) and authorization:
        parts = authorization.split()
        if len(parts) == 2 and parts[0].lower() == "bearer":
            raw_token = parts[1]
        elif authorization:
            raw_token = authorization

    if settings.LOCAL_AUTH_BYPASS and raw_token == "local-development-bypass":
        user = (
            db.query(User)
            .filter(
                User.is_active.is_(True),
                (User.is_platform_owner.is_(True))
                | (User.is_superuser.is_(True))
                | (User.role == "platform_owner"),
            )
            .order_by(User.id)
            .first()
        )
        if user:
            return user
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Local authentication bypass requires a platform owner account.",
        )

    if not raw_token:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Missing access token")

    # 1. Try Logto RS256 token validation
    from ..services.identity import logto_validator, LogtoValidationError, identity_service
    try:
        logto_claims = logto_validator.validate_token(raw_token, verify_aud=False)
        sub = logto_claims.get("sub")
        if sub:
            user = identity_service.get_user_by_external_identity(db, provider="logto", external_subject_id=sub)
            if not user:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="External identity not linked")
            if not user.is_active:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User account is deactivated")
            is_platform = (
                bool(getattr(user, "is_platform_owner", False))
                or bool(getattr(user, "is_superuser", False))
                or (getattr(user, "role", "") or "").lower() == "platform_owner"
            )
            if not is_platform:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: Platform owner privilege required",
                )
            return user
    except LogtoValidationError:
        pass

    # 2. Internal HS256 JWT decoding
    payload = decode_access_token(raw_token)
    if not payload or "sub" not in payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    try:
        user_id = int(payload["sub"])
    except (TypeError, ValueError):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token payload")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User account is deactivated")

    is_platform = (
        bool(getattr(user, "is_platform_owner", False))
        or bool(getattr(user, "is_superuser", False))
        or (getattr(user, "role", "") or "").lower() == "platform_owner"
    )
    if not is_platform:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Platform owner privilege required",
        )

    return user


async def require_platform_owner(
    current_user: User = Depends(get_current_user),
) -> User:
    """Require the persisted platform capability on an active user row."""
    if current_user.is_active is not True or current_user.is_platform_owner is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Platform owner privilege required",
        )
    return current_user


async def get_current_manager_or_owner(
    current_user: User = Depends(require_role(["owner", "manager"])),
) -> User:
    """Ensure the user is a manager or owner."""
    return current_user


async def get_current_provider_user(
    current_user: User = Depends(require_role(["provider"])),
) -> User:
    """Ensure the user is a provider linked to a provider record."""
    return current_user


async def get_current_staff(
    current_user: User = Depends(require_role(["owner", "manager", "provider"])),
) -> User:
    """Allow any authenticated internal staff member (owner, manager, provider)."""
    return current_user


async def get_current_admin(
    current_user: User = Depends(get_current_user),
) -> User:
    """Ensure the current user has an administrative or management role."""
    is_platform = (
        bool(getattr(current_user, "is_platform_owner", False))
        or bool(getattr(current_user, "is_superuser", False))
        or (getattr(current_user, "role", "") or "").lower() == "platform_owner"
    )
    if is_platform:
        return current_user

    if current_user.role not in {"owner", "admin", "manager"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Insufficient privileges")
    return current_user


async def get_current_tenant_user(
    current_user: User = Depends(get_current_user),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> tuple[Tenant, User]:
    """Ensure tenant and user are authenticated and tenant-isolated."""
    span = trace.get_current_span()
    if span and span.is_recording():
        span.set_attribute("tenant_id", str(tenant.id))
        if hasattr(tenant, "subdomain") and tenant.subdomain:
            span.set_attribute("tenant_subdomain", str(tenant.subdomain))
    if getattr(tenant, "is_sandbox", False):
        from ..core.clock import bind_request_sandbox_clock
        bind_request_sandbox_clock(db, tenant.id)
    return tenant, current_user


async def get_current_company(
    tenant: Tenant = Depends(get_current_tenant),
) -> str:
    """Retrieve the active tenant subdomain slug."""
    return tenant.subdomain


async def get_public_tenant(
    x_token: Optional[str] = Header(None, alias="X-Token"),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
) -> Tenant:
    """Validate public tenant for public booking intake endpoints."""
    if not x_token:
        return tenant

    if x_token == "mock-admin-token":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    payload = decode_access_token(x_token)
    if not payload or "sub" not in payload:
        return tenant
    
    sub = payload["sub"]
    # 1. If it's a public token, sub is the tenant subdomain
    if isinstance(sub, str) and sub.lower() == tenant.subdomain.lower():
        return tenant
        
    # 2. If it's a user/admin token, sub is user_id
    try:
        user_id = int(sub)
        user = db.query(User).filter(User.id == user_id, User.tenant_id == tenant.id).first()
        if user:
            return tenant
    except (TypeError, ValueError):
        pass

    # 3. If it's a client token, sub is client_id
    try:
        client_id = int(sub)
        client = db.query(Client).filter(Client.id == client_id, Client.tenant_id == tenant.id).first()
        if client:
            return tenant
    except (TypeError, ValueError):
        pass

    return tenant


async def get_current_client(
    x_token: Optional[str] = Header(None, alias="X-Token"),
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
) -> Client:
    """Retrieve the current authenticated client from the X-Token header.

    The token must be a valid JWT containing a ``sub`` claim that corresponds
    to a client ID within the active tenant.
    """
    if not x_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing access token",
        )

    payload = decode_access_token(x_token)
    if not payload or "sub" not in payload:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token",
        )

    # Numeric subjects are shared with staff tokens; only explicitly issued
    # client-portal tokens may authorize a client identity.
    # Legacy portal tokens were issued without proof of phone ownership. They
    # cannot authorize portal data. No new tokens are issued until the portal
    # verification journey has been rebuilt and bound to the current phone.
    if str(payload.get("role", "")).lower() != "client" or payload.get("phone_verified") is not True:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Client verification is required")

    token_tenant_id = payload.get("tenant_id")
    if token_tenant_id is None:
        raise HTTPException(status_code=401, detail="Client verification is required")
    if token_tenant_id is not None:
        try:
            token_tenant_id = int(token_tenant_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid client token")
        if token_tenant_id != tenant.id:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token tenant mismatch")

    try:
        client_id = int(payload["sub"])
    except (TypeError, ValueError):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token payload",
        )

    client = (
        db.query(Client)
        .filter(
            Client.id == client_id,
            Client.tenant_id == tenant.id,
            Client.active == True,
            Client.deleted_at.is_(None),
        )
        .first()
    )
    if not client:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Client not found in this tenant",
        )
    # A verified session is valid only while the client retains the phone
    # that was checked; this invalidates sessions after a number change.
    import hmac
    from ..services.sms.transports.base import normalize_sms_destination
    from .routers.phone_verification import _phone_digest
    normalized_phone = normalize_sms_destination(client.phone)
    if not normalized_phone or not hmac.compare_digest(str(payload.get("phone_digest", "")), _phone_digest(normalized_phone)):
        raise HTTPException(status_code=401, detail="Client verification is required")
    return client


async def get_verified_client(
    request: Request,
    db: Session = Depends(get_db),
    tenant: Tenant = Depends(get_current_tenant),
) -> Client:
    """Resolve a tenant client from either issued client-token format, without ID fallback.

    Portal tokens use X-Token (or Bearer) with a numeric subject and role=client.
    Public login/register tokens use X-Client-Token with a client-prefixed subject
    and scope=client. Conflicting credentials are rejected.
    """
    public_token = request.headers.get("X-Client-Token")
    portal_token = request.headers.get("X-Token")
    authorization = request.headers.get("Authorization")
    bearer = None
    if authorization:
        parts = authorization.split()
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise HTTPException(status_code=401, detail="Invalid client token")
        bearer = parts[1]
    if public_token and (portal_token or bearer):
        raise HTTPException(status_code=400, detail="Use a single client identity")
    if portal_token and bearer and portal_token != bearer:
        raise HTTPException(status_code=400, detail="Use a single client identity")
    if public_token:
        return await get_current_client(x_token=public_token, db=db, tenant=tenant)
    return await get_current_client(x_token=portal_token or bearer, db=db, tenant=tenant)
