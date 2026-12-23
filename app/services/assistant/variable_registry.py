"""Central Variable Registry for the Assistant Platform.

Provides secure, tenant-scoped interpolation of dynamic runtime and system
variables into prompt templates without risking cross-tenant data leakage.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import quote_plus, urlparse
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from .runtime_context import RuntimeContext

logger = logging.getLogger(__name__)


class VariableDefinition(BaseModel):
    """Metadata and resolver for a template variable."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    source: str  # "system", "database", "session", "tool"
    scope: str  # "system", "tenant", "provider", "conversation"
    resolver_func: Callable[[RuntimeContext, Optional[Session]], Any]
    ttl_seconds: Optional[int] = None
    description: str = ""


class VariableRegistry:
    """Registry managing standard and custom variables for prompt interpolation."""

    def __init__(self) -> None:
        self._variables: Dict[str, VariableDefinition] = {}

    def register(self, var_def: VariableDefinition) -> None:
        """Register a variable definition."""
        self._variables[var_def.name] = var_def

    def get(self, name: str) -> Optional[VariableDefinition]:
        """Retrieve a variable definition by name."""
        return self._variables.get(name)

    def list_variables(self) -> List[VariableDefinition]:
        """Return all registered variable definitions."""
        return list(self._variables.values())

    def _load_custom_variables(
        self,
        context: RuntimeContext,
        db: Optional[Session],
    ) -> Dict[str, str]:
        if db is None or not getattr(context, "tenant_id", None):
            return {}
        try:
            from ...models.operational_settings import TenantOperationalSettings
            from ..sms.operational_settings_service import normalize_custom_variables

            row = (
                db.query(TenantOperationalSettings)
                .filter(TenantOperationalSettings.tenant_id == context.tenant_id)
                .first()
            )
            if row is None or not row.custom_variables_json:
                return {}
            return normalize_custom_variables(row.custom_variables_json)
        except Exception as exc:
            logger.warning("Failed to load custom variables for tenant %s: %s", context.tenant_id, exc)
            return {}

    def resolve_variable(
        self,
        name: str,
        context: RuntimeContext,
        db: Optional[Session] = None,
        *,
        custom_vars: Optional[Dict[str, str]] = None,
    ) -> Tuple[bool, Any]:
        """Resolve a registered or tenant-custom variable value safely.

        Returns:
            Tuple of (is_resolved, value). If variable is unknown or resolution
            encounters an error, is_resolved is False.
        """
        var_def = self._variables.get(name)
        if var_def is not None:
            try:
                val = var_def.resolver_func(context, db)
                return True, val
            except Exception as exc:
                logger.warning("Failed to resolve variable '%s': %s", name, exc)
                return False, None

        effective_custom = (
            custom_vars
            if custom_vars is not None
            else self._load_custom_variables(context, db)
        )
        if name in effective_custom:
            return True, effective_custom[name]

        return False, None

    def interpolate(
        self,
        template: str,
        context: RuntimeContext,
        db: Optional[Session] = None,
        unresolved_vars: Optional[List[str]] = None,
    ) -> str:
        """Interpolate ``{{variable_name}}`` and known single-brace ``{variable_name}`` tokens.

        - Unknown ``{{...}}`` tokens are left untouched and recorded in ``unresolved_vars``.
        - Single-brace ``{...}`` tokens are ONLY substituted when the key matches a known
          registered or tenant-custom variable; unknown ``{...}`` tokens (e.g. JSON snippets)
          are never modified and never reported in ``unresolved_vars``.
        """
        custom_vars = self._load_custom_variables(context, db)
        double_pattern = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
        single_pattern = re.compile(r"(?<!\{)\{\s*([a-zA-Z0-9_]+)\s*\}(?!\})")

        def _double_replacer(match: re.Match) -> str:
            var_name = match.group(1)
            is_resolved, val = self.resolve_variable(
                var_name, context, db, custom_vars=custom_vars
            )
            if is_resolved and val is not None:
                return str(val)
            if unresolved_vars is not None:
                unresolved_vars.append(var_name)
            return match.group(0)

        rendered = double_pattern.sub(_double_replacer, template)

        known_keys = set(self._variables.keys()) | set(custom_vars.keys())

        def _single_replacer(match: re.Match) -> str:
            var_name = match.group(1)
            if var_name not in known_keys:
                return match.group(0)
            is_resolved, val = self.resolve_variable(
                var_name, context, db, custom_vars=custom_vars
            )
            if is_resolved and val is not None:
                return str(val)
            return match.group(0)

        return single_pattern.sub(_single_replacer, rendered)


# Standard Resolvers with strict server-side tenant scoping
# ---------------------------------------------------------------------------

def _resolve_business_name(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve tenant's business name from DB or context."""
    if db is not None:
        from ...models.tenant import Tenant
        tenant = db.query(Tenant).filter(Tenant.id == context.tenant_id).first()
        if tenant and tenant.name:
            return tenant.name
    return "Our Business"


def _resolve_provider_name(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve assigned provider's name scoped to tenant."""
    if context.provider_id and db is not None:
        from ...models.provider import Provider
        provider = (
            db.query(Provider)
            .filter(
                Provider.id == context.provider_id,
                Provider.tenant_id == context.tenant_id,
                Provider.deleted_at.is_(None),
            )
            .first()
        )
        if provider and provider.name:
            return provider.name
    return "Our Provider" if context.provider_id else ""


def _resolve_location_name(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve location name from context or DB."""
    if context.location and context.location.name:
        return context.location.name
    if context.location and context.location.id and db is not None:
        from ...models.location import Location
        loc = (
            db.query(Location)
            .filter(
                Location.id == context.location.id,
                Location.tenant_id == context.tenant_id,
            )
            .first()
        )
        if loc and loc.name:
            return loc.name
    return ""


def _resolve_location_address(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve location address from context or DB."""
    if context.location and context.location.address:
        return context.location.address
    if context.location and context.location.id and db is not None:
        from ...models.location import Location
        loc = (
            db.query(Location)
            .filter(
                Location.id == context.location.id,
                Location.tenant_id == context.tenant_id,
            )
            .first()
        )
        if loc and loc.address:
            return loc.address
    return ""


def _resolve_channel(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve channel type."""
    return context.channel_type or "sms"


def _get_context_datetime(context: RuntimeContext, db: Optional[Session] = None) -> datetime:
    tz_str: Optional[str] = None
    if db is not None and getattr(context, "tenant_id", None):
        from ...models.tenant import Tenant

        tenant = db.query(Tenant).filter(Tenant.id == context.tenant_id).first()
        if tenant is not None and getattr(tenant, "timezone", None):
            cleaned_tz = str(tenant.timezone).strip()
            if cleaned_tz:
                tz_str = cleaned_tz
    if not tz_str and context.location and getattr(context.location, "timezone", None):
        cleaned_loc_tz = str(context.location.timezone).strip()
        if cleaned_loc_tz:
            tz_str = cleaned_loc_tz
    if not tz_str:
        tz_str = "UTC"
    try:
        tz = ZoneInfo(tz_str)
    except Exception:
        tz = timezone.utc
    from ...core.clock import tenant_now

    return tenant_now(getattr(context, "tenant_id", None), db).astimezone(tz)


def _resolve_current_date(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve current date formatted for the tenant/location timezone."""
    now_dt = _get_context_datetime(context, db)
    return now_dt.strftime("%A, %B %d, %Y")


def _resolve_current_time(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve current time formatted for the tenant/location timezone."""
    now_dt = _get_context_datetime(context, db)
    return now_dt.strftime("%I:%M %p %Z").strip()


def _validate_http_base_url(raw_url: Optional[str]) -> str:
    """Validate an http(s) base URL with non-empty netloc and no internal whitespace."""
    if not raw_url:
        return ""
    cleaned = raw_url.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return ""
    return cleaned.rstrip("/")


def _resolve_booking_link(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve tenant booking URL from PUBLIC_BASE_URL/FRONTEND_ORIGINS or validated tenant.website.

    Fails closed to an empty string when no real public base URL or validated tenant website
    is configured; never fabricates a placeholder domain.
    """
    from ..sms.short_link_service import _resolve_public_base_url

    tenant = None
    if db is not None:
        from ...models.tenant import Tenant
        tenant = db.query(Tenant).filter(Tenant.id == context.tenant_id).first()

    base_url = _validate_http_base_url(_resolve_public_base_url())
    if not base_url and tenant is not None:
        base_url = _validate_http_base_url(getattr(tenant, "website", None))

    if not base_url:
        logger.warning(
            "Unable to resolve booking_link for tenant_id=%s: neither PUBLIC_BASE_URL/FRONTEND_ORIGINS nor a valid tenant.website is configured.",
            context.tenant_id,
        )
        return ""

    params: List[str] = []
    if tenant is not None and tenant.subdomain and tenant.subdomain.strip():
        params.append(f"tenant={quote_plus(tenant.subdomain.strip())}")
    if context.provider_id:
        params.append(f"provider_id={context.provider_id}")

    link = f"{base_url}/book"
    if params:
        link = f"{link}?{'&'.join(params)}"
    return link


def _resolve_service_area(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve service area name from context, location, or tenant."""
    if context.location and getattr(context.location, "name", None):
        return context.location.name
    return "our service area"


def _resolve_cancellation_window(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve tenant cancellation window from TenantOperationalSettings.client_manage_cutoff_minutes.

    Fails closed to an empty string if unset or <= 0; never fabricates a hardcoded window.
    """
    if db is None:
        return ""
    from ...models.operational_settings import TenantOperationalSettings

    op_settings = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == context.tenant_id)
        .first()
    )
    cutoff_minutes = getattr(op_settings, "client_manage_cutoff_minutes", None) if op_settings else None
    if not isinstance(cutoff_minutes, int) or cutoff_minutes <= 0:
        return ""
    if cutoff_minutes == 60:
        return "1 hour"
    if cutoff_minutes % 60 == 0 and cutoff_minutes >= 120:
        return f"{cutoff_minutes // 60} hours"
    return f"{cutoff_minutes} minutes"


def _get_tenant_datetime(context: RuntimeContext, db: Optional[Session]) -> datetime:
    return _get_context_datetime(context, db)


def _resolve_information_url(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve validated Tenant.website URL."""
    if db is None:
        return ""
    from ...models.tenant import Tenant

    tenant = db.query(Tenant).filter(Tenant.id == context.tenant_id).first()
    if tenant is None:
        return ""
    return _validate_http_base_url(getattr(tenant, "website", None))


def _resolve_when(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve relative date label in tenant timezone ('today', 'tomorrow', or weekday)."""
    now_dt = _get_tenant_datetime(context, db)
    extra = getattr(context, "extra", None) or {}
    target_raw = extra.get("target_date") if isinstance(extra, dict) else None
    if target_raw:
        try:
            target_dt = (
                target_raw
                if isinstance(target_raw, datetime)
                else datetime.fromisoformat(str(target_raw))
            )
            delta_days = (target_dt.date() - now_dt.date()).days
            if delta_days == 0:
                return "today"
            if delta_days == 1:
                return "tomorrow"
            return target_dt.strftime("%A, %B %d")
        except Exception:
            pass
    return "today"


def _resolve_when_day_part(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve local day part ('morning', 'afternoon', 'evening')."""
    now_dt = _get_tenant_datetime(context, db)
    if now_dt.hour < 12:
        return "morning"
    if now_dt.hour < 17:
        return "afternoon"
    return "evening"


def _resolve_clock_time(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve local 12-hour clock time (e.g. '2:30 PM')."""
    now_dt = _get_tenant_datetime(context, db)
    formatted = now_dt.strftime("%I:%M %p").lstrip("0")
    return formatted or now_dt.strftime("%I:%M %p")


def _resolve_line_provider_name(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve active SMS account display name or assigned provider name."""
    prov_name = _resolve_provider_name(context, db)
    if prov_name and prov_name != "Our Provider":
        return prov_name
    if db is not None and context.tenant_id:
        from ...models.sms_account import SmsAccount

        acct = (
            db.query(SmsAccount)
            .filter(
                SmsAccount.tenant_id == context.tenant_id,
                SmsAccount.is_enabled.is_(True),
            )
            .order_by(SmsAccount.id.asc())
            .first()
        )
        if acct is not None and getattr(acct, "display_name", None):
            return str(acct.display_name).strip()
    return prov_name


def _resolve_service_addons(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve comma-separated active add-on names for the tenant."""
    if db is None:
        return ""
    from ...models.addon import AddOn

    addons = (
        db.query(AddOn)
        .filter(AddOn.tenant_id == context.tenant_id, AddOn.active.is_(True))
        .order_by(AddOn.name.asc())
        .all()
    )
    return ", ".join(a.name.strip() for a in addons if getattr(a, "name", None))


def _resolve_booking_arrival_notes(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve tenant arrival parking instructions or welcome message."""
    if db is None:
        return ""
    from ...models.operational_settings import TenantOperationalSettings

    op_settings = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == context.tenant_id)
        .first()
    )
    if op_settings is None:
        return ""
    parking = (op_settings.arrival_parking_instructions or "").strip()
    if parking:
        return parking
    return (op_settings.arrival_welcome_message or "").strip()


def _resolve_arrival_address(context: RuntimeContext, db: Optional[Session]) -> str:
    """Resolve tenant arrival street address from TenantOperationalSettings."""
    if db is None:
        return ""
    from ...models.operational_settings import TenantOperationalSettings

    op_settings = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == context.tenant_id)
        .first()
    )
    if op_settings is None:
        return ""
    return (op_settings.arrival_address or "").strip()


def create_default_variable_registry() -> VariableRegistry:
    """Instantiate and populate the central registry with standard variables."""
    reg = VariableRegistry()
    reg.register(
        VariableDefinition(
            name="business_name",
            source="database",
            scope="tenant",
            resolver_func=_resolve_business_name,
            description="Tenant business name.",
        )
    )
    reg.register(
        VariableDefinition(
            name="provider_name",
            source="database",
            scope="provider",
            resolver_func=_resolve_provider_name,
            description="Assigned provider name.",
        )
    )
    reg.register(
        VariableDefinition(
            name="location_name",
            source="database",
            scope="tenant",
            resolver_func=_resolve_location_name,
            description="Operational location name.",
        )
    )
    reg.register(
        VariableDefinition(
            name="location_address",
            source="database",
            scope="tenant",
            resolver_func=_resolve_location_address,
            description="Operational location street address.",
        )
    )
    reg.register(
        VariableDefinition(
            name="channel",
            source="session",
            scope="conversation",
            resolver_func=_resolve_channel,
            description="Active communication channel (e.g. sms, whatsapp).",
        )
    )
    reg.register(
        VariableDefinition(
            name="current_date",
            source="system",
            scope="system",
            resolver_func=_resolve_current_date,
            description="Current calendar date in location timezone.",
        )
    )
    reg.register(
        VariableDefinition(
            name="current_time",
            source="system",
            scope="system",
            resolver_func=_resolve_current_time,
            description="Current local time in location timezone.",
        )
    )
    reg.register(
        VariableDefinition(
            name="booking_link",
            source="database",
            scope="tenant",
            resolver_func=_resolve_booking_link,
            description="Canonical online booking URL.",
        )
    )
    reg.register(
        VariableDefinition(
            name="service_area",
            source="database",
            scope="tenant",
            resolver_func=_resolve_service_area,
            description="Operational service area or region.",
        )
    )
    reg.register(
        VariableDefinition(
            name="cancellation_window",
            source="system",
            scope="tenant",
            resolver_func=_resolve_cancellation_window,
            description="Required advance cancellation notification window.",
        )
    )
    reg.register(
        VariableDefinition(
            name="information_url",
            source="database",
            scope="tenant",
            resolver_func=_resolve_information_url,
            description="Tenant website / information URL.",
        )
    )
    reg.register(
        VariableDefinition(
            name="line_information_url",
            source="database",
            scope="tenant",
            resolver_func=_resolve_information_url,
            description="Active line / tenant website information URL.",
        )
    )
    reg.register(
        VariableDefinition(
            name="when",
            source="system",
            scope="system",
            resolver_func=_resolve_when,
            description="Relative date label in tenant timezone (e.g. today, tomorrow).",
        )
    )
    reg.register(
        VariableDefinition(
            name="when_day_part",
            source="system",
            scope="system",
            resolver_func=_resolve_when_day_part,
            description="Local day part (morning, afternoon, evening).",
        )
    )
    reg.register(
        VariableDefinition(
            name="clock_time",
            source="system",
            scope="system",
            resolver_func=_resolve_clock_time,
            description="Local 12-hour clock time (e.g. 2:30 PM).",
        )
    )
    reg.register(
        VariableDefinition(
            name="line_provider_name",
            source="database",
            scope="provider",
            resolver_func=_resolve_line_provider_name,
            description="Active SMS line or assigned provider display name.",
        )
    )
    reg.register(
        VariableDefinition(
            name="service_addons",
            source="database",
            scope="tenant",
            resolver_func=_resolve_service_addons,
            description="Comma-separated active service add-on names.",
        )
    )
    reg.register(
        VariableDefinition(
            name="booking_arrival_notes",
            source="database",
            scope="tenant",
            resolver_func=_resolve_booking_arrival_notes,
            description="Arrival parking instructions or welcome message.",
        )
    )
    reg.register(
        VariableDefinition(
            name="arrival_address",
            source="database",
            scope="tenant",
            resolver_func=_resolve_arrival_address,
            description="Tenant arrival street address.",
        )
    )
    return reg


default_variable_registry = create_default_variable_registry()


def normalize_template_variables(text: str) -> str:
    """Re-export of canonical template variable normalizer."""
    from ..knowledge.classifier import normalize_template_variables as _norm
    return _norm(text)

