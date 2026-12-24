# Lifecycle Simulation Harness (`app/services/simulation/`)

## 1. Purpose & Scope

The `app/services/simulation/` package implements the backend engine for the **Lifecycle Simulation Harness** on **FastAPI Bookings**. It enables operators to clone a live tenant's static operational configuration into an isolated sandbox tenant (`Tenant.is_sandbox = True`), run continuous accelerated LLM-driven customer lifecycle simulations, save automatic and manual point-in-time checkpoints, transactionally rewind all 43 mutable lifecycle tables, and deterministically replay recorded synthetic customer turns without touching real customers, real bookings, or external SMS carriers.

### What this module owns:
- **Idempotent Sandbox Cloning (`sandbox_cloner.py`)**: Clones static operational configuration (`TenantOperationalSettings`, `Location`, `Category`, `Provider`, `ProviderWorkDay`, `ProviderSpecialDay`, `Service`, `ServiceProvider`, `LocationService`, `AddOn`, `ServiceAddOn`, `SmsPromptProfile`, `CuratedMemory` including vector embeddings, `SmsKnowledgeEntry`, `MessageStyleExample`, `AiPhotoAsset`, `NotificationTemplate`, `ReminderRule`, and admin `User`), provisions a simulator-only `SmsAccount(transport_type="simulator")`, seeds unlimited sandbox `PlatformEntitlementGrant` overrides (`sms.enabled=true`, `sms.monthly_outbound_messages=1000000`), and initializes `SimulationSession`.
- **FK-Safe Sandbox Reset (`sandbox_reset.py`)**: Exposes shared `clear_mutable_sandbox_tables(db, tenant_id)` deleting all 43 mutable lifecycle tables (including `InvoiceLine`, `Tip`, and `WebhookDelivery`) in strict child-to-parent foreign-key order (compatible with PostgreSQL and SQLite `PRAGMA foreign_keys=ON`), preserving `simulation_checkpoints`, admin `DeviceToken` rows (`client_id IS NULL`), and cloned static fixtures. `reset_sandbox_tenant()` also resets Phase 2 session replay fields (`replay_recorded_turns`, `replay_script_json`, `last_checkpoint_virtual_at`).
- **Checkpoints, Transactional Rewind & Replay Harvesting (`checkpoint_service.py`)**: Captures `zlib+b64:` compressed snapshots (capped at `MAX_SNAPSHOT_COMPRESSED_BYTES = 16 MiB`) across all 43 mutable tables in verified 6-tier `RESTORE_ORDER` plus full `SimulationSession` state, enforces rolling retention (`max_checkpoints`, pruning `auto` first), restores all 43 tables atomically (with 2-pass `sms_messages.parent_message_id` relinking and PostgreSQL `setval` sequence synchronization), and harvests recorded customer turns keyed by ACMA phone before rewind.
- **Continuous LLM Lifecycle Runner (`lifecycle_runner.py`)**: Advances `SimulationSession.virtual_now` under an atomic conditional DB tick lease (`tick_locked_until`, `tick_lease_token`, with rollback-safe release in `release_simulation_lease`), spawns ACMA fictional-range AU mobile personas (`+61491570001`–`+61491570999`) via `generate_bootcamp_persona_reply` (pre-fetching active service names on the main thread so `db` is never passed across `asyncio.to_thread`, passing `scenario["initial_prompt"]` on spawn and `seed=None` + `{"role": "persona"|"tori", "text": ...}` history on conversational/reschedule turns), transitions `inquiring` actors whose linked `SmsConversation.state == "needs-review"` to `abandoned` with a `SimulationEvent(level="warn", category="inbound_sms", ...)` so escalated threads free concurrency slots, tracks reschedule booking transitions (`prev_booking_id` / `prev_start_time`) so rescheduled actors advance cleanly to arrival, always records synthetic customer turns into `actor.metadata_json["recorded_turns"]`, deterministically replays recorded turns when `replay_recorded_turns=True`, drives all real backend lifecycle workers scoped to the sandbox tenant inside `virtual_clock_context`, and invokes `maybe_create_auto_checkpoint()` under isolated error handling.
- **Workday-Aware Sandbox Start Clock (`compute_next_business_day_0900_utc`)**: Queries active `ProviderWorkDay` rows for the sandbox tenant and starts at the next active workday's earliest `start_time` in `tenant.timezone` (clamped to `>= 09:00` local, converted to UTC), falling back to Mon–Fri `09:00` local only when no active `ProviderWorkDay` rows exist.

### What this module deliberately avoids:
- Never copies live `Client`, `Booking`, `SmsMessage`, `SmsConversation`, `SmsArrivalSession`, `Payment`, or external carrier/Chatwoot credentials into a sandbox tenant.
- Never sends live SMS or external HTTP carrier traffic (strictly bound to `FakeTransportAdapter` / `transport_type="simulator"`).
- Never substitutes template prose or fake replies when OpenAI, snapshot decoding, enum deserialization, or a backend lifecycle stage fails (fail-closed: real errors are raised as HTTP 4xx/5xx or recorded in `simulation_events` and `SimulationSession.total_errors`).

---

## 2. Architecture & Key Files

```text
app/services/simulation/
├── __init__.py            # Public package exports (cloner, reset, checkpoints, runner, lease helpers)
├── sandbox_cloner.py      # clone_tenant_to_sandbox() & compute_next_business_day_0900_utc()
├── sandbox_reset.py       # clear_mutable_sandbox_tables(), reset_sandbox_tenant(), SandboxResetConflictError
├── checkpoint_service.py  # create_checkpoint(), maybe_create_auto_checkpoint(), rewind_to_checkpoint(), list/delete_checkpoint()
├── lifecycle_runner.py    # Atomic DB lease, turn recording/replay, run_single_simulation_tick(), step_simulation(), runner loop
└── README.md              # Authoritative module documentation (Rule 10)
```

Related integration surfaces:
- `app/core/clock.py`: Tenant-scoped `tenant_now()`, `virtual_clock_context()`, `bind_request_sandbox_clock()`, and `reset_request_sandbox_clock()`.
- `app/models/simulation.py`: `SimulationSession`, `SimulationActor`, `SimulationEvent`, and `SimulationCheckpoint` ORM models (migrations `o0e1f2a3b420` & `p1f2a3b4c521`).
- `app/schemas/simulation.py`: Pydantic v2 request/response schemas aligned 1:1 with `frontend/src/lib/simulation-api.ts`.
- `app/api/routers/simulation.py`: 11 admin endpoints under `/api/admin/simulation/*` (7 Phase 1 + 4 Phase 2 checkpoint/rewind endpoints).
- `scripts/clone_sandbox_tenant.py`: CLI wrapper around `clone_tenant_to_sandbox`.

---

## 3. Setup, Configuration & Dependencies

Configured in `app/core/config.py` and `.env.example`:
- `SIMULATION_RUNNER_ENABLED` (default `true`): Enables the background `start_simulation_runner_loop` in `app/main.py::app_lifespan` (always skipped under `PYTEST_CURRENT_TEST`).
- `SIMULATION_RUNNER_POLL_SECONDS` (default `2.0`, range `0.5`–`30.0`): Wall-clock polling interval for active `running` sandbox sessions.
- `SIMULATION_MAX_STEP_SIM_SECONDS` (default `300`, range `30`–`900`): Maximum simulated seconds advanced per background tick (caps virtual jump at 5 simulated minutes by default).
- `OPENAI_API_KEY`: Required at runtime for real LLM persona replies and SMS AI orchestration; missing keys fail closed and surface in `simulation_events`.
- Per-session Phase 2 settings (`SimulationSession`): `auto_checkpoint_interval_sim_minutes` (default `30`, `0` disables), `max_checkpoints` (default `20`), `replay_recorded_turns` (default `False`).

CLI usage to provision a sandbox tenant from a live tenant:
```powershell
.\.venv\Scripts\python.exe scripts/clone_sandbox_tenant.py --source tori --target tori-sim --name "Tori (Simulation Sandbox)"
```

---

## 4. Core Workflows & Contracts

1. **Atomic Conditional DB Tick Lease**:
   - `acquire_simulation_lease(db, session_id)` executes a conditional `UPDATE simulation_sessions SET tick_locked_until=..., tick_lease_token=... WHERE id=:id AND (tick_locked_until IS NULL OR tick_locked_until <= :now)` with `synchronize_session=False`.
   - Prevents overlapping ticks across multiple Uvicorn workers and returns `409 Conflict` from `/step`, `/reset`, `POST /checkpoints`, and `POST /checkpoints/{id}/rewind` while a tick is in flight.
2. **LLM Clock-Pause Semantics**:
   - In `start_simulation_runner_loop`, `wall_delta` is derived from `SimulationSession.last_tick_at` (clamped to `<= 10.0s`), `virtual_now` is committed before LLM execution, and `last_tick_at` is updated after `run_single_simulation_tick` completes so OpenAI latency never inflates the subsequent virtual step.
3. **Deterministic Step Slicing (`step_simulation`)**:
   - Manual steps (`1`–`240` simulated minutes) are broken into `<= 5`-minute sub-ticks so booking reminders, arrival windows, and late-client follow-ups are evaluated at realistic granularity.
4. **Point-in-Time Checkpoints & Transactional Rewind**:
   - Snapshots serialize all 43 mutable tables in `RESTORE_ORDER` (handling `DateTime`, `Date`, `Time`, `Numeric`, `Enum` by value or member name, and `JSON`), compress with `zlib` + base64 (`zlib+b64:`), and enforce `MAX_SNAPSHOT_COMPRESSED_BYTES` (`16 MiB`, HTTP `413` on manual overflow).
   - Rewind validates the entire snapshot before mutating DB state, harvests recorded turns if `replay_recorded_turns=True`, clears all 43 mutable tables via `clear_mutable_sandbox_tables`, re-inserts rows with 2-pass `sms_messages.parent_message_id` relinking, synchronizes PostgreSQL sequences via `setval`, restores all snapshotted `session_state` fields while forcing `status="paused"`, and clears `FakeTransportAdapter.sent_messages`.
5. **Deterministic Client-Turn Replay**:
   - `_spawn_actor_if_due`, `_handle_conversational_reply`, and reschedule turns always append `{turn, intent, text}` to `actor.metadata_json["recorded_turns"]`. When `session.replay_recorded_turns` is `True`, matching recorded turns for an actor's ACMA phone are replayed verbatim without invoking OpenAI and logged with `details_json["replayed"] = True`.

---

## 5. Data Safety & Isolation

- **Strict Sandbox Guard**: `reset_sandbox_tenant`, `create_checkpoint`, `rewind_to_checkpoint`, and `delete_checkpoint` raise `PermissionError` and all mutating `/api/admin/simulation/*` endpoints return `403 Forbidden` if `tenant.is_sandbox` is `False`. `GET /api/admin/simulation/state` returns `200 {"is_sandbox": false, ...}` and `GET /api/admin/simulation/checkpoints` returns `200 {"checkpoints": []}` on live tenants so browser polling produces zero 403 console errors.
- **Snapshot Payload Redaction**: `GET /api/admin/simulation/checkpoints` and `POST /api/admin/simulation/checkpoints` return metadata only (`SimulationCheckpointResponse`) and never serialize `snapshot_json`.
- **Zero Production Worker Collision**: Global real-time background workers (`outbox_worker.py`, `ai_orchestrator.py`, `booking_notification_service.py`, `arrival_service.py`, `appointment_workflow_service.py`) support `exclude_sandbox=True` so production loops never race with sandbox virtual clocks.
- **Zero Live-Clock Contamination**: `app/core/clock.py` caches non-sandbox tenants for 30s with zero DB overhead and resets request ContextVars on every HTTP middleware teardown in `app/main.py`.
- **Fictional Phone Range**: Synthetic clients use only ACMA-reserved Australian drama numbers (`+61491570001`–`+61491570999`).

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **ACMA Pool Cap**: Each simulation run epoch supports up to 999 unique synthetic phone numbers (`+61491570001`–`+61491570999`); resetting the sandbox clears prior actors and starts a fresh epoch while preserving saved checkpoints.
- **Snapshot Size Cap**: Compressed snapshots exceeding `16 MiB` (`MAX_SNAPSHOT_COMPRESSED_BYTES`) fail closed (`413` on manual checkpoint; `auto_checkpoint` error event on auto-checkpoint) rather than bloating database rows.
- **Live OpenAI Dependency**: Non-replayed simulation turns require a valid `OPENAI_API_KEY`; without one, persona spawning and AI replies fail closed and log `level="error"` events.

---

## 7. Verification & Testing Commands

```powershell
# 1. Verify single Alembic head including Phase 2 simulation_checkpoints
.\.venv\Scripts\python.exe -m alembic heads

# 2. Run Phase 1 + Phase 2 Lifecycle Simulation Harness and soak bugfix regression test suites
.\.venv\Scripts\python.exe -m pytest tests/test_soak_lifecycle_bugfixes.py tests/test_simulation_checkpoints_phase2.py tests/test_simulation_harness_phase1.py -v

# 3. Verify Rule 10 living documentation compliance
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path app/services/simulation/README.md
```
