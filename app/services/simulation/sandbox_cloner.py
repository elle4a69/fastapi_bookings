"""Idempotent Sandbox Tenant Cloner for the Lifecycle Simulation Harness.

Clones operational configuration (services, add-ons, providers, schedules,
operational settings, prompt profiles, curated memories including embeddings,
SMS knowledge entries, style examples, AI photo assets, notification templates,
and reminder rules) from a live tenant into an isolated ``is_sandbox=True``
tenant backed strictly by ``FakeTransportAdapter`` (``transport_type="simulator"``).

Never copies real clients, bookings, SMS messages/conversations, arrival
sessions, payments, webhooks, or external carrier/Chatwoot credentials.
"""

from __future__ import annotations

import copy
from datetime import datetime, time as dt_time, timedelta, timezone
import logging
import secrets
from typing import Dict, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.orm import Session

from ...core.clock import set_cached_sandbox_clock
from ...models import (
    AddOn,
    AiPhotoAsset,
    Category,
    CuratedMemory,
    Location,
    LocationService,
    MessageStyleExample,
    NotificationTemplate,
    PlatformEntitlementGrant,
    Provider,
    ProviderSpecialDay,
    ProviderWorkDay,
    ReminderRule,
    Service,
    ServiceAddOn,
    ServiceProvider,
    SimulationSession,
    SmsAccount,
    SmsKnowledgeEntry,
    SmsPromptProfile,
    Tenant,
    TenantOperationalSettings,
    User,
)
from ...models.simulation import DEFAULT_BEHAVIOR_WEIGHTS

logger = logging.getLogger(__name__)

_SANDBOX_SMS_MONTHLY_QUOTA = "1000000"


def _resolve_tz(tz_name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo((tz_name or "Australia/Sydney").strip() or "Australia/Sydney")
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return ZoneInfo("UTC")


def _parse_hhmm(raw: Optional[str]) -> Optional[dt_time]:
    if not raw or not isinstance(raw, str):
        return None
    parts = raw.strip().split(":")
    if len(parts) < 2:
        return None
    try:
        return dt_time(hour=int(parts[0]), minute=int(parts[1]))
    except (ValueError, TypeError):
        return None


def compute_next_business_day_0900_utc(
    tz_name: Optional[str] = "Australia/Sydney",
    *,
    reference_utc: Optional[datetime] = None,
    db: Optional[Session] = None,
    tenant_id: Optional[int] = None,
) -> datetime:
    """Return the next active workday start (>= 09:00 local) in ``tz_name`` converted to UTC.

    When ``db`` and ``tenant_id`` are supplied, queries active ``ProviderWorkDay``
    rows for ``tenant_id`` and advances to the next date whose weekday has an
    active workday row (starting at that workday's earliest ``start_time`` in
    ``tz_name``, or ``09:00`` local if earlier). Falls back to Mon–Fri ``09:00``
    local only when no active ``ProviderWorkDay`` rows exist.
    """
    ref = reference_utc or datetime.now(timezone.utc)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=timezone.utc)
    tz = _resolve_tz(tz_name)
    local_ref = ref.astimezone(tz)
    default_start = dt_time(hour=9, minute=0)

    workday_starts: Dict[int, dt_time] = {}
    if db is not None and tenant_id is not None:
        rows = (
            db.query(ProviderWorkDay)
            .filter(
                ProviderWorkDay.tenant_id == tenant_id,
                ProviderWorkDay.is_working.is_(True),
            )
            .all()
        )
        for row in rows:
            wd = int(row.weekday)
            if not (0 <= wd <= 6):
                continue
            parsed_start = _parse_hhmm(row.start_time) or default_start
            if wd not in workday_starts or parsed_start < workday_starts[wd]:
                workday_starts[wd] = parsed_start

    candidate_date = local_ref.date() + timedelta(days=1)
    if workday_starts:
        for _ in range(7):
            if candidate_date.weekday() in workday_starts:
                break
            candidate_date += timedelta(days=1)
        start_local_time = max(workday_starts[candidate_date.weekday()], default_start)
    else:
        while candidate_date.weekday() >= 5:  # Saturday=5, Sunday=6
            candidate_date += timedelta(days=1)
        start_local_time = default_start

    local_dt = datetime.combine(candidate_date, start_local_time, tzinfo=tz)
    return local_dt.astimezone(timezone.utc)


def _upsert_sandbox_entitlement_grant(
    db: Session,
    *,
    tenant_id: int,
    entitlement_key: str,
    value_type: str,
    granted_value: str,
) -> PlatformEntitlementGrant:
    """Ensure an active, non-expiring PlatformEntitlementGrant exists on the sandbox tenant."""
    existing = (
        db.query(PlatformEntitlementGrant)
        .filter(
            PlatformEntitlementGrant.tenant_id == tenant_id,
            PlatformEntitlementGrant.entitlement_key == entitlement_key,
            PlatformEntitlementGrant.is_revoked.is_(False),
        )
        .order_by(PlatformEntitlementGrant.id.desc())
        .first()
    )
    if existing is not None:
        existing.value_type = value_type
        existing.granted_value = granted_value
        existing.expires_at = None
        existing.reason = "Lifecycle Simulation Sandbox unlimited grant"
        return existing

    grant = PlatformEntitlementGrant(
        tenant_id=tenant_id,
        entitlement_key=entitlement_key,
        value_type=value_type,
        granted_value=granted_value,
        expires_at=None,
        reason="Lifecycle Simulation Sandbox unlimited grant",
        is_revoked=False,
    )
    db.add(grant)
    return grant


def _clear_cloned_static_fixtures(db: Session, target_tenant_id: int) -> None:
    """Remove prior cloned static fixtures on a sandbox tenant for idempotent re-cloning."""
    db.query(ServiceAddOn).filter(ServiceAddOn.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(ServiceProvider).filter(ServiceProvider.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(LocationService).filter(LocationService.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(ProviderWorkDay).filter(ProviderWorkDay.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(ProviderSpecialDay).filter(ProviderSpecialDay.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsPromptProfile).filter(SmsPromptProfile.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsKnowledgeEntry).filter(SmsKnowledgeEntry.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(CuratedMemory).filter(CuratedMemory.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(MessageStyleExample).filter(MessageStyleExample.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(AiPhotoAsset).filter(AiPhotoAsset.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(ReminderRule).filter(ReminderRule.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(NotificationTemplate).filter(
        NotificationTemplate.tenant_id == target_tenant_id
    ).delete(synchronize_session=False)
    db.query(AddOn).filter(AddOn.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(Service).filter(Service.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(Category).filter(Category.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(SmsAccount).filter(SmsAccount.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(Provider).filter(Provider.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(Location).filter(Location.tenant_id == target_tenant_id).delete(
        synchronize_session=False
    )
    db.query(TenantOperationalSettings).filter(
        TenantOperationalSettings.tenant_id == target_tenant_id
    ).delete(synchronize_session=False)
    db.flush()


def clone_tenant_to_sandbox(
    db: Session,
    *,
    source_subdomain: str = "tori",
    target_subdomain: str = "tori-sim",
    target_name: str = "Tori (Simulation Sandbox)",
    start_time: Optional[datetime] = None,
) -> Tenant:
    """Idempotently clone a live tenant's static operational config into an isolated sandbox.

    Raises:
        ValueError: If source tenant does not exist, source == target, or an
            existing target tenant is NOT marked ``is_sandbox=True``.
    """
    src_sub = source_subdomain.strip().lower()
    tgt_sub = target_subdomain.strip().lower()
    if not src_sub or not tgt_sub:
        raise ValueError("Both source_subdomain and target_subdomain are required.")
    if src_sub == tgt_sub:
        raise ValueError("Target sandbox subdomain must differ from source subdomain.")

    source = db.query(Tenant).filter(Tenant.subdomain == src_sub).first()
    if source is None:
        raise ValueError(f"Source tenant '{src_sub}' not found.")

    target = db.query(Tenant).filter(Tenant.subdomain == tgt_sub).first()
    if target is not None:
        if not target.is_sandbox:
            raise ValueError(
                f"Refusing to overwrite non-sandbox tenant '{tgt_sub}' (id={target.id})."
            )
        # Clear mutable lifecycle data first if any exists, then static fixtures
        from .sandbox_reset import reset_sandbox_tenant

        reset_sandbox_tenant(db, target.id, start_time=start_time, commit=False)
        _clear_cloned_static_fixtures(db, target.id)
    else:
        target = Tenant(
            name=target_name,
            subdomain=tgt_sub,
            is_sandbox=True,
        )
        db.add(target)

    # Copy tenant profile fields (explicitly stripping Chatwoot & forcing is_sandbox=True)
    target.name = target_name
    target.status = "active"
    target.suspended_at = None
    target.suspension_reason = None
    target.subscription_tier = source.subscription_tier
    target.addon_quota = source.addon_quota
    target.enabled_modules = copy.deepcopy(source.enabled_modules)
    target.timezone = source.timezone or "Australia/Sydney"
    target.country = source.country
    target.email = source.email
    target.phone = source.phone
    target.website = source.website
    target.public_address_visibility = source.public_address_visibility
    target.max_advance_days = source.max_advance_days
    target.address = source.address
    target.latitude = source.latitude
    target.longitude = source.longitude
    target.logo_url = source.logo_url
    target.allow_in_call = source.allow_in_call
    target.allow_out_call = source.allow_out_call
    target.travel_charge_origin = source.travel_charge_origin
    target.assistant_policy = copy.deepcopy(source.assistant_policy)
    target.chatwoot_account_id = None
    target.is_sandbox = True
    db.flush()

    # 1. Operational Settings
    src_ops = (
        db.query(TenantOperationalSettings)
        .filter(TenantOperationalSettings.tenant_id == source.id)
        .first()
    )
    if src_ops is not None:
        skip_ops = {"id", "tenant_id", "created_at", "updated_at"}
        ops_kwargs = {
            c.name: copy.deepcopy(getattr(src_ops, c.name))
            for c in TenantOperationalSettings.__table__.columns
            if c.name not in skip_ops
        }
        ops_kwargs["tenant_id"] = target.id
        db.add(TenantOperationalSettings(**ops_kwargs))

    # 2. Locations
    location_map: Dict[int, int] = {}
    for loc in db.query(Location).filter(Location.tenant_id == source.id).all():
        new_loc = Location(
            tenant_id=target.id,
            name=loc.name,
            address=loc.address,
            timezone=loc.timezone,
            image=loc.image,
            active=loc.active,
            is_visible=loc.is_visible,
            is_client_hidden=loc.is_client_hidden,
        )
        db.add(new_loc)
        db.flush()
        location_map[loc.id] = new_loc.id

    # 3. Categories
    for cat in db.query(Category).filter(Category.tenant_id == source.id).all():
        db.add(
            Category(
                tenant_id=target.id,
                name=cat.name,
                description=cat.description,
                active=cat.active,
                is_visible=cat.is_visible,
                image=cat.image,
            )
        )

    # 4. Providers (strip Chatwoot inbox id)
    provider_map: Dict[int, int] = {}
    for prov in (
        db.query(Provider)
        .filter(Provider.tenant_id == source.id, Provider.deleted_at.is_(None))
        .all()
    ):
        new_prov = Provider(
            tenant_id=target.id,
            name=prov.name,
            email=prov.email,
            phone=prov.phone,
            active=prov.active,
            is_visible=prov.is_visible,
            capacity=prov.capacity,
            color=prov.color,
            description=prov.description,
            ignore_company_hours=prov.ignore_company_hours,
            image=prov.image,
            weekly_schedule=copy.deepcopy(prov.weekly_schedule),
            chatwoot_inbox_id=None,
            system_persona=prov.system_persona,
            max_char_limit=prov.max_char_limit,
            allow_in_call=prov.allow_in_call,
            allow_out_call=prov.allow_out_call,
            in_call_address=prov.in_call_address,
            out_call_radius_km=prov.out_call_radius_km,
            base_outcall_surcharge=prov.base_outcall_surcharge,
            per_km_fee=prov.per_km_fee,
            travel_fee_mode=prov.travel_fee_mode,
            fixed_travel_fee=prov.fixed_travel_fee,
            travel_distance_tiers=copy.deepcopy(prov.travel_distance_tiers),
            turnaround_buffer_mins=prov.turnaround_buffer_mins,
        )
        db.add(new_prov)
        db.flush()
        provider_map[prov.id] = new_prov.id

    # 5. Provider WorkDays & SpecialDays
    for wd in db.query(ProviderWorkDay).filter(ProviderWorkDay.tenant_id == source.id).all():
        mapped_prov = provider_map.get(wd.provider_id)
        if mapped_prov is None:
            continue
        db.add(
            ProviderWorkDay(
                tenant_id=target.id,
                provider_id=mapped_prov,
                location_id=location_map.get(wd.location_id) if wd.location_id else None,
                weekday=wd.weekday,
                start_time=wd.start_time,
                end_time=wd.end_time,
                is_working=wd.is_working,
            )
        )

    for sd in db.query(ProviderSpecialDay).filter(ProviderSpecialDay.tenant_id == source.id).all():
        mapped_prov = provider_map.get(sd.provider_id)
        if mapped_prov is None:
            continue
        db.add(
            ProviderSpecialDay(
                tenant_id=target.id,
                provider_id=mapped_prov,
                location_id=location_map.get(sd.location_id) if sd.location_id else None,
                date=sd.date,
                is_working=sd.is_working,
                start_time=sd.start_time,
                end_time=sd.end_time,
                reason=sd.reason,
            )
        )

    # 6. Services + ServiceProviders + LocationServices
    service_map: Dict[int, int] = {}
    for svc in (
        db.query(Service)
        .filter(Service.tenant_id == source.id, Service.deleted_at.is_(None))
        .all()
    ):
        new_svc = Service(
            tenant_id=target.id,
            name=svc.name,
            description=svc.description,
            duration=svc.duration,
            price=svc.price,
            active=svc.active,
            buffer_before=svc.buffer_before,
            buffer_after=svc.buffer_after,
            fixed_start_times=copy.deepcopy(svc.fixed_start_times),
            is_visible=svc.is_visible,
            allow_in_call=svc.allow_in_call,
            allow_out_call=svc.allow_out_call,
            outcall_price=svc.outcall_price,
            outcall_buffer_before=svc.outcall_buffer_before,
            outcall_buffer_after=svc.outcall_buffer_after,
            deposit_amount=svc.deposit_amount,
            max_advance_days=svc.max_advance_days,
            min_group_size=svc.min_group_size,
            max_group_size=svc.max_group_size,
            image=svc.image,
        )
        db.add(new_svc)
        db.flush()
        service_map[svc.id] = new_svc.id

    for sp in db.query(ServiceProvider).filter(ServiceProvider.tenant_id == source.id).all():
        new_svc_id = service_map.get(sp.service_id)
        new_prov_id = provider_map.get(sp.provider_id)
        if new_svc_id and new_prov_id:
            db.add(
                ServiceProvider(
                    tenant_id=target.id,
                    service_id=new_svc_id,
                    provider_id=new_prov_id,
                )
            )

    for ls in db.query(LocationService).filter(LocationService.tenant_id == source.id).all():
        new_loc_id = location_map.get(ls.location_id)
        new_svc_id = service_map.get(ls.service_id)
        if new_loc_id and new_svc_id:
            db.add(
                LocationService(
                    tenant_id=target.id,
                    location_id=new_loc_id,
                    service_id=new_svc_id,
                )
            )

    # 7. AddOns + ServiceAddOns
    addon_map: Dict[int, int] = {}
    for ao in db.query(AddOn).filter(AddOn.tenant_id == source.id).all():
        new_ao = AddOn(
            tenant_id=target.id,
            name=ao.name,
            description=ao.description,
            price=ao.price,
            duration=ao.duration,
            active=ao.active,
            is_visible=ao.is_visible,
            image=ao.image,
        )
        db.add(new_ao)
        db.flush()
        addon_map[ao.id] = new_ao.id

    for sao in db.query(ServiceAddOn).filter(ServiceAddOn.tenant_id == source.id).all():
        new_svc_id = service_map.get(sao.service_id)
        new_ao_id = addon_map.get(sao.add_on_id)
        if new_svc_id and new_ao_id:
            db.add(
                ServiceAddOn(
                    tenant_id=target.id,
                    service_id=new_svc_id,
                    add_on_id=new_ao_id,
                )
            )

    # 8. Simulator SmsAccount(s) — strictly transport_type="simulator", zero carrier credentials
    sms_account_map: Dict[int, int] = {}
    src_accounts = db.query(SmsAccount).filter(SmsAccount.tenant_id == source.id).all()
    if src_accounts:
        for idx, acc in enumerate(src_accounts, start=1):
            mapped_prov = provider_map.get(acc.provider_id) if acc.provider_id else None
            if acc.provider_id is not None and mapped_prov is None:
                continue
            new_acc = SmsAccount(
                public_id=f"sim-{tgt_sub}-{idx}-{secrets.token_hex(4)}",
                tenant_id=target.id,
                provider_id=mapped_prov,
                transport_type="simulator",
                display_name=f"{acc.display_name or target_name} (Simulator)",
                sender_address=f"+61491570{idx:03d}",
                credentials=None,
                is_enabled=True,
                autoresponder_enabled=acc.autoresponder_enabled,
                autoresponder_text=acc.autoresponder_text,
                autoresponder_cooldown_days=acc.autoresponder_cooldown_days,
                autoresponder_delay_seconds=acc.autoresponder_delay_seconds,
                ai_enabled=True,
                ai_mode="autopilot",
                line_prompt=acc.line_prompt,
                ai_debounce_min_seconds=0,
                ai_debounce_max_seconds=0,
                restrict_au_mobile_only=True,
                catchup_cutoff_days=acc.catchup_cutoff_days,
                throughput_limit=acc.throughput_limit,
                quiet_hours_start=None,
                quiet_hours_end=None,
            )
            db.add(new_acc)
            db.flush()
            sms_account_map[acc.id] = new_acc.id
    else:
        primary_prov_id = next(iter(provider_map.values()), None)
        if primary_prov_id is not None:
            default_acc = SmsAccount(
                public_id=f"sim-{tgt_sub}-1-{secrets.token_hex(4)}",
                tenant_id=target.id,
                provider_id=primary_prov_id,
                transport_type="simulator",
                display_name=f"{target_name} (Simulator)",
                sender_address="+61491570000",
                credentials=None,
                is_enabled=True,
                ai_enabled=True,
                ai_mode="autopilot",
                ai_debounce_min_seconds=0,
                ai_debounce_max_seconds=0,
                restrict_au_mobile_only=True,
            )
            db.add(default_acc)
            db.flush()

    # 9. SmsPromptProfiles
    for prof in db.query(SmsPromptProfile).filter(SmsPromptProfile.tenant_id == source.id).all():
        db.add(
            SmsPromptProfile(
                tenant_id=target.id,
                provider_id=provider_map.get(prof.provider_id) if prof.provider_id else None,
                sms_account_id=sms_account_map.get(prof.sms_account_id)
                if prof.sms_account_id
                else None,
                name=prof.name,
                system_prompt=prof.system_prompt,
                is_active=prof.is_active,
            )
        )

    # 10. CuratedMemories (preserving vector embeddings!)
    for mem in db.query(CuratedMemory).filter(CuratedMemory.tenant_id == source.id).all():
        db.add(
            CuratedMemory(
                tenant_id=target.id,
                provider_id=provider_map.get(mem.provider_id) if mem.provider_id else None,
                category=mem.category,
                user_query=mem.user_query,
                ideal_response=mem.ideal_response,
                embedding=copy.deepcopy(mem.embedding) if mem.embedding is not None else None,
                confidence_score=mem.confidence_score,
                knowledge_kind=mem.knowledge_kind,
                authority=mem.authority,
                status=mem.status,
                conflict_state=mem.conflict_state,
                content_hash=mem.content_hash,
                source_reference=mem.source_reference,
                effective_from=mem.effective_from,
                effective_until=mem.effective_until,
                last_verified_at=mem.last_verified_at,
            )
        )

    # 11. SmsKnowledgeEntries
    for ke in db.query(SmsKnowledgeEntry).filter(SmsKnowledgeEntry.tenant_id == source.id).all():
        db.add(
            SmsKnowledgeEntry(
                tenant_id=target.id,
                provider_id=provider_map.get(ke.provider_id) if ke.provider_id else None,
                sms_account_id=sms_account_map.get(ke.sms_account_id)
                if ke.sms_account_id
                else None,
                category=ke.category,
                text=ke.text,
                source=ke.source,
                status=ke.status,
                provenance=ke.provenance,
                approved_at=ke.approved_at,
            )
        )

    # 12. MessageStyleExamples
    for ex in (
        db.query(MessageStyleExample).filter(MessageStyleExample.tenant_id == source.id).all()
    ):
        db.add(
            MessageStyleExample(
                tenant_id=target.id,
                provider_id=provider_map.get(ex.provider_id) if ex.provider_id else None,
                intent=ex.intent,
                client_message=ex.client_message,
                assistant_reply=ex.assistant_reply,
                category=ex.category,
                tags=copy.deepcopy(ex.tags),
                is_approved=ex.is_approved,
                is_active=ex.is_active,
                source=ex.source,
                content_hash=ex.content_hash,
            )
        )

    # 13. AiPhotoAssets
    for asset in db.query(AiPhotoAsset).filter(AiPhotoAsset.tenant_id == source.id).all():
        mapped_prov = provider_map.get(asset.provider_id) if asset.provider_id else None
        if asset.provider_id is not None and mapped_prov is None:
            continue
        db.add(
            AiPhotoAsset(
                tenant_id=target.id,
                provider_id=mapped_prov,
                filename=asset.filename,
                content_type=asset.content_type,
                file_path=asset.file_path,
                size_bytes=asset.size_bytes,
                label=asset.label,
                ok_to_share=asset.ok_to_share,
            )
        )

    # 14. NotificationTemplates + ReminderRules
    template_map: Dict[int, int] = {}
    for tmpl in (
        db.query(NotificationTemplate).filter(NotificationTemplate.tenant_id == source.id).all()
    ):
        new_tmpl = NotificationTemplate(
            tenant_id=target.id,
            code=tmpl.code,
            name=tmpl.name,
            channel=tmpl.channel,
            subject=tmpl.subject,
            body=tmpl.body,
            locale=tmpl.locale,
            active=tmpl.active,
        )
        db.add(new_tmpl)
        db.flush()
        template_map[tmpl.id] = new_tmpl.id

    for rule in db.query(ReminderRule).filter(ReminderRule.tenant_id == source.id).all():
        db.add(
            ReminderRule(
                tenant_id=target.id,
                name=rule.name,
                event_type=rule.event_type,
                channel=rule.channel,
                audience=rule.audience,
                timing=rule.timing,
                offset_minutes=rule.offset_minutes,
                template_id=template_map.get(rule.template_id) if rule.template_id else None,
                active=rule.active,
                conditions_json=copy.deepcopy(rule.conditions_json),
            )
        )

    # 15. Ensure an admin user exists on the sandbox tenant (clone source owner if absent)
    existing_admin = (
        db.query(User)
        .filter(User.tenant_id == target.id, User.role.in_(["owner", "admin", "manager"]))
        .first()
    )
    if existing_admin is None:
        source_admin = (
            db.query(User)
            .filter(User.tenant_id == source.id, User.role.in_(["owner", "admin", "manager"]))
            .order_by(User.id.asc())
            .first()
        )
        if source_admin is not None:
            db.add(
                User(
                    tenant_id=target.id,
                    login=source_admin.login,
                    password_hash=source_admin.password_hash,
                    role=source_admin.role,
                    is_platform_owner=source_admin.is_platform_owner,
                    is_superuser=source_admin.is_superuser,
                    email=source_admin.email,
                    first_name=source_admin.first_name,
                    last_name=source_admin.last_name,
                    is_active=True,
                    provider_id=provider_map.get(source_admin.provider_id)
                    if source_admin.provider_id
                    else None,
                )
            )

    # 16. Seed unlimited sandbox SMS entitlement grants (Blocker 4)
    _upsert_sandbox_entitlement_grant(
        db,
        tenant_id=target.id,
        entitlement_key="sms.enabled",
        value_type="boolean",
        granted_value="true",
    )
    _upsert_sandbox_entitlement_grant(
        db,
        tenant_id=target.id,
        entitlement_key="sms.monthly_outbound_messages",
        value_type="numeric",
        granted_value=_SANDBOX_SMS_MONTHLY_QUOTA,
    )

    # 17. Create or update initial SimulationSession
    initial_vnow = start_time or compute_next_business_day_0900_utc(
        target.timezone, db=db, tenant_id=target.id
    )
    if initial_vnow.tzinfo is None:
        initial_vnow = initial_vnow.replace(tzinfo=timezone.utc)
    else:
        initial_vnow = initial_vnow.astimezone(timezone.utc)

    session = (
        db.query(SimulationSession).filter(SimulationSession.tenant_id == target.id).first()
    )
    if session is None:
        session = SimulationSession(
            tenant_id=target.id,
            status="stopped",
            virtual_now=initial_vnow,
            speed_multiplier=15.0,
            spawn_interval_sim_minutes=45,
            max_concurrent_clients=8,
            behavior_weights_json=dict(DEFAULT_BEHAVIOR_WEIGHTS),
            next_spawn_at=initial_vnow,
            last_tick_at=None,
            tick_locked_until=None,
            tick_lease_token=None,
            last_error=None,
            total_ticks=0,
            total_clients_spawned=0,
            total_bookings_created=0,
            total_arrivals_completed=0,
            total_errors=0,
            run_epoch=1,
        )
        db.add(session)
    else:
        session.status = "stopped"
        session.virtual_now = initial_vnow
        session.next_spawn_at = initial_vnow
        session.last_tick_at = None
        session.tick_locked_until = None
        session.tick_lease_token = None
        session.last_error = None
        session.total_ticks = 0
        session.total_clients_spawned = 0
        session.total_bookings_created = 0
        session.total_arrivals_completed = 0
        session.total_errors = 0

    db.commit()
    db.refresh(target)
    set_cached_sandbox_clock(target.id, initial_vnow)
    logger.info(
        "Cloned tenant '%s' (id=%s) into sandbox '%s' (id=%s) at virtual_now=%s",
        source.subdomain,
        source.id,
        target.subdomain,
        target.id,
        initial_vnow.isoformat(),
    )
    return target
