"""Point-in-time Checkpoints, Transactional Rewind, and Replay Script Harvesting.

Captures a compressed JSON snapshot of all 43 mutable lifecycle tables and
``SimulationSession`` state for an ``is_sandbox=True`` tenant, enforces rolling
retention and compressed size caps, and restores the full sandbox state inside
a single DB transaction with PostgreSQL sequence synchronization and optional
deterministic client-turn replay script harvesting.
"""

from __future__ import annotations

import base64
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import enum
import json
import logging
from typing import Any, Dict, List, Optional, Tuple
import zlib

import sqlalchemy as sa
from sqlalchemy import or_, text
from sqlalchemy.orm import Session

from ...core.clock import set_cached_sandbox_clock
from ...models import (
    AdditionalFieldResponse,
    AppointmentAssistantMessage,
    AppointmentWorkflowCase,
    AppointmentWorkflowEvent,
    Booking,
    BookingEvent,
    BookingResourceAllocation,
    BookingSeries,
    BookingSlotAllocation,
    BulkSmsRecipient,
    Client,
    ClientDispute,
    DeviceToken,
    GdprConsent,
    GoogleCalendarEventLink,
    Invoice,
    InvoiceLine,
    ManagementReviewRequest,
    Notification,
    NotificationLog,
    NotificationPreference,
    OutboxEvent,
    Payment,
    ReservedTime,
    ShortLink,
    SimulationActor,
    SimulationCheckpoint,
    SimulationEvent,
    SimulationSession,
    SmsAccount,
    SmsAiJob,
    SmsArrivalCallSession,
    SmsArrivalCallSignal,
    SmsArrivalMessage,
    SmsArrivalSession,
    SmsBookingProposal,
    SmsConversation,
    SmsConversationEvent,
    SmsDeliveryReceipt,
    SmsInboundReceipt,
    SmsMessage,
    SmsNote,
    SmsOutboundJob,
    Tenant,
    Tip,
    WaitlistEntry,
    WebhookDelivery,
)
from ...models.simulation import DEFAULT_BEHAVIOR_WEIGHTS, SimulationRepairIncident
from ..sms.transports.fake import FakeTransportAdapter
from .lifecycle_runner import is_tick_lease_active, record_simulation_event
from .sandbox_reset import clear_mutable_sandbox_tables

logger = logging.getLogger(__name__)

SNAPSHOT_PREFIX = "zlib+b64:"
SNAPSHOT_VERSION = 1
MAX_SNAPSHOT_COMPRESSED_BYTES = 16 * 1024 * 1024


class CheckpointConflictError(RuntimeError):
    """Raised when an active tick lease blocks manual checkpoint or rewind."""


class CheckpointNotFoundError(LookupError):
    """Raised when a checkpoint does not exist for the target sandbox tenant."""


class CheckpointSizeExceededError(ValueError):
    """Raised when a compressed checkpoint snapshot exceeds MAX_SNAPSHOT_COMPRESSED_BYTES."""


class CheckpointCorruptError(ValueError):
    """Raised when a stored checkpoint payload cannot be decoded or validated."""


# Verified 43-table topological parent-to-child restore order (6 tiers).
RESTORE_ORDER: Tuple[Any, ...] = (
    # Tier 1: root mutable entities
    Client,
    OutboxEvent,
    SmsInboundReceipt,
    # Tier 2: children of Tier 1
    WebhookDelivery,
    BookingSeries,
    NotificationPreference,
    BulkSmsRecipient,
    DeviceToken,
    GdprConsent,
    ManagementReviewRequest,
    ReservedTime,
    WaitlistEntry,
    SmsConversation,
    # Tier 3: bookings
    Booking,
    # Tier 4: children of bookings / conversations / clients
    Invoice,
    Payment,
    ClientDispute,
    GoogleCalendarEventLink,
    BookingSlotAllocation,
    BookingResourceAllocation,
    BookingEvent,
    AdditionalFieldResponse,
    Notification,
    SmsNote,
    SmsConversationEvent,
    SmsBookingProposal,
    SmsArrivalSession,
    AppointmentWorkflowCase,
    # Tier 5: children of Tier 4 (including self-referential sms_messages)
    InvoiceLine,
    Tip,
    NotificationLog,
    SmsMessage,
    SmsArrivalCallSession,
    SmsArrivalCallSignal,
    SmsArrivalMessage,
    ShortLink,
    AppointmentWorkflowEvent,
    AppointmentAssistantMessage,
    SimulationActor,
    # Tier 6: leaf telemetry, receipts, jobs
    SmsDeliveryReceipt,
    SmsOutboundJob,
    SmsAiJob,
    SimulationEvent,
)

RESTORE_MODELS_BY_TABLE: Dict[str, Any] = {
    model.__table__.name: model for model in RESTORE_ORDER
}


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _ids(rows) -> List[int]:
    return [row[0] for row in rows if row and row[0] is not None]


def _serialize_value(col: sa.Column, val: Any) -> Any:
    if val is None:
        return None
    if isinstance(col.type, sa.DateTime):
        if isinstance(val, datetime):
            return _as_utc(val).isoformat()
        return str(val)
    if isinstance(col.type, sa.Date):
        if isinstance(val, (date, datetime)):
            return val.isoformat()
        return str(val)
    if isinstance(col.type, sa.Time):
        if isinstance(val, time):
            return val.isoformat()
        return str(val)
    if isinstance(col.type, sa.Numeric):
        return str(val)
    if isinstance(col.type, sa.Enum):
        if isinstance(val, enum.Enum):
            return val.value
        return str(val)
    if isinstance(val, Decimal):
        return str(val)
    if isinstance(val, enum.Enum):
        return val.value
    if isinstance(val, datetime):
        return _as_utc(val).isoformat()
    return val


def _deserialize_enum(col: sa.Column, raw: Any) -> Any:
    if raw is None:
        return None
    enum_cls = getattr(col.type, "enum_class", None)
    if enum_cls is not None:
        if isinstance(raw, enum_cls):
            return raw
        try:
            return enum_cls(raw)
        except ValueError:
            pass
        if isinstance(raw, str):
            try:
                return enum_cls[raw]
            except KeyError:
                pass
        raise CheckpointCorruptError(
            f"Invalid enum value {raw!r} for {col.table.name}.{col.name} ({enum_cls.__name__})."
        )
    allowed = getattr(col.type, "enums", None)
    if allowed and raw not in allowed:
        raise CheckpointCorruptError(
            f"Invalid enum value {raw!r} for {col.table.name}.{col.name}; allowed={allowed}."
        )
    return raw


def _deserialize_value(col: sa.Column, raw: Any) -> Any:
    if raw is None:
        return None
    if isinstance(col.type, sa.DateTime):
        if isinstance(raw, datetime):
            dt = raw
        elif isinstance(raw, str):
            try:
                dt = datetime.fromisoformat(raw)
            except ValueError as exc:
                raise CheckpointCorruptError(
                    f"Invalid datetime {raw!r} for {col.table.name}.{col.name}."
                ) from exc
        else:
            raise CheckpointCorruptError(
                f"Expected ISO datetime string for {col.table.name}.{col.name}, got {type(raw).__name__}."
            )
        if getattr(col.type, "timezone", False):
            return _as_utc(dt)
        return _as_utc(dt).replace(tzinfo=None)
    if isinstance(col.type, sa.Date):
        if isinstance(raw, date) and not isinstance(raw, datetime):
            return raw
        try:
            return date.fromisoformat(str(raw))
        except ValueError as exc:
            raise CheckpointCorruptError(
                f"Invalid date {raw!r} for {col.table.name}.{col.name}."
            ) from exc
    if isinstance(col.type, sa.Time):
        if isinstance(raw, time):
            return raw
        try:
            return time.fromisoformat(str(raw))
        except ValueError as exc:
            raise CheckpointCorruptError(
                f"Invalid time {raw!r} for {col.table.name}.{col.name}."
            ) from exc
    if isinstance(col.type, sa.Numeric):
        try:
            return Decimal(str(raw))
        except Exception as exc:
            raise CheckpointCorruptError(
                f"Invalid numeric {raw!r} for {col.table.name}.{col.name}."
            ) from exc
    if isinstance(col.type, sa.Enum):
        return _deserialize_enum(col, raw)
    return raw


def _serialize_row(model: Any, obj: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for col in model.__table__.columns:
        out[col.name] = _serialize_value(col, getattr(obj, col.name))
    return out


def _deserialize_row(model: Any, raw_row: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(raw_row, dict):
        raise CheckpointCorruptError(
            f"Snapshot row for {model.__table__.name} must be a dict."
        )
    out: Dict[str, Any] = {}
    for col in model.__table__.columns:
        if col.name in raw_row:
            out[col.name] = _deserialize_value(col, raw_row[col.name])
    return out


def _collect_mutable_rows(db: Session, tenant_id: int) -> Dict[str, List[Dict[str, Any]]]:
    """Collect all 43 mutable tables' rows for ``tenant_id`` ordered by ``id ASC``."""
    booking_ids = _ids(db.query(Booking.id).filter(Booking.tenant_id == tenant_id).all())
    client_ids = _ids(db.query(Client.id).filter(Client.tenant_id == tenant_id).all())
    sms_account_ids = _ids(
        db.query(SmsAccount.id).filter(SmsAccount.tenant_id == tenant_id).all()
    )
    conversation_ids = _ids(
        db.query(SmsConversation.id).filter(SmsConversation.tenant_id == tenant_id).all()
    )
    message_ids = _ids(
        db.query(SmsMessage.id).filter(SmsMessage.tenant_id == tenant_id).all()
    )
    outbox_ids = _ids(
        db.query(OutboxEvent.id).filter(OutboxEvent.tenant_id == tenant_id).all()
    )
    notif_ids = _ids(
        db.query(Notification.id).filter(Notification.tenant_id == tenant_id).all()
    )

    tables_data: Dict[str, List[Dict[str, Any]]] = {}

    for model in RESTORE_ORDER:
        table_name = model.__table__.name
        rows: List[Any] = []

        if model is BookingResourceAllocation:
            if booking_ids:
                rows = (
                    db.query(model)
                    .filter(model.booking_id.in_(booking_ids))
                    .order_by(model.id.asc())
                    .all()
                )
        elif model is BookingEvent:
            if booking_ids:
                rows = (
                    db.query(model)
                    .filter(model.booking_id.in_(booking_ids))
                    .order_by(model.id.asc())
                    .all()
                )
        elif model is AdditionalFieldResponse:
            conds = []
            if booking_ids:
                conds.append(model.booking_id.in_(booking_ids))
            if client_ids:
                conds.append(model.client_id.in_(client_ids))
            if conds:
                rows = (
                    db.query(model)
                    .filter(or_(*conds))
                    .order_by(model.id.asc())
                    .all()
                )
        elif model is NotificationPreference:
            if client_ids:
                rows = (
                    db.query(model)
                    .filter(model.client_id.in_(client_ids))
                    .order_by(model.id.asc())
                    .all()
                )
        elif model is NotificationLog:
            conds = []
            if booking_ids:
                conds.append(model.booking_id.in_(booking_ids))
            if client_ids:
                conds.append(model.client_id.in_(client_ids))
            if outbox_ids:
                conds.append(model.outbox_event_id.in_(outbox_ids))
            if notif_ids:
                conds.append(model.notification_id.in_(notif_ids))
            if conds:
                rows = (
                    db.query(model)
                    .filter(or_(*conds))
                    .order_by(model.id.asc())
                    .all()
                )
        elif model is SmsArrivalSession:
            conds = []
            if booking_ids:
                conds.append(model.booking_id.in_(booking_ids))
            if conversation_ids:
                conds.append(model.conversation_id.in_(conversation_ids))
            if conds:
                rows = (
                    db.query(model)
                    .filter(or_(*conds))
                    .order_by(model.id.asc())
                    .all()
                )
        elif model is SmsInboundReceipt:
            if sms_account_ids:
                rows = (
                    db.query(model)
                    .filter(model.sms_account_id.in_(sms_account_ids))
                    .order_by(model.id.asc())
                    .all()
                )
        elif model is SmsDeliveryReceipt:
            if message_ids:
                rows = (
                    db.query(model)
                    .filter(model.message_id.in_(message_ids))
                    .order_by(model.id.asc())
                    .all()
                )
        elif model is DeviceToken:
            rows = (
                db.query(model)
                .filter(model.tenant_id == tenant_id, model.client_id.isnot(None))
                .order_by(model.id.asc())
                .all()
            )
        else:
            rows = (
                db.query(model)
                .filter(model.tenant_id == tenant_id)
                .order_by(model.id.asc())
                .all()
            )

        # Deduplicate by primary key while preserving id ASC order
        seen_ids: set[int] = set()
        serialized: List[Dict[str, Any]] = []
        for obj in rows:
            pk = int(obj.id)
            if pk in seen_ids:
                continue
            seen_ids.add(pk)
            serialized.append(_serialize_row(model, obj))
        tables_data[table_name] = serialized

    return tables_data


def _encode_snapshot(envelope: Dict[str, Any]) -> str:
    raw_bytes = json.dumps(envelope, separators=(",", ":")).encode("utf-8")
    compressed = zlib.compress(raw_bytes, level=6)
    blob = SNAPSHOT_PREFIX + base64.b64encode(compressed).decode("ascii")
    if len(blob) > MAX_SNAPSHOT_COMPRESSED_BYTES:
        raise CheckpointSizeExceededError(
            f"Checkpoint snapshot size ({len(blob)} bytes) exceeds maximum allowed "
            f"({MAX_SNAPSHOT_COMPRESSED_BYTES} bytes)."
        )
    return blob


def _decode_snapshot(blob: str) -> Dict[str, Any]:
    if not isinstance(blob, str) or not blob.startswith(SNAPSHOT_PREFIX):
        raise CheckpointCorruptError("Checkpoint payload missing required 'zlib+b64:' prefix.")
    b64_part = blob[len(SNAPSHOT_PREFIX):]
    try:
        compressed = base64.b64decode(b64_part.encode("ascii"), validate=True)
        raw_bytes = zlib.decompress(compressed)
        envelope = json.loads(raw_bytes.decode("utf-8"))
    except Exception as exc:
        raise CheckpointCorruptError(f"Failed to decode checkpoint snapshot: {exc}") from exc

    if not isinstance(envelope, dict):
        raise CheckpointCorruptError("Decoded checkpoint envelope must be a JSON object.")
    if "session_state" not in envelope or "tables" not in envelope:
        raise CheckpointCorruptError("Checkpoint envelope missing 'session_state' or 'tables'.")
    if not isinstance(envelope["session_state"], dict) or not isinstance(envelope["tables"], dict):
        raise CheckpointCorruptError("Checkpoint 'session_state' and 'tables' must be JSON objects.")
    return envelope


def _serialize_session_state(session: SimulationSession) -> Dict[str, Any]:
    return {
        "virtual_now": _as_utc(session.virtual_now).isoformat(),
        "next_spawn_at": _as_utc(session.next_spawn_at).isoformat() if session.next_spawn_at else None,
        "speed_multiplier": float(session.speed_multiplier),
        "spawn_interval_sim_minutes": int(session.spawn_interval_sim_minutes),
        "max_concurrent_clients": int(session.max_concurrent_clients),
        "behavior_weights_json": dict(session.behavior_weights_json or DEFAULT_BEHAVIOR_WEIGHTS),
        "total_ticks": int(session.total_ticks or 0),
        "total_clients_spawned": int(session.total_clients_spawned or 0),
        "total_bookings_created": int(session.total_bookings_created or 0),
        "total_arrivals_completed": int(session.total_arrivals_completed or 0),
        "total_errors": int(session.total_errors or 0),
        "run_epoch": int(session.run_epoch or 1),
        "seed_value": session.seed_value,
        "last_error": session.last_error,
        "simulate_provider_actions": (
            bool(session.simulate_provider_actions)
            if getattr(session, "simulate_provider_actions", None) is not None
            else True
        ),
    }


def _prune_checkpoints(db: Session, session: SimulationSession, keep_checkpoint_id: int) -> None:
    max_cp = max(1, int(session.max_checkpoints or 20))
    existing = (
        db.query(SimulationCheckpoint)
        .filter(SimulationCheckpoint.session_id == session.id)
        .order_by(SimulationCheckpoint.id.asc())
        .all()
    )
    excess = len(existing) - max_cp
    if excess <= 0:
        return

    protected_ids = {
        row[0]
        for row in db.query(SimulationRepairIncident.checkpoint_id)
        .filter(
            SimulationRepairIncident.session_id == session.id,
            SimulationRepairIncident.status.in_(["pending", "in_progress"]),
            SimulationRepairIncident.checkpoint_id.isnot(None),
        )
        .all()
        if row and row[0] is not None
    }
    protected_ids.add(keep_checkpoint_id)

    candidates = [cp for cp in existing if cp.id not in protected_ids]
    auto_candidates = [cp for cp in candidates if cp.kind == "auto"]
    other_candidates = [cp for cp in candidates if cp.kind != "auto"]
    to_delete = (auto_candidates + other_candidates)[:excess]
    if to_delete:
        delete_ids = [cp.id for cp in to_delete]
        db.query(SimulationCheckpoint).filter(
            SimulationCheckpoint.id.in_(delete_ids)
        ).delete(synchronize_session=False)


def _harvest_replay_script(
    db: Session,
    session: SimulationSession,
) -> Dict[str, Any]:
    """Harvest recorded synthetic client turns keyed by ACMA phone before clearing tables.

    Merges with any existing ``session.replay_script_json`` so consecutive rewinds
    preserve the longest recorded turn history per phone.
    """
    merged: Dict[str, Any] = {}
    if isinstance(session.replay_script_json, dict):
        for phone, entry in session.replay_script_json.items():
            if isinstance(entry, dict):
                merged[str(phone)] = {
                    "phone": str(phone),
                    "persona_key": entry.get("persona_key"),
                    "display_name": entry.get("display_name"),
                    "behavior_profile": entry.get("behavior_profile"),
                    "target_service": entry.get("target_service"),
                    "recorded_turns": list(entry.get("recorded_turns") or []),
                }

    actors = (
        db.query(SimulationActor)
        .filter(SimulationActor.session_id == session.id)
        .order_by(SimulationActor.id.asc())
        .all()
    )
    for actor in actors:
        meta = actor.metadata_json if isinstance(actor.metadata_json, dict) else {}
        turns = meta.get("recorded_turns")
        if not isinstance(turns, list) or not turns:
            continue
        existing = merged.get(actor.phone)
        existing_turns = list(existing.get("recorded_turns") or []) if isinstance(existing, dict) else []
        if len(turns) >= len(existing_turns):
            merged[actor.phone] = {
                "phone": actor.phone,
                "persona_key": actor.persona_key,
                "display_name": actor.display_name,
                "behavior_profile": actor.behavior_profile,
                "target_service": meta.get("target_service"),
                "recorded_turns": list(turns),
            }
    return merged


def _sync_postgres_sequences(db: Session) -> None:
    """Synchronize PostgreSQL serial/identity sequences for all 43 restored tables."""
    bind = db.get_bind()
    if bind is None or bind.dialect.name != "postgresql":
        return
    for model in RESTORE_ORDER:
        table_name = model.__table__.name  # static allowlist from RESTORE_ORDER only
        seq_name = db.execute(
            text("SELECT pg_get_serial_sequence(:tbl, 'id')"),
            {"tbl": table_name},
        ).scalar()
        if seq_name:
            db.execute(
                text(
                    f"SELECT setval(:seq, "
                    f"COALESCE((SELECT MAX(id) FROM {table_name}), 1), "
                    f"(SELECT COUNT(*) > 0 FROM {table_name}))"
                ),
                {"seq": seq_name},
            )


def create_checkpoint(
    db: Session,
    tenant_id: int,
    *,
    label: Optional[str] = None,
    kind: str = "manual",
    check_lease: bool = True,
    commit: bool = True,
) -> SimulationCheckpoint:
    """Capture a point-in-time compressed snapshot of a sandbox tenant."""
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        raise ValueError(f"Tenant {tenant_id} not found.")
    if not tenant.is_sandbox:
        raise PermissionError(
            f"Refusing to create checkpoint on non-sandbox tenant '{tenant.subdomain}' (id={tenant.id})."
        )

    session = (
        db.query(SimulationSession).filter(SimulationSession.tenant_id == tenant_id).first()
    )
    if session is None:
        raise ValueError(f"SimulationSession for tenant_id={tenant_id} not found.")

    if check_lease and is_tick_lease_active(session):
        raise CheckpointConflictError(
            "Cannot create checkpoint while a simulation tick is actively running."
        )

    vnow = _as_utc(session.virtual_now)
    tables_data = _collect_mutable_rows(db, tenant_id)
    envelope = {
        "version": SNAPSHOT_VERSION,
        "tenant_id": tenant_id,
        "session_id": session.id,
        "session_state": _serialize_session_state(session),
        "tables": tables_data,
    }
    blob = _encode_snapshot(envelope)

    resolved_label = (label or "").strip()
    if not resolved_label:
        prefix = "Auto" if kind == "auto" else "Manual"
        resolved_label = f"{prefix} @ {vnow.strftime('%H:%M UTC')}"

    cp = SimulationCheckpoint(
        tenant_id=tenant_id,
        session_id=session.id,
        label=resolved_label[:160],
        kind=kind,
        virtual_now=vnow,
        run_epoch=int(session.run_epoch or 1),
        actors_count=len(tables_data.get("simulation_actors", [])),
        bookings_count=len(tables_data.get("bookings", [])),
        messages_count=len(tables_data.get("sms_messages", [])),
        errors_count=int(session.total_errors or 0),
        snapshot_json=blob,
        size_bytes=len(blob),
    )
    db.add(cp)
    db.flush()

    session.last_checkpoint_virtual_at = vnow
    _prune_checkpoints(db, session, keep_checkpoint_id=cp.id)

    if commit:
        db.commit()
        db.refresh(cp)
    else:
        db.flush()

    logger.info(
        "Created simulation checkpoint id=%s tenant_id=%s kind=%s size_bytes=%s virtual_now=%s",
        cp.id,
        tenant_id,
        kind,
        cp.size_bytes,
        vnow.isoformat(),
    )
    return cp


def maybe_create_auto_checkpoint(
    db: Session,
    session: SimulationSession,
) -> Optional[SimulationCheckpoint]:
    """Create an automatic checkpoint if the configured sim-minute interval has elapsed.

    Called inside ``run_single_simulation_tick()`` while the tick lease is already
    held, so ``check_lease=False``.
    """
    interval = int(session.auto_checkpoint_interval_sim_minutes or 0)
    if interval <= 0:
        return None

    vnow = _as_utc(session.virtual_now)
    last_cp_at = session.last_checkpoint_virtual_at
    if last_cp_at is not None:
        elapsed = vnow - _as_utc(last_cp_at)
        if elapsed < timedelta(minutes=interval):
            return None

    return create_checkpoint(
        db,
        session.tenant_id,
        label=f"Auto @ {vnow.strftime('%H:%M UTC')}",
        kind="auto",
        check_lease=False,
        commit=True,
    )


def rewind_to_checkpoint(
    db: Session,
    tenant_id: int,
    checkpoint_id: int,
    *,
    replay_recorded_turns: bool = False,
    check_lease: bool = True,
    commit: bool = True,
) -> Tuple[SimulationSession, SimulationCheckpoint]:
    """Transactionally restore a sandbox tenant's mutable state to ``checkpoint_id``."""
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        raise ValueError(f"Tenant {tenant_id} not found.")
    if not tenant.is_sandbox:
        raise PermissionError(
            f"Refusing to rewind non-sandbox tenant '{tenant.subdomain}' (id={tenant.id})."
        )

    session = (
        db.query(SimulationSession).filter(SimulationSession.tenant_id == tenant_id).first()
    )
    if session is None:
        raise ValueError(f"SimulationSession for tenant_id={tenant_id} not found.")

    cp = (
        db.query(SimulationCheckpoint)
        .filter(
            SimulationCheckpoint.id == checkpoint_id,
            SimulationCheckpoint.tenant_id == tenant_id,
        )
        .first()
    )
    if cp is None:
        raise CheckpointNotFoundError(
            f"Checkpoint {checkpoint_id} not found for sandbox tenant {tenant_id}."
        )

    if check_lease and is_tick_lease_active(session):
        raise CheckpointConflictError(
            "Cannot rewind sandbox while a simulation tick is actively running."
        )

    # Decode and pre-validate ALL rows before mutating anything (fail-closed)
    envelope = _decode_snapshot(cp.snapshot_json)
    session_state = envelope["session_state"]
    raw_tables = envelope["tables"]

    deserialized_tables: Dict[str, List[Dict[str, Any]]] = {}
    for model in RESTORE_ORDER:
        table_name = model.__table__.name
        raw_rows = raw_tables.get(table_name, [])
        if not isinstance(raw_rows, list):
            raise CheckpointCorruptError(
                f"Snapshot table '{table_name}' must be a JSON array."
            )
        deserialized_tables[table_name] = [
            _deserialize_row(model, row) for row in raw_rows
        ]

    # Validate session_state timestamps up front
    raw_vnow = session_state.get("virtual_now")
    if not raw_vnow:
        raise CheckpointCorruptError("Snapshot session_state missing 'virtual_now'.")
    try:
        restored_vnow = _as_utc(datetime.fromisoformat(str(raw_vnow)))
    except ValueError as exc:
        raise CheckpointCorruptError(f"Invalid session_state.virtual_now: {raw_vnow!r}") from exc

    raw_next_spawn = session_state.get("next_spawn_at")
    restored_next_spawn = (
        _as_utc(datetime.fromisoformat(str(raw_next_spawn))) if raw_next_spawn else None
    )

    # Harvest replay script BEFORE clearing live tables
    harvested_script = (
        _harvest_replay_script(db, session) if replay_recorded_turns else None
    )

    # Execute full transactional restore
    session.status = "paused"
    clear_mutable_sandbox_tables(db, tenant_id)
    db.flush()
    # Evict stale pre-rewind ORM instances from the SQLAlchemy identity map
    db.expire_all()
    session = (
        db.query(SimulationSession).filter(SimulationSession.tenant_id == tenant_id).first()
    )
    cp = (
        db.query(SimulationCheckpoint)
        .filter(
            SimulationCheckpoint.id == checkpoint_id,
            SimulationCheckpoint.tenant_id == tenant_id,
        )
        .first()
    )

    for model in RESTORE_ORDER:
        table_name = model.__table__.name
        rows = deserialized_tables.get(table_name) or []
        if not rows:
            continue

        if model is SmsMessage:
            # 2-pass insert for self-referential parent_message_id FK
            parent_links: Dict[int, int] = {}
            pass1_rows: List[Dict[str, Any]] = []
            for row in rows:
                row_copy = dict(row)
                parent_id = row_copy.get("parent_message_id")
                if parent_id is not None:
                    parent_links[int(row_copy["id"])] = int(parent_id)
                    row_copy["parent_message_id"] = None
                pass1_rows.append(row_copy)
            db.execute(model.__table__.insert(), pass1_rows)
            db.flush()
            for msg_id, parent_id in parent_links.items():
                db.query(SmsMessage).filter(SmsMessage.id == msg_id).update(
                    {SmsMessage.parent_message_id: parent_id},
                    synchronize_session=False,
                )
            if parent_links:
                db.flush()
        else:
            db.execute(model.__table__.insert(), rows)
            db.flush()

    _sync_postgres_sequences(db)

    # Restore ALL snapshotted session_state fields while forcing paused.
    # Preserve live closed-loop control columns (not in snapshot) and only clear
    # tick lease when caller is not holding an active lease (check_lease=True).
    session.status = "paused"
    if check_lease:
        session.tick_locked_until = None
        session.tick_lease_token = None
    session.virtual_now = restored_vnow
    session.next_spawn_at = restored_next_spawn
    if "speed_multiplier" in session_state and session_state["speed_multiplier"] is not None:
        session.speed_multiplier = float(session_state["speed_multiplier"])
    if (
        "spawn_interval_sim_minutes" in session_state
        and session_state["spawn_interval_sim_minutes"] is not None
    ):
        session.spawn_interval_sim_minutes = int(session_state["spawn_interval_sim_minutes"])
    if (
        "max_concurrent_clients" in session_state
        and session_state["max_concurrent_clients"] is not None
    ):
        session.max_concurrent_clients = int(session_state["max_concurrent_clients"])
    if isinstance(session_state.get("behavior_weights_json"), dict):
        session.behavior_weights_json = dict(session_state["behavior_weights_json"])
    session.total_ticks = int(session_state.get("total_ticks", 0) or 0)
    session.total_clients_spawned = int(session_state.get("total_clients_spawned", 0) or 0)
    session.total_bookings_created = int(session_state.get("total_bookings_created", 0) or 0)
    session.total_arrivals_completed = int(session_state.get("total_arrivals_completed", 0) or 0)
    session.total_errors = int(session_state.get("total_errors", 0) or 0)
    session.run_epoch = int(session_state.get("run_epoch", session.run_epoch or 1) or 1)
    session.seed_value = session_state.get("seed_value")
    session.last_error = session_state.get("last_error")
    if (
        "simulate_provider_actions" in session_state
        and session_state["simulate_provider_actions"] is not None
    ):
        session.simulate_provider_actions = bool(session_state["simulate_provider_actions"])
    session.last_checkpoint_virtual_at = _as_utc(cp.virtual_now)
    session.replay_recorded_turns = bool(replay_recorded_turns)
    session.replay_script_json = harvested_script if replay_recorded_turns else None

    FakeTransportAdapter.sent_messages.clear()

    record_simulation_event(
        db,
        session,
        category="clock",
        summary=f"Rewound to checkpoint #{cp.id} ({cp.label})",
        details={
            "checkpoint_id": cp.id,
            "label": cp.label,
            "replay_recorded_turns": bool(replay_recorded_turns),
            "replayed_phones_count": len(harvested_script) if harvested_script else 0,
        },
        virtual_at=restored_vnow,
    )

    if commit:
        db.commit()
        db.refresh(session)
        db.refresh(cp)
    else:
        db.flush()

    set_cached_sandbox_clock(tenant_id, restored_vnow)
    logger.info(
        "Rewound sandbox tenant_id=%s to checkpoint id=%s virtual_now=%s replay=%s",
        tenant_id,
        cp.id,
        restored_vnow.isoformat(),
        bool(replay_recorded_turns),
    )
    return session, cp


def list_checkpoints(db: Session, tenant_id: int) -> List[SimulationCheckpoint]:
    """Return all checkpoints for ``tenant_id`` ordered newest first (``id DESC``)."""
    return (
        db.query(SimulationCheckpoint)
        .filter(SimulationCheckpoint.tenant_id == tenant_id)
        .order_by(SimulationCheckpoint.id.desc())
        .all()
    )


def delete_checkpoint(db: Session, tenant_id: int, checkpoint_id: int) -> None:
    """Delete a single checkpoint belonging to a sandbox tenant."""
    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        raise ValueError(f"Tenant {tenant_id} not found.")
    if not tenant.is_sandbox:
        raise PermissionError(
            f"Refusing to delete checkpoint on non-sandbox tenant '{tenant.subdomain}' (id={tenant.id})."
        )

    cp = (
        db.query(SimulationCheckpoint)
        .filter(
            SimulationCheckpoint.id == checkpoint_id,
            SimulationCheckpoint.tenant_id == tenant_id,
        )
        .first()
    )
    if cp is None:
        raise CheckpointNotFoundError(
            f"Checkpoint {checkpoint_id} not found for sandbox tenant {tenant_id}."
        )
    db.delete(cp)
    db.commit()
