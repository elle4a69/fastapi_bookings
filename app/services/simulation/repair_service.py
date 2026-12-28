"""Autonomous Closed-Loop Repair Service for the Lifecycle Simulation Harness.

Manages hard time/cycle limits, error fingerprinting & deduplication, pre-error
checkpoint + incident creation, atomic watcher claim leases, heartbeat lease
extension, and fail-closed transactional rewind-and-resume after verified fixes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import re
import secrets
import traceback
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from ...models.simulation import (
    SimulationEvent,
    SimulationRepairIncident,
    SimulationSession,
)
from ...models.tenant import Tenant

logger = logging.getLogger(__name__)

WATCHER_ONLINE_WINDOW_SECONDS = 60.0
DUPLICATE_FAILED_COOLDOWN_MINUTES = 10
DEFAULT_INCIDENT_LEASE_MINUTES = 20
VALID_INCIDENT_STATUSES = frozenset({"pending", "in_progress", "fixed", "failed", "skipped"})
TERMINAL_INCIDENT_STATUSES = frozenset({"fixed", "failed", "skipped"})
UPSTREAM_QUOTA_EXHAUSTED_MARKERS = (
    "insufficient_quota",
    "you have no credits remaining",
    "exceeded your current quota",
    "billing_hard_limit_reached",
    "credit balance is too low",
    "upstream_quota_exhausted",
)


def is_upstream_quota_exhausted_error(
    exc: Exception,
    extra_details: Optional[Dict[str, Any]] = None,
) -> bool:
    """Return True when ``exc`` (or its cause chain / details) indicates hard LLM billing/credit exhaustion.

    Deliberately excludes transient TPM/RPM rate-limit errors so only hard credit
    or quota exhaustion pauses closed-loop without consuming a repair cycle.
    """
    candidates: List[str] = []
    seen: set[int] = set()
    cur: Optional[BaseException] = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        candidates.append(str(cur or "").lower())
        cur = cur.__cause__ or cur.__context__
    if extra_details:
        try:
            candidates.append(json.dumps(extra_details, default=str).lower())
        except Exception:
            candidates.append(str(extra_details).lower())
    blob = "\n".join(candidates)
    return any(marker in blob for marker in UPSTREAM_QUOTA_EXHAUSTED_MARKERS)

_RE_ISO_TS = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_RE_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_RE_HEX = re.compile(r"0x[0-9a-fA-F]+")
_RE_NUM = re.compile(r"\b\d+\b")
_RE_WS = re.compile(r"\s+")


class RepairNotFoundError(LookupError):
    """Raised when a repair incident does not exist for the target sandbox tenant."""


class RepairConflictError(RuntimeError):
    """Raised when incident state, claim token, or tick lease prevents an action."""


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_error_fingerprint(stage: str, exc: Exception) -> str:
    """Compute a stable 32-char SHA-256 fingerprint normalizing volatile IDs/timestamps."""
    raw_msg = str(exc or "")
    norm = _RE_ISO_TS.sub("<TS>", raw_msg)
    norm = _RE_UUID.sub("<UUID>", norm)
    norm = _RE_HEX.sub("<HEX>", norm)
    norm = _RE_NUM.sub("<N>", norm)
    norm = _RE_WS.sub(" ", norm).strip()[:300]
    material = f"{stage.strip().lower()}|{type(exc).__name__}|{norm}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def extract_safe_error_details(
    stage: str,
    exc: Exception,
    *,
    actor_id: Optional[int] = None,
    extra_details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a bounded, secret-free error details dict for the repair watcher."""
    tb_lines: List[str] = []
    tb = exc.__traceback__
    if tb is not None:
        frames = traceback.extract_tb(tb)[-15:]
        for frame in frames:
            filename = frame.filename.replace("\\", "/")
            for marker in ("/app/", "/tests/", "/scripts/"):
                idx = filename.rfind(marker)
                if idx != -1:
                    filename = filename[idx + 1 :]
                    break
            tb_lines.append(f"{filename}:{frame.lineno} in {frame.name}")

    details: Dict[str, Any] = {
        "stage": stage,
        "error_type": type(exc).__name__,
        "message": str(exc)[:500],
        "actor_id": actor_id,
        "traceback_frames": tb_lines,
    }
    if isinstance(extra_details, dict):
        for key, value in extra_details.items():
            if key not in details:
                details[key] = value
    return details


def compute_closed_loop_status(
    db: Session,
    session: SimulationSession,
    *,
    now_wall: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compute all closed-loop control, timer, heartbeat, and incident count fields."""
    ref = _as_utc(now_wall or datetime.now(timezone.utc))
    enabled = bool(getattr(session, "autonomous_closed_loop", False))
    max_minutes = int(getattr(session, "closed_loop_max_minutes", 60) or 60)
    max_cycles = int(getattr(session, "closed_loop_max_cycles", 5) or 5)
    started_at = (
        _as_utc(session.closed_loop_started_at)
        if getattr(session, "closed_loop_started_at", None) is not None
        else None
    )
    cycles_used = int(getattr(session, "closed_loop_cycles_used", 0) or 0)
    stop_reason = getattr(session, "closed_loop_stop_reason", None)
    last_hb = (
        _as_utc(session.last_watcher_heartbeat_at)
        if getattr(session, "last_watcher_heartbeat_at", None) is not None
        else None
    )

    expires_at: Optional[datetime] = None
    remaining_seconds: Optional[int] = None
    if enabled and started_at is not None:
        expires_at = started_at + timedelta(minutes=max_minutes)
        remaining_seconds = max(0, int((expires_at - ref).total_seconds()))

    watcher_online = bool(
        last_hb is not None
        and (ref - last_hb).total_seconds() <= WATCHER_ONLINE_WINDOW_SECONDS
    )

    pending_count = (
        db.query(SimulationRepairIncident)
        .filter(
            SimulationRepairIncident.session_id == session.id,
            SimulationRepairIncident.status.in_(["pending", "in_progress"]),
        )
        .count()
    )
    fixed_count = (
        db.query(SimulationRepairIncident)
        .filter(
            SimulationRepairIncident.session_id == session.id,
            SimulationRepairIncident.status == "fixed",
        )
        .count()
    )

    return {
        "autonomous_closed_loop": enabled,
        "closed_loop_max_minutes": max_minutes,
        "closed_loop_max_cycles": max_cycles,
        "closed_loop_started_at": started_at,
        "closed_loop_cycles_used": cycles_used,
        "closed_loop_stop_reason": stop_reason,
        "closed_loop_expires_at": expires_at,
        "closed_loop_remaining_seconds": remaining_seconds,
        "last_watcher_heartbeat_at": last_hb,
        "watcher_online": watcher_online,
        "pending_incidents_count": pending_count,
        "fixed_incidents_count": fixed_count,
    }


def enforce_closed_loop_limits(
    db: Session,
    session: SimulationSession,
    *,
    now_wall: Optional[datetime] = None,
    commit: bool = True,
) -> Optional[str]:
    """Enforce hard wall-clock and cycle limits on an active closed-loop session.

    Returns the stop reason string (``time_limit_reached`` or ``cycle_limit_reached``)
    if a limit was hit (pausing the session and disabling closed-loop), or ``None``
    if within budget or closed-loop is disabled.
    """
    if not bool(getattr(session, "autonomous_closed_loop", False)):
        return None

    from .lifecycle_runner import record_simulation_event

    ref = _as_utc(now_wall or datetime.now(timezone.utc))
    max_minutes = int(getattr(session, "closed_loop_max_minutes", 60) or 60)
    max_cycles = int(getattr(session, "closed_loop_max_cycles", 5) or 5)
    cycles_used = int(getattr(session, "closed_loop_cycles_used", 0) or 0)
    started_at = getattr(session, "closed_loop_started_at", None)

    if started_at is not None and (ref - _as_utc(started_at)) >= timedelta(minutes=max_minutes):
        session.status = "paused"
        session.autonomous_closed_loop = False
        session.closed_loop_stop_reason = "time_limit_reached"
        record_simulation_event(
            db,
            session,
            level="warn",
            category="clock",
            summary=(
                f"Autonomous closed-loop stopped: time limit reached "
                f"({max_minutes}m wall-clock cap)"
            ),
            details={"reason": "time_limit_reached", "max_minutes": max_minutes},
        )
        if commit:
            db.commit()
        return "time_limit_reached"

    if cycles_used >= max_cycles:
        session.status = "paused"
        session.autonomous_closed_loop = False
        session.closed_loop_stop_reason = "cycle_limit_reached"
        record_simulation_event(
            db,
            session,
            level="warn",
            category="clock",
            summary=(
                f"Autonomous closed-loop stopped: cycle limit reached "
                f"({cycles_used}/{max_cycles} repair cycles)"
            ),
            details={
                "reason": "cycle_limit_reached",
                "cycles_used": cycles_used,
                "max_cycles": max_cycles,
            },
        )
        if commit:
            db.commit()
        return "cycle_limit_reached"

    return None


def handle_closed_loop_tick_error(
    db: Session,
    session: SimulationSession,
    *,
    stage_name: str,
    exc: Exception,
    record_error_fn: Callable[..., SimulationEvent],
    actor_id: Optional[int] = None,
    now_wall: Optional[datetime] = None,
    extra_details: Optional[Dict[str, Any]] = None,
    extra_summary: Optional[str] = None,
) -> Optional[SimulationRepairIncident]:
    """Handle a tick stage error when ``session.autonomous_closed_loop`` is True.

    Caller MUST have already called ``db.rollback()`` so DB state is cleanly pre-failure.
    Ordering (Mandatory Audit Correction #4):
      1. Enforce hard time & cycle limits.
      2. Deduplicate active/recent-failed identical fingerprints.
      3. Capture ``kind="pre_error"`` checkpoint BEFORE ``record_error_fn()`` so the
         snapshot is cleanly pre-failure.
      4. Call ``record_error_fn()`` + ``db.flush()`` to obtain ``trigger_event.id``.
      5. Insert ``SimulationRepairIncident``, pause session, increment
         ``closed_loop_cycles_used``, and commit once.
    """
    from .checkpoint_service import create_checkpoint
    from .lifecycle_runner import record_simulation_event

    ref = _as_utc(now_wall or datetime.now(timezone.utc))

    # 1. Enforce limits before creating any new incident
    stop_reason = enforce_closed_loop_limits(db, session, now_wall=ref, commit=False)
    if stop_reason is not None:
        record_error_fn(db, session, stage_name=stage_name, exc=exc, actor_id=actor_id)
        db.commit()
        return None

    # 1b. Hard upstream billing/quota exhaustion pauses closed-loop cleanly without
    #     consuming a repair cycle or opening a Codex repair incident.
    if is_upstream_quota_exhausted_error(exc, extra_details=extra_details):
        record_error_fn(db, session, stage_name=stage_name, exc=exc, actor_id=actor_id)
        session.status = "paused"
        session.autonomous_closed_loop = False
        session.closed_loop_stop_reason = "upstream_quota_exhausted"
        record_simulation_event(
            db,
            session,
            level="warn",
            category="clock",
            summary=(
                "Autonomous closed-loop paused: upstream LLM quota exhausted "
                "(no repair cycle consumed)"
            ),
            details={"reason": "upstream_quota_exhausted", "stage": stage_name},
        )
        db.commit()
        return None

    fingerprint = compute_error_fingerprint(stage_name, exc)

    # 2. Deduplication / cooldown check:
    #    - Always deduplicate active (pending / in_progress) incidents.
    #    - For terminal incidents (failed / fixed / skipped), only deduplicate within
    #      the cooldown window AND created on/after session.closed_loop_started_at so
    #      a fresh closed-loop run is never blocked by an old terminal incident.
    cooldown_cutoff = ref - timedelta(minutes=DUPLICATE_FAILED_COOLDOWN_MINUTES)
    terminal_cutoff = cooldown_cutoff
    if getattr(session, "closed_loop_started_at", None) is not None:
        started_at = _as_utc(session.closed_loop_started_at)
        if started_at > terminal_cutoff:
            terminal_cutoff = started_at

    existing = (
        db.query(SimulationRepairIncident)
        .filter(
            SimulationRepairIncident.tenant_id == session.tenant_id,
            SimulationRepairIncident.error_fingerprint == fingerprint,
            or_(
                SimulationRepairIncident.status.in_(["pending", "in_progress"]),
                and_(
                    SimulationRepairIncident.status.in_(sorted(TERMINAL_INCIDENT_STATUSES)),
                    SimulationRepairIncident.created_at >= terminal_cutoff,
                ),
            ),
        )
        .order_by(SimulationRepairIncident.id.desc())
        .first()
    )
    if existing is not None:
        record_error_fn(db, session, stage_name=stage_name, exc=exc, actor_id=actor_id)
        session.status = "paused"
        record_simulation_event(
            db,
            session,
            level="warn",
            category="clock",
            summary=(
                f"Closed-loop deduplicated repeat error in {stage_name} "
                f"(existing incident #{existing.id}); session paused"
            ),
            details={
                "existing_incident_id": existing.id,
                "existing_status": existing.status,
                "error_fingerprint": fingerprint,
                "stage": stage_name,
            },
        )
        db.commit()
        return None

    # 3. Capture pre_error checkpoint BEFORE recording the error event
    vnow = _as_utc(session.virtual_now)
    cp = create_checkpoint(
        db,
        session.tenant_id,
        label=f"Pre-Error: {stage_name} @ {vnow.strftime('%H:%M UTC')}",
        kind="pre_error",
        check_lease=False,
        commit=False,
    )

    # 4. Record the error event and flush to get trigger_event.id
    trigger_event = record_error_fn(
        db,
        session,
        stage_name=stage_name,
        exc=exc,
        actor_id=actor_id,
    )
    db.flush()

    # 5. Insert incident, pause session, increment cycle counter, commit once
    next_cycle = int(session.closed_loop_cycles_used or 0) + 1
    session.closed_loop_cycles_used = next_cycle
    session.status = "paused"

    base_summary = f"{stage_name}: {type(exc).__name__}: {exc}"
    if extra_summary and str(extra_summary).strip():
        err_summary = f"{base_summary} | {str(extra_summary).strip()}"[:500]
    else:
        err_summary = base_summary[:500]
    incident = SimulationRepairIncident(
        tenant_id=session.tenant_id,
        session_id=session.id,
        checkpoint_id=cp.id,
        trigger_event_id=trigger_event.id,
        error_fingerprint=fingerprint,
        stage=stage_name[:64],
        error_type=type(exc).__name__[:120],
        error_summary=err_summary,
        error_details_json=extract_safe_error_details(
            stage_name,
            exc,
            actor_id=actor_id,
            extra_details=extra_details,
        ),
        cycle_number=next_cycle,
        status="pending",
        detected_at=ref,
        created_at=ref,
        updated_at=ref,
    )
    db.add(incident)
    db.commit()
    db.refresh(incident)

    logger.info(
        "Opened closed-loop repair incident id=%s tenant_id=%s stage=%s checkpoint_id=%s cycle=%s",
        incident.id,
        session.tenant_id,
        stage_name,
        cp.id,
        next_cycle,
    )
    return incident


def list_repair_incidents(
    db: Session,
    tenant_id: int,
    *,
    limit: int = 100,
) -> Tuple[List[SimulationRepairIncident], int]:
    """Return newest-first repair incidents and total count for ``tenant_id``."""
    base_q = db.query(SimulationRepairIncident).filter(
        SimulationRepairIncident.tenant_id == tenant_id
    )
    total = base_q.count()
    items = (
        base_q.order_by(SimulationRepairIncident.id.desc())
        .limit(max(1, min(int(limit), 200)))
        .all()
    )
    return items, total


def record_watcher_heartbeat(
    db: Session,
    session: SimulationSession,
    *,
    watcher_id: Optional[str] = None,
    active_incident_id: Optional[int] = None,
    claim_token: Optional[str] = None,
    lease_minutes: int = DEFAULT_INCIDENT_LEASE_MINUTES,
    now_wall: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Record a watcher heartbeat and optionally extend an active incident lease."""
    ref = _as_utc(now_wall or datetime.now(timezone.utc))
    session.last_watcher_heartbeat_at = ref

    lease_extended = False
    if active_incident_id is not None and claim_token:
        updated = (
            db.query(SimulationRepairIncident)
            .filter(
                SimulationRepairIncident.id == active_incident_id,
                SimulationRepairIncident.tenant_id == session.tenant_id,
                SimulationRepairIncident.status == "in_progress",
                SimulationRepairIncident.claim_token == claim_token,
            )
            .update(
                {
                    SimulationRepairIncident.lease_expires_at: ref
                    + timedelta(minutes=max(5, int(lease_minutes))),
                    SimulationRepairIncident.updated_at: ref,
                },
                synchronize_session=False,
            )
        )
        lease_extended = updated == 1

    db.commit()
    db.refresh(session)

    pending_count = (
        db.query(SimulationRepairIncident)
        .filter(
            SimulationRepairIncident.session_id == session.id,
            SimulationRepairIncident.status.in_(["pending", "in_progress"]),
        )
        .count()
    )
    fixed_count = (
        db.query(SimulationRepairIncident)
        .filter(
            SimulationRepairIncident.session_id == session.id,
            SimulationRepairIncident.status == "fixed",
        )
        .count()
    )

    return {
        "ok": True,
        "server_time": ref,
        "session_status": session.status,
        "autonomous_closed_loop": bool(session.autonomous_closed_loop),
        "pending_incidents_count": pending_count,
        "fixed_incidents_count": fixed_count,
        "lease_extended": lease_extended,
    }


def claim_next_pending_incident(
    db: Session,
    tenant_id: int,
    *,
    watcher_id: str,
    lease_minutes: int = DEFAULT_INCIDENT_LEASE_MINUTES,
    now_wall: Optional[datetime] = None,
) -> Optional[SimulationRepairIncident]:
    """Atomically claim the oldest pending (or lease-expired in_progress) incident.

    Uses a conditional UPDATE checking ``rowcount == 1`` so concurrent watchers
    never double-claim the same incident.
    """
    ref = _as_utc(now_wall or datetime.now(timezone.utc))
    lease_until = ref + timedelta(minutes=max(5, int(lease_minutes)))
    clean_watcher_id = watcher_id.strip()[:64]

    for _ in range(3):
        candidate = (
            db.query(SimulationRepairIncident)
            .filter(
                SimulationRepairIncident.tenant_id == tenant_id,
                or_(
                    SimulationRepairIncident.status == "pending",
                    and_(
                        SimulationRepairIncident.status == "in_progress",
                        SimulationRepairIncident.lease_expires_at.isnot(None),
                        SimulationRepairIncident.lease_expires_at <= ref,
                    ),
                ),
            )
            .order_by(SimulationRepairIncident.id.asc())
            .first()
        )
        if candidate is None:
            return None

        claim_token = f"claim_{secrets.token_hex(16)}"
        updated = (
            db.query(SimulationRepairIncident)
            .filter(
                SimulationRepairIncident.id == candidate.id,
                SimulationRepairIncident.tenant_id == tenant_id,
                or_(
                    SimulationRepairIncident.status == "pending",
                    and_(
                        SimulationRepairIncident.status == "in_progress",
                        SimulationRepairIncident.lease_expires_at.isnot(None),
                        SimulationRepairIncident.lease_expires_at <= ref,
                    ),
                ),
            )
            .update(
                {
                    SimulationRepairIncident.status: "in_progress",
                    SimulationRepairIncident.watcher_id: clean_watcher_id,
                    SimulationRepairIncident.claim_token: claim_token,
                    SimulationRepairIncident.claimed_at: ref,
                    SimulationRepairIncident.lease_expires_at: lease_until,
                    SimulationRepairIncident.updated_at: ref,
                },
                synchronize_session=False,
            )
        )
        db.commit()
        if updated == 1:
            db.expire_all()
            return (
                db.query(SimulationRepairIncident)
                .filter(SimulationRepairIncident.id == candidate.id)
                .first()
            )
        # Contention: another watcher claimed candidate; retry for next pending row
        db.expire_all()

    return None


def update_repair_incident(
    db: Session,
    tenant_id: int,
    incident_id: int,
    *,
    is_watcher: bool,
    claim_token: Optional[str] = None,
    status: Optional[str] = None,
    root_cause_summary: Optional[str] = None,
    fix_summary: Optional[str] = None,
    commit_hash: Optional[str] = None,
    changed_files: Optional[List[str]] = None,
    test_summary: Optional[str] = None,
    test_verdict: Optional[str] = None,
    audit_verdict: Optional[str] = None,
    verification_status: Optional[str] = None,
    failure_reason: Optional[str] = None,
    now_wall: Optional[datetime] = None,
) -> SimulationRepairIncident:
    """Update a repair incident with claim-token enforcement and fail-closed guards."""
    ref = _as_utc(now_wall or datetime.now(timezone.utc))
    incident = (
        db.query(SimulationRepairIncident)
        .filter(
            SimulationRepairIncident.id == incident_id,
            SimulationRepairIncident.tenant_id == tenant_id,
        )
        .first()
    )
    if incident is None:
        raise RepairNotFoundError(
            f"Repair incident {incident_id} not found for sandbox tenant {tenant_id}."
        )

    if is_watcher:
        expected_token = incident.claim_token or ""
        if (
            not expected_token
            or not claim_token
            or not hmac.compare_digest(claim_token, expected_token)
        ):
            raise RepairConflictError(
                "Watcher claim_token is missing or does not match the active incident lease."
            )
        if incident.status != "in_progress":
            raise RepairConflictError(
                f"Watcher cannot update incident #{incident.id} in status '{incident.status}'."
            )

    if status is not None:
        if status not in VALID_INCIDENT_STATUSES:
            raise ValueError(f"Invalid incident status '{status}'.")
        if incident.status == "fixed" and status != "fixed":
            raise RepairConflictError("Cannot transition a fixed incident to another status.")
        incident.status = status

    if root_cause_summary is not None:
        incident.root_cause_summary = root_cause_summary
    if fix_summary is not None:
        incident.fix_summary = fix_summary
    if commit_hash is not None:
        incident.commit_hash = commit_hash[:64]
    if changed_files is not None:
        incident.changed_files_json = [str(f) for f in changed_files]
    if test_summary is not None:
        incident.test_summary = test_summary
    if test_verdict is not None:
        incident.test_verdict = test_verdict[:32]
    if audit_verdict is not None:
        incident.audit_verdict = audit_verdict[:32]
    if verification_status is not None:
        incident.verification_status = verification_status[:32]
    if failure_reason is not None:
        incident.failure_reason = failure_reason

    if incident.status in TERMINAL_INCIDENT_STATUSES:
        incident.completed_at = incident.completed_at or ref
        incident.lease_expires_at = None

    if incident.status == "failed":
        session = (
            db.query(SimulationSession)
            .filter(SimulationSession.id == incident.session_id)
            .first()
        )
        if session is not None:
            session.status = "paused"
            session.closed_loop_stop_reason = "incident_failed"

    incident.updated_at = ref
    db.commit()
    db.refresh(incident)
    return incident


def rewind_and_resume_after_fix(
    db: Session,
    tenant_id: int,
    incident_id: int,
    *,
    now_wall: Optional[datetime] = None,
) -> SimulationSession:
    """Rewind to the incident's pre_error checkpoint with replay and resume if within limits.

    Fail-closed guards:
    - Requires ``tenant.is_sandbox is True``.
    - Requires ``incident.status == "fixed"``, ``incident.verification_status == "verified"``,
      and ``incident.checkpoint_id is not None``.
    - Acquires and releases ``acquire_simulation_lease()`` around rewind+resume,
      verifying ``session.status != "running"`` under the lease.
    """
    from .checkpoint_service import rewind_to_checkpoint
    from .lifecycle_runner import (
        acquire_simulation_lease,
        record_simulation_event,
        release_simulation_lease,
    )

    tenant = db.query(Tenant).filter(Tenant.id == tenant_id).first()
    if tenant is None:
        raise ValueError(f"Tenant {tenant_id} not found.")
    if not tenant.is_sandbox:
        raise PermissionError(
            f"Refusing to rewind-and-resume on non-sandbox tenant '{tenant.subdomain}'."
        )

    incident = (
        db.query(SimulationRepairIncident)
        .filter(
            SimulationRepairIncident.id == incident_id,
            SimulationRepairIncident.tenant_id == tenant_id,
        )
        .first()
    )
    if incident is None:
        raise RepairNotFoundError(
            f"Repair incident {incident_id} not found for sandbox tenant {tenant_id}."
        )

    if incident.status != "fixed" or incident.verification_status != "verified":
        raise RepairConflictError(
            f"Incident #{incident.id} is not fixed and verified "
            f"(status={incident.status!r}, verification_status={incident.verification_status!r})."
        )
    if incident.checkpoint_id is None:
        raise RepairConflictError(
            f"Incident #{incident.id} has no pre_error checkpoint_id to rewind to."
        )

    session = (
        db.query(SimulationSession)
        .filter(SimulationSession.tenant_id == tenant_id)
        .first()
    )
    if session is None:
        raise ValueError(f"SimulationSession for tenant_id={tenant_id} not found.")

    lease_token = acquire_simulation_lease(db, session.id)
    if lease_token is None:
        raise RepairConflictError(
            "Simulation tick lease is currently active; cannot rewind-and-resume."
        )

    try:
        db.expire_all()
        session = (
            db.query(SimulationSession)
            .filter(SimulationSession.tenant_id == tenant_id)
            .first()
        )
        if session is None:
            raise ValueError(f"SimulationSession for tenant_id={tenant_id} not found.")
        if session.status == "running":
            raise RepairConflictError(
                "Simulation session is already running; cannot rewind-and-resume."
            )

        session, _ = rewind_to_checkpoint(
            db,
            tenant_id,
            incident.checkpoint_id,
            replay_recorded_turns=True,
            check_lease=False,
            commit=False,
        )

        ref = _as_utc(now_wall or datetime.now(timezone.utc))
        stop_reason = enforce_closed_loop_limits(db, session, now_wall=ref, commit=False)
        if stop_reason is None:
            session.status = "running"
            session.last_tick_at = ref
            record_simulation_event(
                db,
                session,
                category="clock",
                summary=f"Closed-loop resumed after verified repair incident #{incident.id}",
                details={
                    "incident_id": incident.id,
                    "checkpoint_id": incident.checkpoint_id,
                    "commit_hash": incident.commit_hash,
                },
            )
        db.commit()
        db.refresh(session)
        return session
    finally:
        release_simulation_lease(db, session.id, lease_token)
