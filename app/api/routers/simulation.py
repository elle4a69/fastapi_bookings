"""Admin API router for the Lifecycle Simulation Harness."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from ...api.deps import get_current_admin, get_current_tenant
from ...core.clock import set_cached_sandbox_clock
from ...db.database import get_db
from ...models.simulation import (
    DEFAULT_BEHAVIOR_WEIGHTS,
    SimulationActor,
    SimulationEvent,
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
    SimulationResetRequest,
    SimulationRewindRequest,
    SimulationSessionResponse,
    SimulationStartRequest,
    SimulationStateResponse,
    SimulationStepRequest,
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


def _serialize_session(session: SimulationSession) -> SimulationSessionResponse:
    raw_weights = dict(DEFAULT_BEHAVIOR_WEIGHTS)
    if isinstance(session.behavior_weights_json, dict):
        for k in raw_weights:
            if k in session.behavior_weights_json and session.behavior_weights_json[k] is not None:
                raw_weights[k] = int(session.behavior_weights_json[k])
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

    return SimulationStateResponse(
        is_sandbox=True,
        tenant_timezone=tenant.timezone or "Australia/Sydney",
        session=_serialize_session(session),
        actors=[SimulationActorResponse.model_validate(a) for a in actors],
        events=[SimulationEventResponse.model_validate(e) for e in events],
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
