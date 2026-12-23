# Lifecycle Simulation Harness (`app/services/simulation/`)

## 1. Purpose & Scope

The `app/services/simulation/` package implements the backend engine for the **Lifecycle Simulation Harness** on **FastAPI Bookings**. It enables operators to clone a live tenant's static operational configuration into an isolated sandbox tenant (`Tenant.is_sandbox = True`) and run continuous, accelerated, LLM-driven end-to-end customer lifecycle simulations (inbound SMS inquiry, AI dialogue, two-stage conversational booking, scheduled reminders, contactless arrival check-in, late-client monitoring, cancellations, and reschedules) without touching real customers, real bookings, or external SMS carriers.

### What this module owns:
- **Idempotent Sandbox Cloning (`sandbox_cloner.py`)**: Clones static operational configuration (`TenantOperationalSettings`, `Location`, `Category`, `Provider`, `ProviderWorkDay`, `ProviderSpecialDay`, `Service`, `ServiceProvider`, `LocationService`, `AddOn`, `ServiceAddOn`, `SmsPromptProfile`, `CuratedMemory` including vector embeddings, `SmsKnowledgeEntry`, `MessageStyleExample`, `AiPhotoAsset`, `NotificationTemplate`, `ReminderRule`, and admin `User`), provisions a simulator-only `SmsAccount(transport_type="simulator")`, seeds unlimited sandbox `PlatformEntitlementGrant` overrides (`sms.enabled=true`, `sms.monthly_outbound_messages=1000000`), and initializes `SimulationSession`.
- **FK-Safe Sandbox Reset (`sandbox_reset.py`)**: Deletes all mutable lifecycle rows for an `is_sandbox=True` tenant in strict foreign-key order (compatible with PostgreSQL and SQLite `PRAGMA foreign_keys=ON`), clears `FakeTransportAdapter.sent_messages`, and resets `SimulationSession` counters and virtual clock while preserving cloned static fixtures.
- **Continuous LLM Lifecycle Runner (`lifecycle_runner.py`)**: Advances `SimulationSession.virtual_now` under an atomic conditional DB tick lease (`tick_locked_until`, `tick_lease_token`), spawns ACMA fictional-range AU mobile personas (`+61491570001`–`+61491570999`) via `generate_bootcamp_persona_reply`, injects inbound SMS through `process_inbound_webhook`, drives all real backend lifecycle workers scoped to the sandbox tenant inside `virtual_clock_context`, and logs structured milestones and fail-closed errors to `simulation_events`.

### What this module deliberately avoids:
- Never copies live `Client`, `Booking`, `SmsMessage`, `SmsConversation`, `SmsArrivalSession`, `Payment`, or external carrier/Chatwoot credentials into a sandbox tenant.
- Never sends live SMS or external HTTP carrier traffic (strictly bound to `FakeTransportAdapter` / `transport_type="simulator"`).
- Never substitutes template prose or fake replies when OpenAI or a backend lifecycle stage fails (fail-closed: real errors are recorded in `simulation_events` and `SimulationSession.total_errors`).

---

## 2. Architecture & Key Files

```text
app/services/simulation/
├── __init__.py          # Public package exports (cloner, reset, runner, lease helpers)
├── sandbox_cloner.py    # clone_tenant_to_sandbox() & compute_next_business_day_0900_utc()
├── sandbox_reset.py     # reset_sandbox_tenant() & SandboxResetConflictError
├── lifecycle_runner.py  # Atomic DB lease, run_single_simulation_tick(), step_simulation(), start_simulation_runner_loop()
└── README.md            # Authoritative module documentation (Rule 10)
```

Related integration surfaces:
- `app/core/clock.py`: Tenant-scoped `tenant_now()`, `virtual_clock_context()`, `bind_request_sandbox_clock()`, and `reset_request_sandbox_clock()`.
- `app/models/simulation.py`: `SimulationSession`, `SimulationActor`, and `SimulationEvent` ORM models (migration `o0e1f2a3b420`).
- `app/schemas/simulation.py`: Pydantic v2 request/response schemas aligned 1:1 with `frontend/src/lib/simulation-api.ts`.
- `app/api/routers/simulation.py`: 7 admin endpoints under `/api/admin/simulation/*`.
- `scripts/clone_sandbox_tenant.py`: CLI wrapper around `clone_tenant_to_sandbox`.

---

## 3. Setup, Configuration & Dependencies

Configured in `app/core/config.py` and `.env.example`:
- `SIMULATION_RUNNER_ENABLED` (default `true`): Enables the background `start_simulation_runner_loop` in `app/main.py::app_lifespan` (always skipped under `PYTEST_CURRENT_TEST`).
- `SIMULATION_RUNNER_POLL_SECONDS` (default `2.0`, range `0.5`–`30.0`): Wall-clock polling interval for active `running` sandbox sessions.
- `SIMULATION_MAX_STEP_SIM_SECONDS` (default `300`, range `30`–`900`): Maximum simulated seconds advanced per background tick (caps virtual jump at 5 simulated minutes by default).
- `OPENAI_API_KEY`: Required at runtime for real LLM persona replies and SMS AI orchestration; missing keys fail closed and surface in `simulation_events`.

CLI usage to provision a sandbox tenant from a live tenant:
```powershell
.\.venv\Scripts\python.exe scripts/clone_sandbox_tenant.py --source tori --target tori-sim --name "Tori (Simulation Sandbox)"
```

---

## 4. Core Workflows & Contracts

1. **Atomic Conditional DB Tick Lease**:
   - `acquire_simulation_lease(db, session_id)` executes a conditional `UPDATE simulation_sessions SET tick_locked_until=..., tick_lease_token=... WHERE id=:id AND (tick_locked_until IS NULL OR tick_locked_until <= :now)` with `synchronize_session=False`.
   - Prevents overlapping ticks across multiple Uvicorn workers and returns `409 Conflict` from `POST /api/admin/simulation/step` and `POST /api/admin/simulation/reset` while a tick is in flight.
2. **LLM Clock-Pause Semantics**:
   - In `start_simulation_runner_loop`, `wall_delta` is derived from `SimulationSession.last_tick_at` (clamped to `<= 10.0s`), `virtual_now` is committed before LLM execution, and `last_tick_at` is updated after `run_single_simulation_tick` completes so OpenAI latency never inflates the subsequent virtual step.
3. **Deterministic Step Slicing (`step_simulation`)**:
   - Manual steps (`1`–`240` simulated minutes) are broken into `<= 5`-minute sub-ticks so booking reminders, arrival windows, and late-client follow-ups are evaluated at realistic granularity.
4. **End-to-End Real Lifecycle Execution**:
   - Inside `virtual_clock_context(vnow, tenant_id)`, each tick executes: synthetic actor spawning, `process_pending_sms_ai_jobs`, `process_pending_sms_outbound_jobs(..., run_subticks=False)`, `process_due_booking_reminders`, `process_arrival_lifecycle_tick`, `process_repeated_arrival_alerts`, `process_appointment_workflow_tick`, and behavioral actor progression (`on_time`, `late`, `very_late`, `cancel`, `reschedule`, `inquiry_only`).

---

## 5. Data Safety & Isolation

- **Strict Sandbox Guard**: `reset_sandbox_tenant` raises `PermissionError` and all mutating `/api/admin/simulation/*` endpoints return `403 Forbidden` if `tenant.is_sandbox` is `False`. `GET /api/admin/simulation/state` returns `200 {"is_sandbox": false, "session": null, "actors": [], "events": []}` on live tenants so browser polling produces zero 403 console errors.
- **Zero Production Worker Collision**: Global real-time background workers (`outbox_worker.py`, `ai_orchestrator.py`, `booking_notification_service.py`, `arrival_service.py`, `appointment_workflow_service.py`) support `exclude_sandbox=True` so production loops never race with sandbox virtual clocks.
- **Zero Live-Clock Contamination**: `app/core/clock.py` caches non-sandbox tenants for 30s with zero DB overhead and resets request ContextVars on every HTTP middleware teardown in `app/main.py`.
- **Fictional Phone Range**: Synthetic clients use only ACMA-reserved Australian drama numbers (`+61491570001`–`+61491570999`).

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **Phase 2 Continuity**: `SimulationSession.run_epoch` and `SimulationSession.seed_value` are persisted in Phase 1 to support Phase 2 checkpoints, rewind, and deterministic client-turn replay without destructive schema changes.
- **ACMA Pool Cap**: Each simulation run epoch supports up to 999 unique synthetic phone numbers (`+61491570001`–`+61491570999`); resetting the sandbox clears prior actors and starts a fresh epoch.
- **Live OpenAI Dependency**: Running continuous simulation ticks requires a valid `OPENAI_API_KEY`; without one, persona spawning and AI replies fail closed and log `level="error"` events.

---

## 7. Verification & Testing Commands

```powershell
# 1. Verify single Alembic head including simulation harness tables
.\.venv\Scripts\python.exe -m alembic heads

# 2. Run Phase 1 Lifecycle Simulation Harness test suite
.\.venv\Scripts\python.exe -m pytest tests/test_simulation_harness_phase1.py -v

# 3. Verify Rule 10 living documentation compliance
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path app/services/simulation/README.md
```
