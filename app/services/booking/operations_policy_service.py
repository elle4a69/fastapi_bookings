"""Centralized Versioned Booking Operations Policy Service."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ...models.disruption import BookingOperationsPolicy
from ...models.provider import Provider
from ..outbox_service import create_outbox_event


class PolicyValidationError(Exception):
    """Raised when policy update fields fail validation (HTTP 422)."""


class PolicyNotFoundError(Exception):
    """Raised when target provider or policy scope is missing/cross-tenant (HTTP 404)."""


ALLOWED_AUTONOMY_LEVELS = frozenset(
    {"observe", "propose", "auto_notify", "auto_reschedule_with_consent"}
)
ALLOWED_PLANNING_HORIZONS = frozenset({"local_day"})

CONSERVATIVE_POLICY_DEFAULTS: Dict[str, Any] = {
    "autonomy_level": "observe",
    "delay_intervention_threshold_minutes": 15,
    "delay_threshold_strict_gt": True,
    "max_auto_pushback_minutes": 30,
    "max_affected_bookings": 3,
    "planning_horizon_scope": "local_day",
    "require_explicit_client_consent": True,
    "allow_no_show_auto_cancel": False,
    "allow_shortened_service": False,
    "allow_provider_reassignment": False,
    "eta_cooldown_minutes": 30,
    "checkin_window_before_minutes": 30,
    "checkin_window_after_minutes": 30,
    "no_show_threshold_minutes": 25,
    "wait_initial_debounce_seconds": 60,
    "wait_followup_debounce_seconds": 30,
    "arrival_followup_minutes": 2,
    "service_end_warning_minutes": 5,
    "manual_takeover_minutes": 30,
    "scheduled_action_min_seconds": 30,
    "scheduled_action_max_days": 7,
}

_INT_BOUNDS: Dict[str, tuple[int, int]] = {
    "delay_intervention_threshold_minutes": (1, 180),
    "max_auto_pushback_minutes": (0, 240),
    "max_affected_bookings": (1, 20),
    "eta_cooldown_minutes": (1, 240),
    "checkin_window_before_minutes": (0, 240),
    "checkin_window_after_minutes": (0, 240),
    "no_show_threshold_minutes": (5, 240),
    "wait_initial_debounce_seconds": (0, 600),
    "wait_followup_debounce_seconds": (0, 600),
    "arrival_followup_minutes": (0, 60),
    "service_end_warning_minutes": (0, 60),
    "manual_takeover_minutes": (1, 480),
    "scheduled_action_min_seconds": (5, 3600),
    "scheduled_action_max_days": (1, 30),
}

_BOOL_FIELDS = frozenset(
    {
        "delay_threshold_strict_gt",
        "require_explicit_client_consent",
        "allow_no_show_auto_cancel",
        "allow_shortened_service",
        "allow_provider_reassignment",
    }
)


@dataclass(frozen=True)
class EffectiveOperationsPolicy:
    """Resolved effective operations policy snapshot."""

    tenant_id: int
    provider_id: Optional[int]
    policy_version: int
    source: str  # "provider_override" | "tenant_default" | "stack_default"
    autonomy_level: str
    delay_intervention_threshold_minutes: int
    delay_threshold_strict_gt: bool
    max_auto_pushback_minutes: int
    max_affected_bookings: int
    planning_horizon_scope: str
    require_explicit_client_consent: bool
    allow_no_show_auto_cancel: bool
    allow_shortened_service: bool
    allow_provider_reassignment: bool
    eta_cooldown_minutes: int
    checkin_window_before_minutes: int
    checkin_window_after_minutes: int
    no_show_threshold_minutes: int
    wait_initial_debounce_seconds: int
    wait_followup_debounce_seconds: int
    arrival_followup_minutes: int
    service_end_warning_minutes: int
    manual_takeover_minutes: int
    scheduled_action_min_seconds: int
    scheduled_action_max_days: int

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _snapshot_from_row(
    row: BookingOperationsPolicy,
    *,
    tenant_id: int,
    provider_id: Optional[int],
    source: str,
) -> EffectiveOperationsPolicy:
    return EffectiveOperationsPolicy(
        tenant_id=tenant_id,
        provider_id=provider_id,
        policy_version=int(row.policy_version),
        source=source,
        autonomy_level=str(row.autonomy_level),
        delay_intervention_threshold_minutes=int(row.delay_intervention_threshold_minutes),
        delay_threshold_strict_gt=bool(row.delay_threshold_strict_gt),
        max_auto_pushback_minutes=int(row.max_auto_pushback_minutes),
        max_affected_bookings=int(row.max_affected_bookings),
        planning_horizon_scope=str(row.planning_horizon_scope),
        require_explicit_client_consent=bool(row.require_explicit_client_consent),
        allow_no_show_auto_cancel=bool(row.allow_no_show_auto_cancel),
        allow_shortened_service=bool(row.allow_shortened_service),
        allow_provider_reassignment=bool(row.allow_provider_reassignment),
        eta_cooldown_minutes=int(row.eta_cooldown_minutes),
        checkin_window_before_minutes=int(row.checkin_window_before_minutes),
        checkin_window_after_minutes=int(row.checkin_window_after_minutes),
        no_show_threshold_minutes=int(row.no_show_threshold_minutes),
        wait_initial_debounce_seconds=int(row.wait_initial_debounce_seconds),
        wait_followup_debounce_seconds=int(row.wait_followup_debounce_seconds),
        arrival_followup_minutes=int(row.arrival_followup_minutes),
        service_end_warning_minutes=int(row.service_end_warning_minutes),
        manual_takeover_minutes=int(row.manual_takeover_minutes),
        scheduled_action_min_seconds=int(row.scheduled_action_min_seconds),
        scheduled_action_max_days=int(row.scheduled_action_max_days),
    )


def validate_policy_updates(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Validate policy update dictionary strictly against allowed fields, enums, and bounds."""
    if not isinstance(updates, dict):
        raise PolicyValidationError("Policy updates must be a mapping.")

    cleaned: Dict[str, Any] = {}
    for key, val in updates.items():
        if key not in CONSERVATIVE_POLICY_DEFAULTS:
            raise PolicyValidationError(f"Unknown operations policy field: '{key}'.")
        if val is None:
            raise PolicyValidationError(f"Operations policy field '{key}' cannot be null.")

        if key == "autonomy_level":
            if not isinstance(val, str) or val not in ALLOWED_AUTONOMY_LEVELS:
                raise PolicyValidationError(
                    f"autonomy_level must be one of {sorted(ALLOWED_AUTONOMY_LEVELS)}."
                )
            cleaned[key] = val
        elif key == "planning_horizon_scope":
            if not isinstance(val, str) or val not in ALLOWED_PLANNING_HORIZONS:
                raise PolicyValidationError(
                    f"planning_horizon_scope must be one of {sorted(ALLOWED_PLANNING_HORIZONS)}."
                )
            cleaned[key] = val
        elif key in _BOOL_FIELDS:
            if not isinstance(val, bool):
                raise PolicyValidationError(f"Field '{key}' must be a boolean.")
            cleaned[key] = val
        elif key in _INT_BOUNDS:
            if isinstance(val, bool) or not isinstance(val, int):
                raise PolicyValidationError(f"Field '{key}' must be an integer.")
            lo, hi = _INT_BOUNDS[key]
            if val < lo or val > hi:
                raise PolicyValidationError(
                    f"Field '{key}' must be between {lo} and {hi} (got {val})."
                )
            cleaned[key] = val

    return cleaned


def get_effective_policy(
    db: Session,
    *,
    tenant_id: int,
    provider_id: Optional[int] = None,
) -> EffectiveOperationsPolicy:
    """Resolve effective policy (provider override -> tenant default -> stack defaults). Strictly read-only."""
    if provider_id is not None:
        provider_row = (
            db.query(BookingOperationsPolicy)
            .filter(
                BookingOperationsPolicy.tenant_id == tenant_id,
                BookingOperationsPolicy.provider_id == provider_id,
            )
            .first()
        )
        if provider_row is not None:
            return _snapshot_from_row(
                provider_row,
                tenant_id=tenant_id,
                provider_id=provider_id,
                source="provider_override",
            )

    tenant_row = (
        db.query(BookingOperationsPolicy)
        .filter(
            BookingOperationsPolicy.tenant_id == tenant_id,
            BookingOperationsPolicy.provider_id.is_(None),
        )
        .first()
    )
    if tenant_row is not None:
        return _snapshot_from_row(
            tenant_row,
            tenant_id=tenant_id,
            provider_id=provider_id,
            source="tenant_default",
        )

    return EffectiveOperationsPolicy(
        tenant_id=tenant_id,
        provider_id=provider_id,
        policy_version=0,
        source="stack_default",
        **CONSERVATIVE_POLICY_DEFAULTS,
    )


def upsert_policy(
    db: Session,
    *,
    tenant_id: int,
    provider_id: Optional[int] = None,
    updates: Dict[str, Any],
    actor_user_id: Optional[int] = None,
) -> BookingOperationsPolicy:
    """Create or update a tenant-default or provider-override policy (flush-only)."""
    if provider_id is not None:
        provider = (
            db.query(Provider)
            .filter(
                Provider.id == provider_id,
                Provider.tenant_id == tenant_id,
                Provider.deleted_at.is_(None),
            )
            .first()
        )
        if provider is None:
            raise PolicyNotFoundError("Provider not found for tenant.")

    cleaned = validate_policy_updates(updates)

    query = db.query(BookingOperationsPolicy).filter(
        BookingOperationsPolicy.tenant_id == tenant_id
    )
    if provider_id is None:
        query = query.filter(BookingOperationsPolicy.provider_id.is_(None))
    else:
        query = query.filter(BookingOperationsPolicy.provider_id == provider_id)

    now_utc = datetime.now(timezone.utc)
    existing = query.with_for_update().first()

    if existing is None:
        seed = dict(CONSERVATIVE_POLICY_DEFAULTS)
        seed.update(cleaned)
        row = BookingOperationsPolicy(
            tenant_id=tenant_id,
            provider_id=provider_id,
            policy_version=1,
            updated_by_user_id=actor_user_id,
            created_at=now_utc,
            updated_at=now_utc,
            **seed,
        )
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            # Concurrent insert won; lock and update it
            existing = query.with_for_update().first()
            if existing is None:
                raise
        else:
            create_outbox_event(
                db,
                "operations_policy.updated",
                {
                    "tenant_id": tenant_id,
                    "provider_id": provider_id,
                    "policy_version": row.policy_version,
                    "updated_fields": sorted(cleaned.keys()),
                    "actor_user_id": actor_user_id,
                },
                tenant_id=tenant_id,
            )
            db.flush()
            return row

    for key, val in cleaned.items():
        setattr(existing, key, val)
    existing.policy_version = int(existing.policy_version or 1) + 1
    existing.updated_by_user_id = actor_user_id
    existing.updated_at = now_utc

    create_outbox_event(
        db,
        "operations_policy.updated",
        {
            "tenant_id": tenant_id,
            "provider_id": provider_id,
            "policy_version": existing.policy_version,
            "updated_fields": sorted(cleaned.keys()),
            "actor_user_id": actor_user_id,
        },
        tenant_id=tenant_id,
    )
    db.flush()
    return existing
