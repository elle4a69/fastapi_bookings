"""Phase 3 tests for Autonomous Closed-Loop Simulation Repair & Local Watcher."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.api.deps import get_current_admin, get_current_tenant
from app.core.config import settings
from app.main import app as fastapi_app
from app.models.simulation import (
    SimulationActor,
    SimulationCheckpoint,
    SimulationEvent,
    SimulationRepairIncident,
    SimulationSession,
)
from app.models.user import User
from app.services.simulation.checkpoint_service import (
    _decode_snapshot,
    create_checkpoint,
    rewind_to_checkpoint,
)
from app.services.simulation.lifecycle_runner import (
    acquire_simulation_lease,
    release_simulation_lease,
    run_single_simulation_tick,
)
from app.services.simulation.repair_service import (
    claim_next_pending_incident,
    compute_error_fingerprint,
    enforce_closed_loop_limits,
    handle_closed_loop_tick_error,
    rewind_and_resume_after_fix,
)
from app.services.simulation.sandbox_cloner import clone_tenant_to_sandbox
from app.services.simulation.sandbox_reset import reset_sandbox_tenant
from scripts.closed_loop_watcher import (
    DEFAULT_CODEX_MODEL,
    DEFAULT_CODEX_REASONING_EFFORT,
    DEFAULT_CODEX_TIMEOUT_SECONDS,
    DEFAULT_GIT_FETCH_TIMEOUT_SECONDS,
    DEFAULT_WORKTREE_TIMEOUT_SECONDS,
    _build_repair_prompt,
    _fetch_origin_main,
    build_codex_exec_command,
    build_codex_review_command,
    build_worktree_add_command,
    parse_audit_verdict,
    resolve_codex_model,
    resolve_codex_reasoning_effort,
    truncate_failure_reason,
    validate_deploy_command,
    validate_watcher_changed_files,
)
from tests.test_simulation_harness_phase1 import _seed_source_tenant


def _make_sandbox(db_session, suffix: str):
    source = _seed_source_tenant(db_session)
    source.subdomain = f"tori-live-cl-{suffix}"
    db_session.commit()
    sandbox = clone_tenant_to_sandbox(
        db_session,
        source_subdomain=source.subdomain,
        target_subdomain=f"tori-sim-cl-{suffix}",
    )
    session = db_session.query(SimulationSession).filter_by(tenant_id=sandbox.id).first()
    return source, sandbox, session


def test_watcher_auth_fail_closed_and_sandbox_isolation(client, db_session, monkeypatch):
    source, sandbox, _ = _make_sandbox(db_session, "auth")
    live_admin = db_session.query(User).filter_by(tenant_id=source.id).first()

    # 1. Empty/whitespace SIMULATION_WATCHER_TOKEN fails closed with 401
    monkeypatch.setattr(settings, "SIMULATION_WATCHER_TOKEN", "   ")
    fastapi_app.dependency_overrides[get_current_tenant] = lambda: sandbox
    try:
        resp = client.post(
            "/api/admin/simulation/watcher/heartbeat",
            headers={"X-Simulation-Watcher-Token": "any-token"},
            json={"watcher_id": "win-test-1"},
        )
        assert resp.status_code == 401

        # 2. Wrong token -> 401
        monkeypatch.setattr(settings, "SIMULATION_WATCHER_TOKEN", "secret-watcher-tok-123")
        resp_bad = client.post(
            "/api/admin/simulation/watcher/heartbeat",
            headers={"X-Simulation-Watcher-Token": "wrong-token"},
            json={"watcher_id": "win-test-1"},
        )
        assert resp_bad.status_code == 401

        # 3. Valid watcher token works WITHOUT any JWT header on watcher endpoints
        resp_ok = client.post(
            "/api/admin/simulation/watcher/heartbeat",
            headers={"X-Simulation-Watcher-Token": "secret-watcher-tok-123"},
            json={"watcher_id": "win-test-1"},
        )
        assert resp_ok.status_code == 200
        body = resp_ok.json()
        assert body["ok"] is True
        assert body["pending_incidents_count"] == 0

        # 4. Watcher token is NOT accepted on admin-only control endpoints
        resp_cfg = client.patch(
            "/api/admin/simulation/config",
            headers={"X-Simulation-Watcher-Token": "secret-watcher-tok-123"},
            json={"autonomous_closed_loop": True},
        )
        assert resp_cfg.status_code == 401

        resp_start = client.post(
            "/api/admin/simulation/start",
            headers={"X-Simulation-Watcher-Token": "secret-watcher-tok-123"},
            json={},
        )
        assert resp_start.status_code == 401

        resp_reset = client.post(
            "/api/admin/simulation/reset",
            headers={"X-Simulation-Watcher-Token": "secret-watcher-tok-123"},
            json={},
        )
        assert resp_reset.status_code == 401

        # 5. Valid watcher token on non-sandbox tenant -> 403 (including GET /incidents)
        fastapi_app.dependency_overrides[get_current_tenant] = lambda: source
        resp_live_hb = client.post(
            "/api/admin/simulation/watcher/heartbeat",
            headers={"X-Simulation-Watcher-Token": "secret-watcher-tok-123"},
            json={"watcher_id": "win-test-1"},
        )
        assert resp_live_hb.status_code == 403

        resp_live_inc = client.get(
            "/api/admin/simulation/incidents",
            headers={"X-Simulation-Watcher-Token": "secret-watcher-tok-123"},
        )
        assert resp_live_inc.status_code == 403

        # 6. Admin JWT on non-sandbox tenant -> GET /incidents returns 200 empty list
        fastapi_app.dependency_overrides[get_current_admin] = lambda: live_admin
        resp_admin_live_inc = client.get("/api/admin/simulation/incidents")
        assert resp_admin_live_inc.status_code == 200
        assert resp_admin_live_inc.json() == {"incidents": [], "total": 0}
    finally:
        fastapi_app.dependency_overrides.clear()


def test_config_toggle_and_state_response_contract(client, db_session, monkeypatch):
    _, sandbox, session = _make_sandbox(db_session, "cfg")
    sim_admin = db_session.query(User).filter_by(tenant_id=sandbox.id).first()
    monkeypatch.setattr(settings, "SIMULATION_WATCHER_TOKEN", "tok-cfg")

    fastapi_app.dependency_overrides[get_current_tenant] = lambda: sandbox
    fastapi_app.dependency_overrides[get_current_admin] = lambda: sim_admin
    try:
        # Toggle False -> True
        r1 = client.patch(
            "/api/admin/simulation/config",
            json={
                "autonomous_closed_loop": True,
                "closed_loop_max_minutes": 90,
                "closed_loop_max_cycles": 7,
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["autonomous_closed_loop"] is True
        assert d1["closed_loop_max_minutes"] == 90
        assert d1["closed_loop_max_cycles"] == 7
        assert d1["closed_loop_started_at"] is not None
        assert d1["closed_loop_expires_at"] is not None
        assert d1["closed_loop_remaining_seconds"] is not None
        assert d1["closed_loop_remaining_seconds"] > 0
        assert d1["closed_loop_cycles_used"] == 0
        assert d1["closed_loop_stop_reason"] is None
        assert d1["watcher_online"] is False
        # Nested session mirrors top-level fields
        assert d1["session"]["autonomous_closed_loop"] is True
        assert d1["session"]["closed_loop_max_minutes"] == 90

        # Heartbeat sets watcher_online = True
        hb = client.post(
            "/api/admin/simulation/watcher/heartbeat",
            headers={"X-Simulation-Watcher-Token": "tok-cfg"},
            json={"watcher_id": "win-1"},
        )
        assert hb.status_code == 200

        state_online = client.get("/api/admin/simulation/state").json()
        assert state_online["watcher_online"] is True
        assert state_online["last_watcher_heartbeat_at"] is not None

        # Stale heartbeat (>60s) -> watcher_online = False
        db_session.refresh(session)
        session.last_watcher_heartbeat_at = datetime.now(timezone.utc) - timedelta(seconds=120)
        db_session.commit()
        state_offline = client.get("/api/admin/simulation/state").json()
        assert state_offline["watcher_online"] is False

        # Toggle True -> False sets manual_disable
        r2 = client.patch(
            "/api/admin/simulation/config",
            json={"autonomous_closed_loop": False},
        )
        assert r2.status_code == 200
        assert r2.json()["autonomous_closed_loop"] is False
        assert r2.json()["closed_loop_stop_reason"] == "manual_disable"
    finally:
        fastapi_app.dependency_overrides.clear()


def test_enforce_closed_loop_time_and_cycle_limits(db_session):
    _, _, session = _make_sandbox(db_session, "limits")
    now_wall = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)

    # Time limit reached
    session.status = "running"
    session.autonomous_closed_loop = True
    session.closed_loop_max_minutes = 30
    session.closed_loop_max_cycles = 5
    session.closed_loop_started_at = now_wall - timedelta(minutes=31)
    session.closed_loop_cycles_used = 1
    db_session.commit()

    reason = enforce_closed_loop_limits(db_session, session, now_wall=now_wall)
    assert reason == "time_limit_reached"
    db_session.refresh(session)
    assert session.status == "paused"
    assert session.autonomous_closed_loop is False
    assert session.closed_loop_stop_reason == "time_limit_reached"

    # Cycle limit reached
    session.status = "running"
    session.autonomous_closed_loop = True
    session.closed_loop_started_at = now_wall - timedelta(minutes=5)
    session.closed_loop_cycles_used = 5
    session.closed_loop_stop_reason = None
    db_session.commit()

    reason2 = enforce_closed_loop_limits(db_session, session, now_wall=now_wall)
    assert reason2 == "cycle_limit_reached"
    db_session.refresh(session)
    assert session.status == "paused"
    assert session.autonomous_closed_loop is False
    assert session.closed_loop_stop_reason == "cycle_limit_reached"


def test_pre_error_checkpoint_ordering_dedup_and_abort(db_session):
    _, sandbox, session = _make_sandbox(db_session, "preerr")
    session.status = "running"
    session.autonomous_closed_loop = True
    session.closed_loop_max_minutes = 60
    session.closed_loop_max_cycles = 5
    session.closed_loop_started_at = datetime.now(timezone.utc)
    session.auto_checkpoint_interval_sim_minutes = 1  # would trigger stage 4 if not aborted
    db_session.commit()

    auto_cp_called = False

    def _spy_auto_cp(*args, **kwargs):
        nonlocal auto_cp_called
        auto_cp_called = True
        return None

    with (
        patch(
            "app.services.simulation.lifecycle_runner._spawn_actor_if_due",
            side_effect=RuntimeError("Boom on booking #42 at 2026-12-24T10:00:00Z"),
        ),
        patch(
            "app.services.simulation.checkpoint_service.maybe_create_auto_checkpoint",
            side_effect=_spy_auto_cp,
        ),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    db_session.refresh(session)
    assert auto_cp_called is False
    assert session.status == "paused"
    assert session.closed_loop_cycles_used == 1
    assert session.total_errors == 1

    incidents = (
        db_session.query(SimulationRepairIncident)
        .filter_by(tenant_id=sandbox.id)
        .all()
    )
    assert len(incidents) == 1
    inc = incidents[0]
    assert inc.status == "pending"
    assert inc.stage == "spawn_actor"
    assert inc.cycle_number == 1
    assert inc.checkpoint_id is not None
    assert inc.trigger_event_id is not None

    # Verify pre_error checkpoint was captured BEFORE _record_error()
    cp = db_session.query(SimulationCheckpoint).filter_by(id=inc.checkpoint_id).first()
    assert cp is not None
    assert cp.kind == "pre_error"
    assert cp.errors_count == 0
    decoded = _decode_snapshot(cp.snapshot_json)
    assert decoded["session_state"]["total_errors"] == 0
    error_events_in_snap = [
        e for e in decoded["tables"]["simulation_events"] if e.get("level") == "error"
    ]
    assert len(error_events_in_snap) == 0

    # Duplicate normalized error (different ID/timestamp) must NOT create a second incident
    fp1 = compute_error_fingerprint("spawn_actor", RuntimeError("Boom on booking #42 at 2026-12-24T10:00:00Z"))
    fp2 = compute_error_fingerprint("spawn_actor", RuntimeError("Boom on booking #99 at 2026-12-24T11:30:00Z"))
    assert fp1 == fp2

    session.status = "running"
    db_session.commit()
    with patch(
        "app.services.simulation.lifecycle_runner._spawn_actor_if_due",
        side_effect=RuntimeError("Boom on booking #99 at 2026-12-24T11:30:00Z"),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    db_session.refresh(session)
    assert session.status == "paused"
    assert db_session.query(SimulationRepairIncident).filter_by(tenant_id=sandbox.id).count() == 1


def test_atomic_claim_lease_heartbeat_extension_and_claim_token_guard(client, db_session, monkeypatch):
    _, sandbox, session = _make_sandbox(db_session, "lease")
    monkeypatch.setattr(settings, "SIMULATION_WATCHER_TOKEN", "tok-lease")

    cp = create_checkpoint(db_session, sandbox.id, label="Pre-Error: test", kind="pre_error")
    inc = SimulationRepairIncident(
        tenant_id=sandbox.id,
        session_id=session.id,
        checkpoint_id=cp.id,
        error_fingerprint="fp_lease_1",
        stage="sms_ai_jobs",
        error_type="ValueError",
        error_summary="sms_ai_jobs: ValueError: bad payload",
        cycle_number=1,
        status="pending",
    )
    db_session.add(inc)
    db_session.commit()

    fastapi_app.dependency_overrides[get_current_tenant] = lambda: sandbox
    try:
        # 1. First claim succeeds (200)
        r1 = client.post(
            "/api/admin/simulation/incidents/claim-next",
            headers={"X-Simulation-Watcher-Token": "tok-lease"},
            json={"watcher_id": "win-A", "lease_minutes": 15},
        )
        assert r1.status_code == 200
        claimed = r1.json()
        claim_token = claimed["claim_token"]
        assert claimed["incident"]["status"] == "in_progress"
        assert claimed["incident"]["watcher_id"] == "win-A"

        # 2. Second concurrent claim gets 204 No Content
        r2 = client.post(
            "/api/admin/simulation/incidents/claim-next",
            headers={"X-Simulation-Watcher-Token": "tok-lease"},
            json={"watcher_id": "win-B", "lease_minutes": 15},
        )
        assert r2.status_code == 204

        # 3. Heartbeat with active_incident_id + claim_token extends lease
        db_session.refresh(inc)
        old_exp = inc.lease_expires_at
        inc.lease_expires_at = datetime.now(timezone.utc) + timedelta(minutes=2)
        db_session.commit()
        hb = client.post(
            "/api/admin/simulation/watcher/heartbeat",
            headers={"X-Simulation-Watcher-Token": "tok-lease"},
            json={
                "watcher_id": "win-A",
                "active_incident_id": inc.id,
                "claim_token": claim_token,
            },
        )
        assert hb.status_code == 200
        assert hb.json()["lease_extended"] is True
        db_session.refresh(inc)
        exp_utc = (
            inc.lease_expires_at.replace(tzinfo=timezone.utc)
            if inc.lease_expires_at.tzinfo is None
            else inc.lease_expires_at.astimezone(timezone.utc)
        )
        assert exp_utc > datetime.now(timezone.utc) + timedelta(minutes=10)
        assert old_exp is not None

        # 4. Watcher PATCH with wrong claim_token -> 409 Conflict
        p_bad = client.patch(
            f"/api/admin/simulation/incidents/{inc.id}",
            headers={"X-Simulation-Watcher-Token": "tok-lease"},
            json={"claim_token": "wrong_token", "status": "failed"},
        )
        assert p_bad.status_code == 409

        # 5. Expired lease can be reclaimed by another watcher
        inc.lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=10)
        db_session.commit()
        reclaimed = claim_next_pending_incident(db_session, sandbox.id, watcher_id="win-B")
        assert reclaimed is not None
        assert reclaimed.watcher_id == "win-B"
        assert reclaimed.claim_token != claim_token
    finally:
        fastapi_app.dependency_overrides.clear()


def test_rewind_and_resume_continuity_pruning_and_reset(client, db_session, monkeypatch):
    db_session.execute(text("PRAGMA foreign_keys=ON"))
    _, sandbox, session = _make_sandbox(db_session, "cont")
    monkeypatch.setattr(settings, "SIMULATION_WATCHER_TOKEN", "tok-cont")

    now_wall = datetime.now(timezone.utc)
    session.status = "paused"
    session.autonomous_closed_loop = True
    session.closed_loop_max_minutes = 60
    session.closed_loop_max_cycles = 5
    session.closed_loop_started_at = now_wall
    session.closed_loop_cycles_used = 1
    session.last_watcher_heartbeat_at = now_wall
    session.max_checkpoints = 2
    db_session.commit()

    pre_cp = create_checkpoint(db_session, sandbox.id, label="Pre-Error: stage", kind="pre_error")
    trig_ev = SimulationEvent(
        tenant_id=sandbox.id,
        session_id=session.id,
        virtual_at=session.virtual_now,
        wall_at=now_wall,
        level="error",
        category="error",
        summary="stage: RuntimeError: boom",
    )
    db_session.add(trig_ev)
    db_session.flush()

    inc = SimulationRepairIncident(
        tenant_id=sandbox.id,
        session_id=session.id,
        checkpoint_id=pre_cp.id,
        trigger_event_id=trig_ev.id,
        error_fingerprint="fp_cont_1",
        stage="arrival_lifecycle",
        error_type="RuntimeError",
        error_summary="arrival_lifecycle: RuntimeError: boom",
        cycle_number=1,
        status="pending",
    )
    db_session.add(inc)
    db_session.commit()

    # Create extra checkpoints exceeding max_checkpoints=2; pre_cp MUST NOT be pruned while pending
    create_checkpoint(db_session, sandbox.id, label="Auto 1", kind="auto")
    create_checkpoint(db_session, sandbox.id, label="Auto 2", kind="auto")
    assert db_session.query(SimulationCheckpoint).filter_by(id=pre_cp.id).first() is not None

    fastapi_app.dependency_overrides[get_current_tenant] = lambda: sandbox
    try:
        # Fail-closed: cannot rewind-and-resume while still pending -> 409
        r_fail = client.post(
            f"/api/admin/simulation/incidents/{inc.id}/rewind-and-resume",
            headers={"X-Simulation-Watcher-Token": "tok-cont"},
            json={},
        )
        assert r_fail.status_code == 409

        # Claim and mark fixed + verified
        claim_resp = client.post(
            "/api/admin/simulation/incidents/claim-next",
            headers={"X-Simulation-Watcher-Token": "tok-cont"},
            json={"watcher_id": "win-C"},
        )
        assert claim_resp.status_code == 200
        ctok = claim_resp.json()["claim_token"]

        patch_ok = client.patch(
            f"/api/admin/simulation/incidents/{inc.id}",
            headers={"X-Simulation-Watcher-Token": "tok-cont"},
            json={
                "claim_token": ctok,
                "status": "fixed",
                "root_cause_summary": "Fixed null check",
                "fix_summary": "Added guard",
                "commit_hash": "abc1234",
                "changed_files": ["app/services/sms/arrival_service.py"],
                "test_summary": "10 passed",
                "test_verdict": "passed",
                "audit_verdict": "PASS",
                "verification_status": "verified",
            },
        )
        assert patch_ok.status_code == 200

        # Active tick lease blocks rewind-and-resume (409)
        lease = acquire_simulation_lease(db_session, session.id)
        assert lease is not None
        r_lease = client.post(
            f"/api/admin/simulation/incidents/{inc.id}/rewind-and-resume",
            headers={"X-Simulation-Watcher-Token": "tok-cont"},
            json={"claim_token": ctok},
        )
        assert r_lease.status_code == 409
        release_simulation_lease(db_session, session.id, lease)

        # Now rewind-and-resume succeeds, preserves closed-loop state & incidents, and resumes!
        r_ok = client.post(
            f"/api/admin/simulation/incidents/{inc.id}/rewind-and-resume",
            headers={"X-Simulation-Watcher-Token": "tok-cont"},
            json={"claim_token": ctok},
        )
        assert r_ok.status_code == 200
        state_after = r_ok.json()
        assert state_after["session"]["status"] == "running"
        assert state_after["session"]["replay_recorded_turns"] is True
        assert state_after["autonomous_closed_loop"] is True
        assert state_after["closed_loop_cycles_used"] == 1
        assert state_after["fixed_incidents_count"] == 1

        # Incident survived rewind with trigger_event_id cleanly nulled
        db_session.expire_all()
        surviving = db_session.query(SimulationRepairIncident).filter_by(id=inc.id).first()
        assert surviving is not None
        assert surviving.trigger_event_id is None
        assert surviving.status == "fixed"

        # reset_sandbox_tenant resets closed-loop run state but preserves heartbeat & incidents
        session = db_session.query(SimulationSession).filter_by(tenant_id=sandbox.id).first()
        session.status = "paused"
        db_session.commit()
        reset_session = reset_sandbox_tenant(db_session, sandbox.id)
        assert reset_session.autonomous_closed_loop is False
        assert reset_session.closed_loop_started_at is None
        assert reset_session.closed_loop_cycles_used == 0
        assert reset_session.closed_loop_stop_reason is None
        assert reset_session.last_watcher_heartbeat_at is not None
        assert db_session.query(SimulationRepairIncident).filter_by(id=inc.id).first() is not None
    finally:
        fastapi_app.dependency_overrides.clear()


def test_watcher_allowlist_deploy_and_verdict_guards():
    # Allowed backend paths
    ok, _ = validate_watcher_changed_files(
        [
            "app/services/sms/arrival_service.py",
            "tests/test_arrival.py",
            "app/services/sms/README.md",
        ]
    )
    assert ok is True

    # Reject empty
    assert validate_watcher_changed_files([])[0] is False

    # Reject frontend and all hard-blocked paths
    for forbidden in (
        "frontend/src/pages/admin/simulation-harness.tsx",
        ".env",
        ".env.production",
        "alembic/versions/q2a3b4c5d622_add_closed_loop_repair_incidents.py",
        "AGENTS.md",
        "scripts/closed_loop_watcher.py",
        "scripts/start_closed_loop_watcher.ps1",
        "app/core/security.py",
        "app/api/deps.py",
        "Dockerfile",
        "docker-compose.yml",
        "pyproject.toml",
        "requirements.txt",
        "requirements-dev.txt",
        "../outside.py",
    ):
        allowed, reason = validate_watcher_changed_files([forbidden])
        assert allowed is False, f"Expected {forbidden} to be rejected, got allowed ({reason})"

    # Deploy command must omit alembic
    assert validate_deploy_command("ssh ubuntu@161.33.71.114 'git pull && docker compose up -d --build web'")[0] is True
    assert validate_deploy_command("ssh ubuntu@161.33.71.114 'alembic upgrade head && docker compose up -d'")[0] is False
    assert validate_deploy_command("")[0] is False

    # Verdict parser
    assert parse_audit_verdict("Looks clean.\nVERDICT: PASS\n") == "PASS"
    assert parse_audit_verdict("Minor note.\nVERDICT: PASS WITH FINDINGS\n") == "PASS WITH FINDINGS"
    assert parse_audit_verdict("Found fallback.\nVERDICT: FAIL\n") == "FAIL"
    assert parse_audit_verdict("No verdict line here") is None


def test_progress_actors_aborts_immediately_on_closed_loop_incident(db_session):
    _, sandbox, session = _make_sandbox(db_session, "actorabort")
    session.status = "running"
    session.autonomous_closed_loop = True
    session.closed_loop_max_minutes = 60
    session.closed_loop_max_cycles = 5
    session.closed_loop_started_at = datetime.now(timezone.utc)
    session.auto_checkpoint_interval_sim_minutes = 1
    db_session.commit()

    # Seed two active inquiring actors; first will raise, second must NOT be processed
    a1 = SimulationActor(
        tenant_id=sandbox.id,
        session_id=session.id,
        persona_key="p1",
        display_name="Actor One",
        phone="+61491570001",
        behavior_profile="on_time",
        stage="inquiring",
    )
    a2 = SimulationActor(
        tenant_id=sandbox.id,
        session_id=session.id,
        persona_key="p2",
        display_name="Actor Two",
        phone="+61491570002",
        behavior_profile="on_time",
        stage="inquiring",
    )
    db_session.add_all([a1, a2])
    db_session.commit()

    calls: list[int] = []
    auto_cp_called = False

    def _boom_detect(db, sess, actor, vnow):
        calls.append(actor.id)
        raise RuntimeError(f"Actor boom for {actor.id}")

    def _spy_auto_cp(*args, **kwargs):
        nonlocal auto_cp_called
        auto_cp_called = True
        return None

    with (
        patch("app.services.simulation.lifecycle_runner._spawn_actor_if_due", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_ai_jobs", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_outbound_jobs", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_due_booking_reminders", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_arrival_lifecycle_tick", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_repeated_arrival_alerts", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_appointment_workflow_tick", return_value=None),
        patch("app.services.simulation.lifecycle_runner._detect_new_booking_for_actor", side_effect=_boom_detect),
        patch("app.services.simulation.checkpoint_service.maybe_create_auto_checkpoint", side_effect=_spy_auto_cp),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    assert calls == [a1.id]  # broke immediately, never processed a2
    assert auto_cp_called is False  # stage 4 skipped
    db_session.refresh(session)
    assert session.status == "paused"
    assert db_session.query(SimulationRepairIncident).filter_by(tenant_id=sandbox.id).count() == 1


def test_dedup_allows_new_incident_after_fresh_closed_loop_start_and_blocks_active(db_session):
    _, sandbox, session = _make_sandbox(db_session, "dedupreset")
    now_wall = datetime(2026, 12, 25, 9, 0, 0, tzinfo=timezone.utc)
    prior_run_time = now_wall - timedelta(minutes=3)
    fresh_start_time = now_wall - timedelta(minutes=1)

    session.status = "running"
    session.autonomous_closed_loop = True
    session.closed_loop_max_minutes = 60
    session.closed_loop_max_cycles = 5
    session.closed_loop_started_at = fresh_start_time
    session.closed_loop_cycles_used = 0
    db_session.commit()

    exc = RuntimeError("Orchestration loop failed on conv #1766")
    fp = compute_error_fingerprint("sms_ai_jobs", exc)

    # Seed a recent 'failed' incident from BEFORE fresh_start_time (within 10m cooldown)
    old_failed = SimulationRepairIncident(
        tenant_id=sandbox.id,
        session_id=session.id,
        error_fingerprint=fp,
        stage="sms_ai_jobs",
        error_type="RuntimeError",
        error_summary="sms_ai_jobs: RuntimeError: old run failure",
        cycle_number=1,
        status="failed",
        detected_at=prior_run_time,
        created_at=prior_run_time,
        updated_at=prior_run_time,
    )
    db_session.add(old_failed)
    db_session.commit()

    def _record_err(db, sess, *, stage_name, exc, actor_id=None):
        ev = SimulationEvent(
            tenant_id=sess.tenant_id,
            session_id=sess.id,
            virtual_at=sess.virtual_now,
            wall_at=now_wall,
            level="error",
            category="error",
            summary=f"{stage_name}: {type(exc).__name__}: {exc}",
        )
        db.add(ev)
        return ev

    # 1. Fresh closed-loop run MUST NOT be blocked by the prior run's failed incident
    new_inc = handle_closed_loop_tick_error(
        db_session,
        session,
        stage_name="sms_ai_jobs",
        exc=exc,
        record_error_fn=_record_err,
        now_wall=now_wall,
    )
    assert new_inc is not None
    assert new_inc.id != old_failed.id
    assert new_inc.status == "pending"

    # 2. Active 'pending' incident with the same fingerprint MUST still deduplicate
    session.status = "running"
    db_session.commit()
    dup_pending = handle_closed_loop_tick_error(
        db_session,
        session,
        stage_name="sms_ai_jobs",
        exc=exc,
        record_error_fn=_record_err,
        now_wall=now_wall + timedelta(seconds=10),
    )
    assert dup_pending is None

    # 3. Active 'in_progress' incident with the same fingerprint MUST still deduplicate
    new_inc.status = "in_progress"
    session.status = "running"
    db_session.commit()
    dup_in_progress = handle_closed_loop_tick_error(
        db_session,
        session,
        stage_name="sms_ai_jobs",
        exc=exc,
        record_error_fn=_record_err,
        now_wall=now_wall + timedelta(seconds=20),
    )
    assert dup_in_progress is None

    # 4. Terminal 'failed' incident created DURING the current run (after closed_loop_started_at)
    #    within the 10m cooldown MUST still deduplicate
    new_inc.status = "failed"
    session.status = "running"
    db_session.commit()
    dup_same_run_failed = handle_closed_loop_tick_error(
        db_session,
        session,
        stage_name="sms_ai_jobs",
        exc=exc,
        record_error_fn=_record_err,
        now_wall=now_wall + timedelta(minutes=2),
    )
    assert dup_same_run_failed is None


def test_watcher_tail_truncation_and_worktree_add_args():
    # Short reason is untouched
    assert truncate_failure_reason("short error") == "short error"

    # Long progress spam + trailing fatal error preserves prefix and trailing error
    prefix = "git worktree add failed (exit 128): "
    progress_spam = "Updating files:  42% (2400/5759)\r" * 200
    tail_error = "fatal: cannot create directory at 'very/long/path': Filename too long"
    full_reason = f"{prefix}{progress_spam}\n{tail_error}"
    truncated = truncate_failure_reason(full_reason, max_chars=2000)
    assert len(truncated) <= 2000
    assert truncated.startswith(prefix)
    assert "... [truncated] ..." in truncated
    assert truncated.endswith(tail_error)

    # Worktree add command enforces core.longpaths=true, --quiet, --detach, and >=300s timeout
    wt_dir = Path("C:/temp/sim_wt")
    cmd = build_worktree_add_command(wt_dir, ref="origin/main")
    assert cmd[:6] == ["git", "-c", "core.longpaths=true", "worktree", "add", "--quiet"]
    assert "--detach" in cmd
    assert str(wt_dir) in cmd
    assert cmd[-1] == "origin/main"
    assert DEFAULT_WORKTREE_TIMEOUT_SECONDS >= 300


def test_watcher_codex_model_resolution_and_fetch_retry(monkeypatch, tmp_path):
    import subprocess

    # Default model, reasoning effort, timeout, and env overrides
    monkeypatch.delenv("CODEX_MODEL", raising=False)
    monkeypatch.delenv("CODEX_REASONING_EFFORT", raising=False)
    assert DEFAULT_CODEX_MODEL == "gpt-5.6-luna"
    assert resolve_codex_model() == "gpt-5.6-luna"
    assert DEFAULT_CODEX_REASONING_EFFORT == "medium"
    assert resolve_codex_reasoning_effort() == "medium"
    assert DEFAULT_CODEX_TIMEOUT_SECONDS == 900

    monkeypatch.setenv("CODEX_MODEL", "gpt-5.6-terra")
    assert resolve_codex_model() == "gpt-5.6-terra"

    monkeypatch.setenv("CODEX_MODEL", "   ")
    assert resolve_codex_model() == "gpt-5.6-luna"

    # Both codex exec and codex exec review include -m <model> and -c model_reasoning_effort="medium"
    exec_cmd = build_codex_exec_command(
        "codex.cmd",
        worktree_dir=tmp_path / "wt",
        schema_path=tmp_path / "schema.json",
        fix_out_path=tmp_path / "out.json",
        codex_model="gpt-5.6-luna",
    )
    assert "-m" in exec_cmd
    assert exec_cmd[exec_cmd.index("-m") + 1] == "gpt-5.6-luna"
    assert "-c" in exec_cmd
    assert exec_cmd[exec_cmd.index("-c") + 1] == 'model_reasoning_effort="medium"'

    review_cmd = build_codex_review_command(
        "codex.cmd",
        audit_out_path=tmp_path / "audit.txt",
        codex_model="gpt-5.6-luna",
    )
    assert review_cmd[:4] == ["codex.cmd", "exec", "review", "--uncommitted"]
    assert "-m" in review_cmd
    assert review_cmd[review_cmd.index("-m") + 1] == "gpt-5.6-luna"
    assert "-c" in review_cmd
    assert review_cmd[review_cmd.index("-c") + 1] == 'model_reasoning_effort="medium"'

    # Repair prompt includes concise repo-layout pointers
    prompt_text = _build_repair_prompt(
        {
            "incident": {
                "id": 99,
                "cycle_number": 1,
                "stage": "sms_ai_jobs",
                "error_summary": "sms_ai_jobs: RuntimeError: ai_orchestration_failed",
                "error_fingerprint": "abc123",
            },
            "error_type": "RuntimeError",
            "error_details_json": {"turn_count": 8, "executed_tools": []},
            "recent_events": [],
        }
    )
    for pointer in (
        "app/services/assistant/",
        "app/services/sms/",
        "app/services/booking/",
        "app/services/simulation/",
        "tests/",
    ):
        assert pointer in prompt_text

    # git fetch timeout >= 180s with 1 retry on TimeoutExpired
    assert DEFAULT_GIT_FETCH_TIMEOUT_SECONDS >= 180
    seen_timeouts: list[int] = []

    def _timeout_then_ok(cmd, *, cwd, timeout, **kwargs):
        seen_timeouts.append(timeout)
        if len(seen_timeouts) == 1:
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=timeout)
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    with patch("scripts.closed_loop_watcher._run_subprocess", side_effect=_timeout_then_ok):
        ok, err = _fetch_origin_main(tmp_path, retry_delay_seconds=0.0)
    assert ok is True
    assert err == "ok"
    assert seen_timeouts == [180, 180]

    # Fails closed after exhausting retry on persistent non-zero exit
    fail_calls = {"n": 0}

    def _always_fail(cmd, *, cwd, timeout, **kwargs):
        fail_calls["n"] += 1
        return subprocess.CompletedProcess(args=cmd, returncode=128, stdout="", stderr="fatal: network down")

    with patch("scripts.closed_loop_watcher._run_subprocess", side_effect=_always_fail):
        ok_fail, err_fail = _fetch_origin_main(tmp_path, retry_delay_seconds=0.0)
    assert ok_fail is False
    assert fail_calls["n"] == 2
    assert "network down" in err_fail


def test_ai_orchestration_failed_incident_includes_sanitized_tools_and_stable_fingerprint(db_session):
    from app.models import SmsAccount, SmsConversation, SmsConversationEvent

    _, sandbox, session = _make_sandbox(db_session, "ai_fail_ctx")
    session.status = "running"
    session.autonomous_closed_loop = True
    session.closed_loop_max_minutes = 60
    session.closed_loop_max_cycles = 5
    session.closed_loop_started_at = datetime.now(timezone.utc)
    db_session.commit()

    account = db_session.query(SmsAccount).filter_by(tenant_id=sandbox.id).first()
    conv = SmsConversation(
        tenant_id=sandbox.id,
        provider_id=account.provider_id,
        sms_account_id=account.id,
        customer_address="+61491570333",
        state="needs-review",
    )
    db_session.add(conv)
    db_session.commit()

    def _emit_fail_event(*args, **kwargs):
        db_session.add(
            SmsConversationEvent(
                tenant_id=sandbox.id,
                conversation_id=conv.id,
                type="ai_orchestration_failed",
                meta={
                    "reason": "openai_completion_failed",
                    "turn_count": 8,
                    "executed_tools": [
                        {
                            "name": "check_exact_time",
                            "success": False,
                            "status": "error",
                            "error_code": "invalid_start_time",
                            "error_hint": "start_time must be full ISO-8601 date and time",
                            "customer_phone": "+61491570333",  # must be stripped!
                        },
                        {
                            "name": "propose_booking",
                            "success": False,
                            "status": "error",
                            "error_code": "too_soon",
                            "error_hint": "requested start_time violates minimum notice or is in past",
                        },
                    ],
                },
            )
        )
        db_session.commit()

    with (
        patch("app.services.simulation.lifecycle_runner._spawn_actor_if_due", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_ai_jobs", side_effect=_emit_fail_event),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_outbound_jobs", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_due_booking_reminders", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_arrival_lifecycle_tick", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_repeated_arrival_alerts", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_appointment_workflow_tick", return_value=None),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    inc = (
        db_session.query(SimulationRepairIncident)
        .filter_by(tenant_id=sandbox.id, stage="sms_ai_jobs")
        .order_by(SimulationRepairIncident.id.desc())
        .first()
    )
    assert inc is not None
    # Fingerprint stays strictly normalized on ai_orchestration_failed (<reason>)
    expected_fp = compute_error_fingerprint(
        "sms_ai_jobs",
        RuntimeError("ai_orchestration_failed (openai_completion_failed)"),
    )
    assert inc.error_fingerprint == expected_fp
    assert "turn_count=8" in inc.error_summary
    assert "check_exact_time:error(invalid_start_time)" in inc.error_summary
    details = inc.error_details_json or {}
    assert details.get("turn_count") == 8
    assert len(details.get("executed_tools") or []) == 2
    assert details["executed_tools"][0]["error_code"] == "invalid_start_time"
    assert "customer_phone" not in details["executed_tools"][0]
    assert "+61491570333" not in str(details)


def test_upstream_quota_exhausted_pauses_closed_loop_without_incident_or_cycle_burn(db_session):
    from app.models import SmsAccount, SmsConversation, SmsConversationEvent
    from app.services.simulation.lifecycle_runner import _record_error
    from app.services.simulation.repair_service import (
        handle_closed_loop_tick_error,
        is_upstream_quota_exhausted_error,
    )

    assert is_upstream_quota_exhausted_error(RuntimeError("You have no credits remaining")) is True
    assert is_upstream_quota_exhausted_error(RuntimeError("Error code: 429 - insufficient_quota")) is True
    assert is_upstream_quota_exhausted_error(RuntimeError("billing_hard_limit_reached")) is True
    assert is_upstream_quota_exhausted_error(RuntimeError("Rate limit reached for TPM")) is False

    _, sandbox, session = _make_sandbox(db_session, "quota_pause")
    session.status = "running"
    session.autonomous_closed_loop = True
    session.closed_loop_max_minutes = 60
    session.closed_loop_max_cycles = 5
    session.closed_loop_cycles_used = 0
    session.closed_loop_started_at = datetime.now(timezone.utc)
    db_session.commit()

    inc = handle_closed_loop_tick_error(
        db_session,
        session,
        stage_name="spawn_actor",
        exc=RuntimeError("Error code: 429 - You have no credits remaining"),
        record_error_fn=_record_error,
    )
    assert inc is None
    db_session.refresh(session)
    assert session.status == "paused"
    assert session.autonomous_closed_loop is False
    assert session.closed_loop_stop_reason == "upstream_quota_exhausted"
    assert session.closed_loop_cycles_used == 0
    assert (
        db_session.query(SimulationRepairIncident)
        .filter_by(tenant_id=sandbox.id)
        .count()
        == 0
    )

    # Also verify sms_ai_jobs ai_orchestration_failed(upstream_quota_exhausted) pauses cleanly
    session.status = "running"
    session.autonomous_closed_loop = True
    session.closed_loop_stop_reason = None
    db_session.commit()

    account = db_session.query(SmsAccount).filter_by(tenant_id=sandbox.id).first()
    conv = SmsConversation(
        tenant_id=sandbox.id,
        provider_id=account.provider_id,
        sms_account_id=account.id,
        customer_address="+61491570334",
        state="needs-review",
    )
    db_session.add(conv)
    db_session.commit()

    def _emit_quota_fail(*args, **kwargs):
        db_session.add(
            SmsConversationEvent(
                tenant_id=sandbox.id,
                conversation_id=conv.id,
                type="ai_orchestration_failed",
                meta={"reason": "upstream_quota_exhausted"},
            )
        )
        db_session.commit()

    with (
        patch("app.services.simulation.lifecycle_runner._spawn_actor_if_due", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_ai_jobs", side_effect=_emit_quota_fail),
        patch("app.services.simulation.lifecycle_runner.process_pending_sms_outbound_jobs", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_due_booking_reminders", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_arrival_lifecycle_tick", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_repeated_arrival_alerts", return_value=None),
        patch("app.services.simulation.lifecycle_runner.process_appointment_workflow_tick", return_value=None),
    ):
        asyncio.run(run_single_simulation_tick(db_session, session))

    db_session.refresh(session)
    assert session.status == "paused"
    assert session.autonomous_closed_loop is False
    assert session.closed_loop_stop_reason == "upstream_quota_exhausted"
    assert session.closed_loop_cycles_used == 0
    assert (
        db_session.query(SimulationRepairIncident)
        .filter_by(tenant_id=sandbox.id)
        .count()
        == 0
    )
