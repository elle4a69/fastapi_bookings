"""Usage metering service for recording and dispatching consumption events."""

from datetime import datetime, timedelta, timezone
import logging
from typing import Optional
import uuid
from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from app.models.platform_billing import UsageEventOutbox
from app.services.platform_billing.flexprice_client import (
    FlexpriceClient, FlexpriceUsageNotAccepted, flexprice_client,
)

logger = logging.getLogger(__name__)
_MAX_ATTEMPTS = 5
_CLAIM_SECONDS = 120
_AUTOMATIC_RETRY_WINDOW = timedelta(minutes=30)


class UsageMeteringService:
    """Records metered usage and dispatches batches to external billing provider."""

    @classmethod
    def record_usage(
        cls,
        db: Session,
        tenant_id: int,
        meter_key: str,
        quantity: int = 1,
        idempotency_key: Optional[str] = None,
        occurred_at: Optional[datetime] = None,
        commit: bool = True,
    ) -> UsageEventOutbox:
        """Record a metered usage event in the outbox with idempotency guarantees.

        Args:
            db: Database session.
            tenant_id: Internal tenant ID incurring the usage.
            meter_key: Meter identifier (e.g. 'sms_outbound', 'ai_tokens').
            quantity: Units consumed.
            idempotency_key: Unique key. If None, a unique UUID key is generated.
            occurred_at: Occurrence timestamp. Defaults to UTC now.

        Returns:
            The created or pre-existing UsageEventOutbox record.
        """
        key = idempotency_key or f"usage:{tenant_id}:{meter_key}:{uuid.uuid4()}"

        existing = (
            db.query(UsageEventOutbox)
            .filter(UsageEventOutbox.idempotency_key == key)
            .first()
        )
        if existing:
            if (existing.tenant_id, existing.meter_key, existing.quantity) != (tenant_id, meter_key, quantity):
                raise ValueError("Usage event ID is already in use")
            return existing

        now = datetime.now(timezone.utc)
        record = UsageEventOutbox(
            tenant_id=tenant_id,
            idempotency_key=key,
            meter_key=meter_key,
            quantity=quantity,
            occurred_at=occurred_at or now,
            delivery_state="pending",
            retry_count=0,
            created_at=now,
        )
        db.add(record)
        if commit:
            db.commit()
            db.refresh(record)
        else:
            # The caller owns the transaction: usage, outbound job and any
            # related notification must succeed or roll back together.
            db.flush()
        return record

    @classmethod
    def dispatch_pending_usage(
        cls,
        db: Session,
        client: Optional[FlexpriceClient] = None,
        batch_size: int = 50,
    ) -> int:
        """Dispatch accepted server-origin SMS with stable event IDs and fenced claims.

        Other and historical usage stays available for reconciliation. The
        caller supplies a worker-owned session; never call inside business writes.
        """
        from app.models.tenant import Tenant
        from app.services.sms.quota_reservations import SMS_METER, SMS_SOURCES

        api_client = client or flexprice_client
        now = datetime.now(timezone.utc)
        retry_cutoff = now - _AUTOMATIC_RETRY_WINDOW
        # Keep HTTP well within the claim even with a customized client timeout.
        if api_client.timeout > _CLAIM_SECONDS / 4:
            raise ValueError("Billing request timeout exceeds the dispatch safety budget")
        if db.get_bind().dialect.name != "postgresql":
            raise RuntimeError("SMS billing dispatch requires PostgreSQL")

        eligible = (
            db.query(UsageEventOutbox)
            .join(Tenant, Tenant.id == UsageEventOutbox.tenant_id)
            .filter(
                Tenant.is_sandbox.is_(False),
                UsageEventOutbox.meter_key == SMS_METER,
                UsageEventOutbox.sms_source.in_(SMS_SOURCES),
            )
        )
        exhausted = eligible.filter(
            or_(
                and_(UsageEventOutbox.delivery_state == "dispatching",
                     UsageEventOutbox.dispatch_claim_expires_at <= now,
                     or_(UsageEventOutbox.retry_count >= _MAX_ATTEMPTS,
                         UsageEventOutbox.occurred_at < retry_cutoff)),
                and_(UsageEventOutbox.delivery_state == "pending",
                     UsageEventOutbox.retry_count > 0,
                     UsageEventOutbox.occurred_at < retry_cutoff),
            ),
        ).with_for_update(skip_locked=True).limit(max(1, min(batch_size, 100))).all()
        for event in exhausted:
            event.delivery_state = "dispatch_review"
            event.dispatch_claim_token = None
            event.dispatch_claim_expires_at = None
            event.dispatch_next_attempt_at = None

        pending_events = eligible.filter(
            UsageEventOutbox.retry_count < _MAX_ATTEMPTS,
            or_(
                and_(UsageEventOutbox.delivery_state == "pending",
                     or_(UsageEventOutbox.retry_count == 0,
                         UsageEventOutbox.occurred_at >= retry_cutoff),
                     or_(UsageEventOutbox.dispatch_next_attempt_at.is_(None),
                         UsageEventOutbox.dispatch_next_attempt_at <= now)),
                and_(UsageEventOutbox.delivery_state == "dispatching",
                     UsageEventOutbox.dispatch_claim_expires_at <= now,
                     UsageEventOutbox.occurred_at >= retry_cutoff),
            ),
        ).order_by(UsageEventOutbox.id).with_for_update(skip_locked=True).limit(
            max(1, min(batch_size, 100))
        ).all()

        token = str(uuid.uuid4())
        items = []
        for event in pending_events:
            occurred = event.occurred_at
            if occurred.tzinfo is None:
                occurred = occurred.replace(tzinfo=timezone.utc)
            items.append({
                "event_id": event.idempotency_key,
                "external_customer_id": f"tenant_{event.tenant_id}",
                "event_name": event.meter_key,
                "properties": {"quantity": event.quantity},
                "timestamp": occurred.astimezone(timezone.utc).isoformat(),
            })
            event.delivery_state = "dispatching"
            event.retry_count += 1
            event.dispatch_claim_token = token
            event.dispatch_claim_expires_at = now + timedelta(seconds=_CLAIM_SECONDS)
        db.commit()
        if not items:
            return 0

        error = None
        try:
            api_client.send_usage_events(items)
        except FlexpriceUsageNotAccepted as rejected:
            error = rejected

        completed_at = datetime.now(timezone.utc)
        owned_events = eligible.filter(
            UsageEventOutbox.delivery_state == "dispatching",
            UsageEventOutbox.dispatch_claim_token == token,
        ).populate_existing().with_for_update().all()
        for event in owned_events:
            event.dispatch_claim_token = None
            event.dispatch_claim_expires_at = None
            event.dispatch_next_attempt_at = None
            if error is None:
                event.delivery_state = "delivered"  # Accepted by the ingest API, not invoiced.
                event.delivered_at = completed_at
            elif error.definite_rejection and event.retry_count == 1:
                event.delivery_state = "failed"
            elif event.retry_count >= _MAX_ATTEMPTS:
                event.delivery_state = "dispatch_review"
            else:
                event.delivery_state = "pending"
                event.dispatch_next_attempt_at = completed_at + timedelta(seconds=15 * 2 ** (event.retry_count - 1))
        db.commit()
        if error is not None:
            logger.warning("sms_usage_dispatch_not_accepted code=%s count=%s", error.code, len(owned_events))
            return 0
        return len(owned_events)


usage_metering_service = UsageMeteringService()
