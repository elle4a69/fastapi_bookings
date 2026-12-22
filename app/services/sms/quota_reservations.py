"""Shared database reservation for each SMS operation, independent of transport."""

from datetime import datetime, timezone

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.models.platform_billing import UsageEventOutbox
from app.models.tenant import Tenant
from app.services.platform_billing.entitlement_guard import (
    ENTITLEMENT_SMS_ENABLED,
    ENTITLEMENT_SMS_MONTHLY_MESSAGES,
    EntitlementGuardService,
    EntitlementRequiredError,
)

SMS_METER = "sms_outbound"
SMS_SOURCES = ("queued", "bulk", "verification")
UNCONFIRMED = "DELIVERY_UNCONFIRMED"


def lock_sms_quota(db: Session, tenant_id: int) -> None:
    """Serialize all SMS reservation writes for a tenant until transaction end."""
    if db.get_bind().dialect.name == "postgresql":
        # FOR NO KEY UPDATE coordinates writers without conflicting with the
        # implicit key-share locks of unrelated foreign-key inserts.
        db.query(Tenant.id).filter(Tenant.id == tenant_id).with_for_update(key_share=True).one()
    else:
        # SQLite only has a database-wide writer lock. Acquire it before reading
        # usage; a busy snapshot aborts safely rather than overspending quota.
        result = db.execute(update(Tenant).where(Tenant.id == tenant_id).values(id=Tenant.id))
        if result.rowcount != 1:
            raise LookupError("Tenant unavailable for SMS quota")


def require_sms_capacity(db: Session, tenant_id: int) -> None:
    if not EntitlementGuardService.has_entitlement(db, tenant_id, ENTITLEMENT_SMS_ENABLED, True):
        raise EntitlementRequiredError(ENTITLEMENT_SMS_ENABLED)
    EntitlementGuardService.check_quota(
        db, tenant_id, ENTITLEMENT_SMS_MONTHLY_MESSAGES, requested_quantity=1
    )


def queued_key(tenant_id: int, message_id: int, generation: int = 0) -> str:
    suffix = f":r{generation}" if generation else ""
    return f"sms:{tenant_id}:msg_{message_id}{suffix}"


def bulk_key(tenant_id: int, recipient_id: int) -> str:
    return f"bulk_sms:{tenant_id}:rcpt_{recipient_id}"


def get_sms_usage(db: Session, tenant_id: int, key: str, *, lock: bool = False):
    query = db.query(UsageEventOutbox).filter_by(
        tenant_id=tenant_id, meter_key=SMS_METER, idempotency_key=key
    )
    if lock:
        query = query.populate_existing().with_for_update()
    return query.one_or_none()


def reserve_sms_usage(
    db: Session,
    tenant_id: int,
    key: str,
    source: str,
    *,
    occurred_at: datetime | None = None,
    refresh_held_period: bool = False,
) -> tuple[UsageEventOutbox, bool]:
    """Reserve once in the caller's transaction; return whether this was new."""
    if source not in SMS_SOURCES:
        raise ValueError("Invalid SMS metering source")
    lock_sms_quota(db, tenant_id)
    existing = get_sms_usage(db, tenant_id, key, lock=True)
    if existing is not None and existing.delivery_state != "released":
        if existing.sms_source is not None and existing.sms_source != source:
            raise ValueError("SMS reservation ownership does not match")
        if refresh_held_period and existing.sms_source == "queued" and existing.delivery_state == "held":
            start, end = EntitlementGuardService.get_current_billing_period(db, tenant_id)
            recorded = existing.occurred_at
            if recorded.tzinfo is None:
                recorded = recorded.replace(tzinfo=timezone.utc)
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            if end is not None and end.tzinfo is None:
                end = end.replace(tzinfo=timezone.utc)
            if recorded < start or (end is not None and recorded > end):
                require_sms_capacity(db, tenant_id)
                existing.occurred_at = occurred_at or datetime.now(timezone.utc)
                db.flush()
        return existing, False

    require_sms_capacity(db, tenant_id)
    now = occurred_at or datetime.now(timezone.utc)
    usage = existing or UsageEventOutbox(tenant_id=tenant_id, meter_key=SMS_METER, quantity=1,
                                         idempotency_key=key, sms_source=source)
    usage.delivery_state = "held"
    usage.occurred_at = now
    usage.created_at = now
    db.add(usage)
    db.flush()
    return usage, True


def settle_sms_usage(db: Session, tenant_id: int, key: str, outcome: str) -> None:
    """Settle trusted usage after the carrier reports acceptance or rejection."""
    state = {"accepted": "pending", "rejected": "released", "unknown": "uncertain"}[outcome]
    usage = get_sms_usage(db, tenant_id, key, lock=True)
    if usage is not None and usage.sms_source in SMS_SOURCES and usage.delivery_state in {"held", "uncertain"}:
        usage.delivery_state = state
        db.flush()
