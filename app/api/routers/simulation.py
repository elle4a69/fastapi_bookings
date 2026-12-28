"""Admin API router for the Lifecycle Simulation Harness."""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
import inspect
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response, status
from sqlalchemy.orm import Session

from ...api.deps import get_current_admin, get_current_tenant, get_current_user
from ...core.clock import set_cached_sandbox_clock
from ...core.config import settings
from ...db.database import get_db
from ...models.simulation import (
    DEFAULT_BEHAVIOR_WEIGHTS,
    SimulationActor,
    SimulationEvent,
    SimulationRepairIncident,
    SimulationSession,
)
from ...models.tenant import Tenant
from ...models.user import User
from ...schemas.simulation import (
    BehaviorWeightsPatch,
    BehaviorWeightsSchema,
    SimulationActorResponse,
    SimulationCheckpointCreateRequest,
    SimulationCheckpointListResponse,
    SimulationCheckpointResponse,
    SimulationConfigPatchRequest,
    SimulationEventResponse,
    SimulationIncidentClaimRequest,
    SimulationIncidentClaimResponse,
    SimulationIncidentPatchRequest,
    SimulationRepairIncidentListResponse,
    SimulationRepairIncidentResponse,
    SimulationResetRequest,
    SimulationRewindAndResumeRequest,
    SimulationRewindRequest,
    SimulationSessionResponse,
    SimulationStartRequest,
    SimulationStateResponse,
    SimulationStepRequest,
    SimulationWatcherHeartbeatRequest,
    SimulationWatcherHeartbeatResponse,
)
from ...services.simulation.checkpoint_service import (
    CheckpointConflictError,
    CheckpointCorruptError,
    CheckpointNotFoundError,
    CheckpointSizeExceededError,
    create_checkpoint,
    delete_checkpoint,
    list_checkpoints,
    rewind_to_checkpoint,
)
from ...services.simulation.lifecycle_runner import (
    SimulationLeaseConflictError,
    is_tick_lease_active,
    record_simulation_event,
    step_simulation,
)
from ...services.simulation.repair_service import (
    RepairConflictError,
    RepairNotFoundError,
    claim_next_pending_incident,
    compute_closed_loop_status,
    list_repair_incidents,
    record_watcher_heartbeat,
    rewind_and_resume_after_fix,
    update_repair_incident,
)
from ...services.simulation.sandbox_cloner import compute_next_business_day_0900_utc
from ...services.simulation.sandbox_reset import (
    SandboxResetConflictError,
    reset_sandbox_tenant,
)

router = APIRouter(prefix="/api/admin/simulation", tags=["Simulation Harness"])


def _require_sandbox_tenant(tenant: Tenant) -> None:
    if not getattr(tenant, "is_sandbox", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Simulation Harness mutations are only permitted on sandbox tenants.",
        )


async def get_simulation_admin_or_watcher(
    request: Request,
    x_simulation_watcher_token: Optional[str] = Header(
        default=None, alias="X-Simulation-Watcher-Token"
    ),
    x_token: Optional[str] = Header(default=None, alias="X-Token"),
    authorization: Optional[str] = Header(default=None, alias="Authorization"),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Authenticate either the sandbox-only local repair watcher or an admin user.

    Deliberately does NOT declare ``Depends(get_current_admin)`` in its signature so
    watcher requests carrying ``X-Simulation-Watcher-Token`` are evaluated without
    requiring a JWT access token.
    """
    if x_simulation_watcher_token is not None:
        expected = (settings.SIMULATION_WATCHER_TOKEN or "").strip()
        if not expected:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Simulation watcher token is not configured.",
            )
        if not x_simulation_watcher_token.strip() or not hmac.compare_digest(
            x_simulation_watcher_token, expected
        ):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid simulation watcher token.",
            )
        if not getattr(tenant, "is_sandbox", False):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Simulation watcher access is restricted to sandbox tenants.",
            )
        return {"mode": "watcher", "user": None}

    override = request.app.dependency_overrides.get(get_current_admin)
    if override is not None:
        resolved = override()
        if inspect.isawaitable(resolved):
            resolved = await resolved
        return {"mode": "admin", "user": resolved}

    user = await get_current_user(
        request=request,
        x_token=x_token,
        authorization=authorization,
        tenant=tenant,
        db=db,
    )
    admin_user = await get_current_admin(current_user=user)
    return {"mode": "admin", "user": admin_user}


def _serialize_incident(incident: SimulationRepairIncident) -> SimulationRepairIncidentResponse:
    raw_files = incident.changed_files_json
    changed_files = [str(f) for f in raw_files] if isinstance(raw_files, list) else []
    return SimulationRepairIncidentResponse(
        id=incident.id,
        status=incident.status,
        stage=incident.stage,
        error_fingerprint=incident.error_fingerprint,
        error_summary=incident.error_summary,
        checkpoint_id=incident.checkpoint_id,
        trigger_event_id=incident.trigger_event_id,
        cycle_number=int(getattr(incident, "cycle_number", 1) or 1),
        watcher_id=incident.watcher_id,
        root_cause_summary=incident.root_cause_summary,
        fix_summary=incident.fix_summary,
        commit_hash=incident.commit_hash,
        changed_files=changed_files,
        test_summary=incident.test_summary,
        audit_verdict=incident.audit_verdict,
        verification_status=incident.verification_status,
        failure_reason=incident.failure_reason,
        created_at=_as_utc(incident.created_at),
        claimed_at=_as_utc(incident.claimed_at) if incident.claimed_at else None,
        completed_at=_as_utc(incident.completed_at) if incident.completed_at else None,
    )


def _as_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _ensure_session(db: Session, tenant: Tenant) -> SimulationSession:
    session = (
        db.query(SimulationSession)
        .filter(SimulationSession.tenant_id == tenant.id)
        .first()
    )
    if session is None:
        vnow = compute_next_business_day_0900_utc(tenant.timezone, db=db, tenant_id=tenant.id)
        session = SimulationSession(
            tenant_id=tenant.id,
            status="stopped",
            virtual_now=vnow,
            speed_multiplier=15.0,
            spawn_interval_sim_minutes=45,
            max_concurrent_clients=8,
            behavior_weights_json=dict(DEFAULT_BEHAVIOR_WEIGHTS),
            next_spawn_at=vnow,
            simulate_provider_actions=True,
        )
        db.add(session)
        db.commit()
        db.refresh(session)
        set_cached_sandbox_clock(tenant.id, vnow)
    return session


def _merge_behavior_weights(
    existing: Optional[dict], patch: BehaviorWeightsPatch
) -> dict[str, int]:
    merged = dict(DEFAULT_BEHAVIOR_WEIGHTS)
    if isinstance(existing, dict):
        for k in merged:
            if k in existing and existing[k] is not None:
                merged[k] = int(existing[k])
    patch_data = patch.model_dump(exclude_none=True)
    for k, v in patch_data.items():
        if k in merged:
            merged[k] = int(v)
    return merged


def _serialize_session(
    session: SimulationSession,
    *,
    closed_loop: Optional[dict[str, Any]] = None,
) -> SimulationSessionResponse:
    raw_weights = dict(DEFAULT_BEHAVIOR_WEIGHTS)
    if isinstance(session.behavior_weights_json, dict):
        for k in raw_weights:
            if k in session.behavior_weights_json and session.behavior_weights_json[k] is not None:
                raw_weights[k] = int(session.behavior_weights_json[k])
    cl = closed_loop or {}
    return SimulationSessionResponse(
        id=session.id,
        tenant_id=session.tenant_id,
        status=session.status,
        virtual_now=_as_utc(session.virtual_now),
        speed_multiplier=float(session.speed_multiplier),
        spawn_interval_sim_minutes=int(session.spawn_interval_sim_minutes),
        max_concurrent_clients=int(session.max_concurrent_clients),
        behavior_weights=BehaviorWeightsSchema(**raw_weights),
        next_spawn_at=_as_utc(session.next_spawn_at) if session.next_spawn_at else None,
        last_tick_at=_as_utc(session.last_tick_at) if session.last_tick_at else None,
        last_error=session.last_error,
        total_ticks=int(session.total_ticks or 0),
        total_clients_spawned=int(session.total_clients_spawned or 0),
        total_bookings_created=int(session.total_bookings_created or 0),
        total_arrivals_completed=int(session.total_arrivals_completed or 0),
        total_errors=int(session.total_errors or 0),
        run_epoch=int(session.run_epoch or 1),
        seed_value=session.seed_value,
        replay_recorded_turns=bool(getattr(session, "replay_recorded_turns", False)),
        auto_checkpoint_interval_sim_minutes=int(
            getattr(session, "auto_checkpoint_interval_sim_minutes", 30)
            if getattr(session, "auto_checkpoint_interval_sim_minutes", None) is not None
            else 30
        ),
        max_checkpoints=int(getattr(session, "max_checkpoints", 20) or 20),
        last_checkpoint_virtual_at=(
            _as_utc(session.last_checkpoint_virtual_at)
            if getattr(session, "last_checkpoint_virtual_at", None)
            else None
        ),
        autonomous_closed_loop=bool(
            cl.get("autonomous_closed_loop", getattr(session, "autonomous_closed_loop", False))
        ),
        closed_loop_max_minutes=int(
            cl.get("closed_loop_max_minutes", getattr(session, "closed_loop_max_minutes", 60) or 60)
        ),
        closed_loop_max_cycles=int(
            cl.get("closed_loop_max_cycles", getattr(session, "closed_loop_max_cycles", 5) or 5)
        ),
        closed_loop_started_at=cl.get("closed_loop_started_at"),
        closed_loop_cycles_used=int(
            cl.get("closed_loop_cycles_used", getattr(session, "closed_loop_cycles_used", 0) or 0)
        ),
        closed_loop_stop_reason=cl.get(
            "closed_loop_stop_reason", getattr(session, "closed_loop_stop_reason", None)
        ),
        closed_loop_expires_at=cl.get("closed_loop_expires_at"),
        closed_loop_remaining_seconds=cl.get("closed_loop_remaining_seconds"),
        last_watcher_heartbeat_at=cl.get("last_watcher_heartbeat_at"),
        watcher_online=bool(cl.get("watcher_online", False)),
        pending_incidents_count=int(cl.get("pending_incidents_count", 0)),
        fixed_incidents_count=int(cl.get("fixed_incidents_count", 0)),
        simulate_provider_actions=(
            bool(session.simulate_provider_actions)
            if getattr(session, "simulate_provider_actions", None) is not None
            else True
        ),
        created_at=_as_utc(session.created_at) if session.created_at else None,
        updated_at=_as_utc(session.updated_at) if session.updated_at else None,
    )


def _build_state_response(
    db: Session,
    tenant: Tenant,
    session: SimulationSession,
    *,
    level: Optional[str] = None,
    category: Optional[str] = None,
    limit: int = 100,
) -> SimulationStateResponse:
    actors = (
        db.query(SimulationActor)
        .filter(SimulationActor.session_id == session.id)
        .order_by(SimulationActor.id.desc())
        .limit(100)
        .all()
    )
    ev_query = db.query(SimulationEvent).filter(SimulationEvent.session_id == session.id)
    if level:
        ev_query = ev_query.filter(SimulationEvent.level == level)
    if category:
        ev_query = ev_query.filter(SimulationEvent.category == category)
    events = ev_query.order_by(SimulationEvent.id.desc()).limit(limit).all()
    cl = compute_closed_loop_status(db, session)

    return SimulationStateResponse(
        is_sandbox=True,
        tenant_timezone=tenant.timezone or "Australia/Sydney",
        session=_serialize_session(session, closed_loop=cl),
        actors=[SimulationActorResponse.model_validate(a) for a in actors],
        events=[SimulationEventResponse.model_validate(e) for e in events],
        simulate_provider_actions=(
            bool(session.simulate_provider_actions)
            if getattr(session, "simulate_provider_actions", None) is not None
            else True
        ),
        **cl,
    )


@router.get("/state", response_model=SimulationStateResponse)
def get_simulation_state(
    level: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationStateResponse:
    """Return sandbox simulation state, or ``{is_sandbox: false}`` on live tenants."""
    if not getattr(tenant, "is_sandbox", False):
        return SimulationStateResponse(
            is_sandbox=False,
            tenant_timezone=tenant.timezone,
            session=None,
            actors=[],
            events=[],
        )
    session = _ensure_session(db, tenant)
    return _build_state_response(db, tenant, session, level=level, category=category, limit=limit)


@router.post("/start", response_model=SimulationStateResponse)
def start_simulation(
    payload: Optional[SimulationStartRequest] = None,
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationStateResponse:
    """Start or resume the continuous sandbox lifecycle simulation."""
    _require_sandbox_tenant(tenant)
    session = _ensure_session(db, tenant)

    if payload is not None:
        if payload.start_time is not None:
            vnow = _as_utc(payload.start_time)
            session.virtual_now = vnow
            session.next_spawn_at = vnow
            set_cached_sandbox_clock(tenant.id, vnow)
        if payload.speed_multiplier is not None:
            session.speed_multiplier = float(payload.speed_multiplier)
        if payload.spawn_interval_sim_minutes is not None:
            session.spawn_interval_sim_minutes = int(payload.spawn_interval_sim_minutes)
        if payload.max_concurrent_clients is not None:
            session.max_concurrent_clients = int(payload.max_concurrent_clients)
        if payload.behavior_weights is not None:
            session.behavior_weights_json = _merge_behavior_weights(
                session.behavior_weights_json, payload.behavior_weights
            )
        if payload.simulate_provider_actions is not None:
            session.simulate_provider_actions = bool(payload.simulate_provider_actions)

    session.status = "running"
    session.last_tick_at = datetime.now(timezone.utc)
    record_simulation_event(
        db,
        session,
        category="clock",
        summary=f"Simulation started (speed={session.speed_multiplier}x)",
    )
    db.commit()
    db.refresh(session)
    return _build_state_response(db, tenant, session)


@router.post("/pause", response_model=SimulationStateResponse)
def pause_simulation(
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationStateResponse:
    """Pause the sandbox simulation clock."""
    _require_sandbox_tenant(tenant)
    session = _ensure_session(db, tenant)
    session.status = "paused"
    record_simulation_event(
        db,
        session,
        category="clock",
        summary="Simulation paused",
    )
    db.commit()
    db.refresh(session)
    return _build_state_response(db, tenant, session)


@router.post("/stop", response_model=SimulationStateResponse)
def stop_simulation(
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationStateResponse:
    """Stop the sandbox simulation clock."""
    _require_sandbox_tenant(tenant)
    session = _ensure_session(db, tenant)
    session.status = "stopped"
    record_simulation_event(
        db,
        session,
        category="clock",
        summary="Simulation stopped",
    )
    db.commit()
    db.refresh(session)
    return _build_state_response(db, tenant, session)


@router.post("/step", response_model=SimulationStateResponse)
async def step_simulation_endpoint(
    payload: SimulationStepRequest,
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationStateResponse:
    """Deterministically step the virtual clock forward in <=5m sub-ticks."""
    _require_sandbox_tenant(tenant)
    session = _ensure_session(db, tenant)
    if session.status == "running":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Pause or stop the simulation before manually stepping the virtual clock.",
        )
    if is_tick_lease_active(session):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A simulation tick is currently in progress.",
        )

    try:
        session = await step_simulation(db, session, payload.minutes)
    except SimulationLeaseConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return _build_state_response(db, tenant, session)


@router.patch("/config", response_model=SimulationStateResponse)
def patch_simulation_config(
    payload: SimulationConfigPatchRequest,
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationStateResponse:
    """Live-update simulation speed, spawn cadence, concurrency cap, or behavior weights."""
    _require_sandbox_tenant(tenant)
    session = _ensure_session(db, tenant)

    if payload.speed_multiplier is not None:
        session.speed_multiplier = float(payload.speed_multiplier)
    if payload.spawn_interval_sim_minutes is not None:
        session.spawn_interval_sim_minutes = int(payload.spawn_interval_sim_minutes)
    if payload.max_concurrent_clients is not None:
        session.max_concurrent_clients = int(payload.max_concurrent_clients)
    if payload.behavior_weights is not None:
        session.behavior_weights_json = _merge_behavior_weights(
            session.behavior_weights_json, payload.behavior_weights
        )
    if payload.replay_recorded_turns is not None:
        session.replay_recorded_turns = bool(payload.replay_recorded_turns)
    if payload.auto_checkpoint_interval_sim_minutes is not None:
        session.auto_checkpoint_interval_sim_minutes = int(
            payload.auto_checkpoint_interval_sim_minutes
        )
    if payload.max_checkpoints is not None:
        session.max_checkpoints = int(payload.max_checkpoints)
    if payload.closed_loop_max_minutes is not None:
        session.closed_loop_max_minutes = int(payload.closed_loop_max_minutes)
    if payload.closed_loop_max_cycles is not None:
        session.closed_loop_max_cycles = int(payload.closed_loop_max_cycles)
    if payload.simulate_provider_actions is not None:
        session.simulate_provider_actions = bool(payload.simulate_provider_actions)
    if payload.autonomous_closed_loop is not None:
        prev_enabled = bool(getattr(session, "autonomous_closed_loop", False))
        new_enabled = bool(payload.autonomous_closed_loop)
        session.autonomous_closed_loop = new_enabled
        if not prev_enabled and new_enabled:
            session.closed_loop_started_at = datetime.now(timezone.utc)
            session.closed_loop_cycles_used = 0
            session.closed_loop_stop_reason = None
        elif prev_enabled and not new_enabled:
            session.closed_loop_stop_reason = "manual_disable"

    record_simulation_event(
        db,
        session,
        category="clock",
        summary="Simulation configuration updated",
        details={
            "speed_multiplier": session.speed_multiplier,
            "spawn_interval_sim_minutes": session.spawn_interval_sim_minutes,
            "max_concurrent_clients": session.max_concurrent_clients,
            "replay_recorded_turns": session.replay_recorded_turns,
            "auto_checkpoint_interval_sim_minutes": session.auto_checkpoint_interval_sim_minutes,
            "max_checkpoints": session.max_checkpoints,
            "autonomous_closed_loop": session.autonomous_closed_loop,
            "closed_loop_max_minutes": session.closed_loop_max_minutes,
            "closed_loop_max_cycles": session.closed_loop_max_cycles,
            "simulate_provider_actions": session.simulate_provider_actions,
        },
    )
    db.commit()
    db.refresh(session)
    return _build_state_response(db, tenant, session)


@router.get("/checkpoints", response_model=SimulationCheckpointListResponse)
def list_simulation_checkpoints_endpoint(
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationCheckpointListResponse:
    """List checkpoint metadata (without snapshot_json); returns [] on live tenants."""
    if not getattr(tenant, "is_sandbox", False):
        return SimulationCheckpointListResponse(checkpoints=[])
    _ensure_session(db, tenant)
    items = list_checkpoints(db, tenant.id)
    return SimulationCheckpointListResponse(
        checkpoints=[SimulationCheckpointResponse.model_validate(cp) for cp in items]
    )


@router.post(
    "/checkpoints",
    response_model=SimulationCheckpointResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_simulation_checkpoint_endpoint(
    payload: Optional[SimulationCheckpointCreateRequest] = None,
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationCheckpointResponse:
    """Create a manual point-in-time checkpoint on a sandbox tenant."""
    _require_sandbox_tenant(tenant)
    _ensure_session(db, tenant)
    try:
        cp = create_checkpoint(
            db,
            tenant.id,
            label=payload.label if payload else None,
            kind="manual",
            check_lease=True,
        )
    except CheckpointConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except CheckpointSizeExceededError as exc:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE, detail=str(exc)
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return SimulationCheckpointResponse.model_validate(cp)


@router.post("/checkpoints/{checkpoint_id}/rewind", response_model=SimulationStateResponse)
def rewind_simulation_checkpoint_endpoint(
    checkpoint_id: int,
    payload: Optional[SimulationRewindRequest] = None,
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationStateResponse:
    """Transactionally rewind sandbox mutable state to a saved checkpoint."""
    _require_sandbox_tenant(tenant)
    _ensure_session(db, tenant)
    try:
        session, _ = rewind_to_checkpoint(
            db,
            tenant.id,
            checkpoint_id,
            replay_recorded_turns=bool(payload.replay_recorded_turns) if payload else False,
        )
    except CheckpointNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CheckpointConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except CheckpointCorruptError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return _build_state_response(db, tenant, session)


@router.delete("/checkpoints/{checkpoint_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_simulation_checkpoint_endpoint(
    checkpoint_id: int,
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> None:
    """Delete a saved checkpoint from the sandbox tenant."""
    _require_sandbox_tenant(tenant)
    try:
        delete_checkpoint(db, tenant.id, checkpoint_id)
    except CheckpointNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.post("/reset", response_model=SimulationStateResponse)
def reset_simulation_endpoint(
    payload: Optional[SimulationResetRequest] = None,
    current_user: User = Depends(get_current_admin),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationStateResponse:
    """Reset all mutable lifecycle records on the sandbox tenant to a clean morning."""
    _require_sandbox_tenant(tenant)
    session = _ensure_session(db, tenant)
    if is_tick_lease_active(session):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Cannot reset sandbox while a simulation tick is actively running.",
        )
    try:
        session = reset_sandbox_tenant(
            db,
            tenant.id,
            start_time=payload.start_time if payload else None,
        )
    except SandboxResetConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    return _build_state_response(db, tenant, session)


@router.post("/watcher/heartbeat", response_model=SimulationWatcherHeartbeatResponse)
def watcher_heartbeat_endpoint(
    payload: Optional[SimulationWatcherHeartbeatRequest] = None,
    auth: dict[str, Any] = Depends(get_simulation_admin_or_watcher),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationWatcherHeartbeatResponse:
    """Record a local repair watcher heartbeat and optionally extend an active incident lease."""
    _require_sandbox_tenant(tenant)
    session = _ensure_session(db, tenant)
    result = record_watcher_heartbeat(
        db,
        session,
        watcher_id=payload.watcher_id if payload else None,
        active_incident_id=payload.active_incident_id if payload else None,
        claim_token=payload.claim_token if payload else None,
    )
    return SimulationWatcherHeartbeatResponse(**result)


@router.get("/incidents", response_model=SimulationRepairIncidentListResponse)
def list_simulation_incidents_endpoint(
    limit: int = Query(default=100, ge=1, le=200),
    auth: dict[str, Any] = Depends(get_simulation_admin_or_watcher),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationRepairIncidentListResponse:
    """List persistent closed-loop repair incidents; returns empty list for admin on live tenants."""
    if not getattr(tenant, "is_sandbox", False):
        return SimulationRepairIncidentListResponse(incidents=[], total=0)
    _ensure_session(db, tenant)
    items, total = list_repair_incidents(db, tenant.id, limit=limit)
    return SimulationRepairIncidentListResponse(
        incidents=[_serialize_incident(item) for item in items],
        total=total,
    )


@router.post(
    "/incidents/claim-next",
    response_model=SimulationIncidentClaimResponse,
    responses={204: {"description": "No pending or lease-expired repair incidents"}},
)
def claim_next_simulation_incident_endpoint(
    payload: SimulationIncidentClaimRequest,
    auth: dict[str, Any] = Depends(get_simulation_admin_or_watcher),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> Any:
    """Atomically claim the oldest pending or expired-lease repair incident."""
    _require_sandbox_tenant(tenant)
    session = _ensure_session(db, tenant)
    incident = claim_next_pending_incident(
        db,
        tenant.id,
        watcher_id=payload.watcher_id,
        lease_minutes=payload.lease_minutes,
    )
    if incident is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    recent_events = (
        db.query(SimulationEvent)
        .filter(SimulationEvent.session_id == session.id)
        .order_by(SimulationEvent.id.desc())
        .limit(25)
        .all()
    )
    return SimulationIncidentClaimResponse(
        incident=_serialize_incident(incident),
        claim_token=incident.claim_token or "",
        lease_expires_at=_as_utc(incident.lease_expires_at)
        if incident.lease_expires_at
        else datetime.now(timezone.utc),
        error_type=incident.error_type,
        error_details_json=incident.error_details_json,
        recent_events=[SimulationEventResponse.model_validate(e) for e in recent_events],
    )


@router.patch("/incidents/{incident_id}", response_model=SimulationRepairIncidentResponse)
def patch_simulation_incident_endpoint(
    incident_id: int,
    payload: SimulationIncidentPatchRequest,
    auth: dict[str, Any] = Depends(get_simulation_admin_or_watcher),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationRepairIncidentResponse:
    """Update a repair incident's diagnosis, fix summary, verdicts, or terminal status."""
    _require_sandbox_tenant(tenant)
    _ensure_session(db, tenant)
    try:
        incident = update_repair_incident(
            db,
            tenant.id,
            incident_id,
            is_watcher=(auth.get("mode") == "watcher"),
            claim_token=payload.claim_token,
            status=payload.status,
            root_cause_summary=payload.root_cause_summary,
            fix_summary=payload.fix_summary,
            commit_hash=payload.commit_hash,
            changed_files=payload.changed_files,
            test_summary=payload.test_summary,
            test_verdict=payload.test_verdict,
            audit_verdict=payload.audit_verdict,
            verification_status=payload.verification_status,
            failure_reason=payload.failure_reason,
        )
    except RepairNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RepairConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return _serialize_incident(incident)


@router.post("/incidents/{incident_id}/rewind-and-resume", response_model=SimulationStateResponse)
def rewind_and_resume_incident_endpoint(
    incident_id: int,
    payload: Optional[SimulationRewindAndResumeRequest] = None,
    auth: dict[str, Any] = Depends(get_simulation_admin_or_watcher),
    tenant: Tenant = Depends(get_current_tenant),
    db: Session = Depends(get_db),
) -> SimulationStateResponse:
    """Rewind to pre_error checkpoint with turn replay and resume after verified fix."""
    _require_sandbox_tenant(tenant)
    _ensure_session(db, tenant)
    try:
        session = rewind_and_resume_after_fix(db, tenant.id, incident_id)
    except RepairNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except (RepairConflictError, CheckpointConflictError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except CheckpointNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except CheckpointCorruptError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return _build_state_response(db, tenant, session)
