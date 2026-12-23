"""Provider-scoped verification delivery with conservative usage reservations."""
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.models.platform_billing import UsageEventOutbox
from app.models.provider import Provider
from app.models.sms_account import SmsAccount
from app.services.sms.quota_reservations import reserve_sms_usage, settle_sms_usage
from app.services.sms.transports import get_transport_adapter
from app.services.sms.transports.base import OutboundSmsCommand, normalize_sms_destination


def recover_stale_verification_reservations(db: Session, tenant_id: int | None = None) -> int:
    """Expose interrupted sends for review without turning uncertainty into a charge."""
    from app.models.tenant import Tenant

    cutoff = datetime.now(timezone.utc) - timedelta(minutes=5)
    query = db.query(UsageEventOutbox).filter(
        UsageEventOutbox.delivery_state == "held",
        UsageEventOutbox.idempotency_key.like("sms-verification:%"),
        UsageEventOutbox.created_at < cutoff,
    )
    if tenant_id is not None:
        query = query.filter(UsageEventOutbox.tenant_id == tenant_id)
    else:
        non_sandbox_ids = db.query(Tenant.id).filter(Tenant.is_sandbox.is_(False))
        query = query.filter(UsageEventOutbox.tenant_id.in_(non_sandbox_ids))
    count = query.update({UsageEventOutbox.delivery_state: "uncertain"}, synchronize_session=False)
    db.commit()
    return count


async def deliver_verification_sms(db: Session, tenant_id: int, provider_id: int,
                                   phone: str, code: str, challenge_id: str) -> str:
    """Return accepted or unknown; definite failures do not create billable usage.

    The direct sender never creates ordinary conversation/message records.
    A caller may show an unknown outcome with the still-valid challenge, since
    a timeout can occur after a carrier accepted the message.
    """
    destination = normalize_sms_destination(phone)
    if not destination or not destination.isascii() or len(destination) != 11 or not destination.startswith("614"):
        raise HTTPException(status_code=400, detail="A valid Australian mobile number is required")
    provider = db.query(Provider).filter(Provider.id == provider_id,
        Provider.tenant_id == tenant_id, Provider.active.is_(True),
        Provider.deleted_at.is_(None)).first()
    if not provider:
        raise HTTPException(status_code=404, detail="Provider unavailable")
    accounts = db.query(SmsAccount).filter(SmsAccount.tenant_id == tenant_id,
        SmsAccount.provider_id == provider_id, SmsAccount.is_enabled.is_(True)).limit(2).all()
    if len(accounts) != 1 or accounts[0].transport_type not in {"mobilemessage", "android_gateway"}:
        raise HTTPException(status_code=503, detail="SMS verification is unavailable for this provider")
    usage_key = f"sms-verification:{tenant_id}:{challenge_id}"
    try:
        usage, reserved = reserve_sms_usage(db, tenant_id, usage_key, "verification")
        if not reserved:
            outcome = "accepted" if (
                usage.sms_source == "verification"
                and usage.delivery_state in {"pending", "dispatching", "delivered"}
            ) else "unknown"
            db.rollback()
            return outcome
        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise HTTPException(status_code=503, detail="SMS verification is temporarily unavailable") from None

    try:
        adapter = get_transport_adapter(accounts[0].transport_type)
        result = await adapter.send(accounts[0], OutboundSmsCommand(
            to=destination, body=f"Your verification code is {code}.", idempotency_key=challenge_id))
        outcome = "accepted" if result.ok else ("unknown" if result.retryable else "rejected")
    except Exception:
        # Transport exceptions can be raised after a provider accepted a send.
        outcome = "unknown"

    try:
        settle_sms_usage(db, tenant_id, usage_key, outcome)
        db.commit()
    except Exception:
        db.rollback()
        # The held record remains recoverable and the code may have arrived.
        return "unknown"
    if outcome == "rejected":
        raise HTTPException(status_code=503, detail="SMS verification is temporarily unavailable")
    return outcome
