# Lifecycle Simulation Harness (`app/services/simulation/`)

## 1. Purpose & Scope

The `app/services/simulation/` package implements the backend engine for the **Lifecycle Simulation Harness** on **FastAPI Bookings**. It enables operators to clone a live tenant's static operational configuration into an isolated sandbox tenant (`Tenant.is_sandbox = True`), run continuous accelerated LLM-driven customer lifecycle simulations, save automatic and manual point-in-time checkpoints, transactionally rewind all 43 mutable lifecycle tables, and deterministically replay recorded synthetic customer turns without touching real customers, real bookings, or external SMS carriers.

### What this module owns:
- **Idempotent Sandbox Cloning (`sandbox_cloner.py`)**: Clones static operational configuration (`TenantOperationalSettings`, `Location`, `Category`, `Provider`, `ProviderWorkDay`, `ProviderSpecialDay`, `Service`, `ServiceProvider`, `LocationService`, `AddOn`, `ServiceAddOn`, `SmsPromptProfile`, `CuratedMemory` including vector embeddings, `SmsKnowledgeEntry`, `MessageStyleExample`, `AiPhotoAsset`, `NotificationTemplate`, `ReminderRule`, and admin `User`), provisions a simulator-only `SmsAccount(transport_type="simulator")`, seeds unlimited sandbox `PlatformEntitlementGrant` overrides (`sms.enabled=true`, `sms.monthly_outbound_messages=1000000`), and initializes `SimulationSession`.
- **FK-Safe Sandbox Reset (`sandbox_reset.py`)**: Exposes shared `clear_mutable_sandbox_tables(db, tenant_id)` deleting all 43 mutable lifecycle tables (including `InvoiceLine`, `Tip`, and `WebhookDelivery`) in strict child-to-parent foreign-key order (compatible with PostgreSQL and SQLite `PRAGMA foreign_keys=ON`), while nulling `simulation_repair_incidents.trigger_event_id` before deleting `simulation_events` so `simulation_repair_incidents`, `simulation_checkpoints`, admin `DeviceToken` rows (`client_id IS NULL`), and cloned static fixtures are preserved. `reset_sandbox_tenant()` also resets Phase 2 session replay fields (`replay_recorded_turns`, `replay_script_json`, `last_checkpoint_virtual_at`) and Phase 3 closed-loop run state (`autonomous_closed_loop`, `closed_loop_started_at`, `closed_loop_cycles_used`, `closed_loop_stop_reason`) while preserving `last_watcher_heartbeat_at` and all `simulation_repair_incidents` rows.
- **Checkpoints, Transactional Rewind & Replay Harvesting (`checkpoint_service.py`)**: Captures `zlib+b64:` compressed snapshots (capped at `MAX_SNAPSHOT_COMPRESSED_BYTES = 16 MiB`) across all 43 mutable tables in verified 6-tier `RESTORE_ORDER` plus full `SimulationSession` state (excluding live closed-loop control columns so rewind never resets budgets or watcher heartbeat), enforces rolling retention (`max_checkpoints`, pruning `auto` first while protecting checkpoints referenced by `pending`/`in_progress` `SimulationRepairIncident` rows), restores all 43 tables atomically (supporting `check_lease=False` when invoked under an already-held lease by `rewind_and_resume_after_fix`), and harvests recorded customer turns keyed by ACMA phone before rewind.
- **Autonomous Closed-Loop Repair (`repair_service.py`)**: Enforces hard wall-clock (`closed_loop_max_minutes`, `5..240`) and cycle (`closed_loop_max_cycles`, `1..20`) caps at tick start, before incident creation, and before resume; detects hard upstream LLM billing/credit exhaustion via `is_upstream_quota_exhausted_error()` (excluding transient TPM/RPM rate limits) to pause closed-loop cleanly (`closed_loop_stop_reason = "upstream_quota_exhausted"`) without opening a repair incident or consuming a repair cycle; computes normalized SHA-256 error fingerprints with active (`pending`/`in_progress`) deduplication and run-scoped 10-minute terminal (`failed`/`fixed`/`skipped`) cooldown (`created_at >= max(cooldown_cutoff, closed_loop_started_at)` so a fresh closed-loop run is never blocked by a prior run's terminal incident); captures `kind="pre_error"` checkpoints cleanly *before* recording the error event so rewinds land pre-failure; manages atomic conditional `claim_next_pending_incident` leases (`rowcount == 1`), heartbeat lease extension, `claim_token` enforcement on watcher PATCHes, and fail-closed `rewind_and_resume_after_fix` (requiring `status="fixed"` + `verification_status="verified"` under `acquire_simulation_lease`).
- **Continuous LLM Lifecycle Runner (`lifecycle_runner.py`)**: Advances `SimulationSession.virtual_now` under an atomic conditional DB tick lease (`tick_locked_until`, `tick_lease_token`, with rollback-safe release in `release_simulation_lease`), spawns ACMA fictional-range AU mobile personas (`+61491570001`–`+61491570999`) including the `early` behavior profile (`10–20m` before `booking.start_time`, default weight `15` in `DEFAULT_BEHAVIOR_WEIGHTS`) via `generate_bootcamp_persona_reply` with deterministic shuffled full-cycle service mixing across **all** active tenant services (ordered by `Service.id`, seeded by `seed_value` + `run_epoch` + spawn counter, with per-service in-call/out-call mode and active `ServiceAddOn`/`AddOn` sampling persisted in `actor.metadata_json["target_service"]` and injected into both initial inquiries and follow-up/reschedule turns so actors stay consistent instead of defaulting to `services[0]`; pre-fetching services on the main thread so `db` is never passed across `asyncio.to_thread`), checks actors in through the real inbound SMS webhook (`process_inbound_webhook` + fail-closed assertion that `SmsArrivalSession.arrived_at` was set), drives the toggleable sandbox-only **Simulated Provider Auto-Pilot** (`_run_simulated_provider_actions`, gated by `SimulationSession.simulate_provider_actions` and `Tenant.is_sandbox` `PermissionError` guard: acknowledge -> slot 0 delay update if room busy -> slot 3 room details once room free -> booking-end warning ack & session close), handles Phase B **Provider Overrun Delay Replies** (detecting active `provider_overrun_delay` `AppointmentWorkflowCase` rows on `booking_confirmed`/`reminded`/`en_route`/`arrived` actors before late-profile checks, routing natural replies via the `overrun_delay_reply` scenario, and syncing `actor.next_action_at` via `_sync_actor_next_action_for_reschedule` / `synced_booking_start_time` when bookings shift forward), injects `PRE_ARRIVAL_TIMING_CONSTRAINT` into pre-arrival / post-booking persona scenarios (checking `_minutes_until_actor_booking` so actors whose booking is >30 minutes away wrap up politely instead of claiming to be "5 minutes away" or "outside" prematurely), transitions `inquiring` actors whose linked `SmsConversation.state == "needs-review"` to `abandoned` with a `SimulationEvent(level="warn", category="inbound_sms", ...)` so escalated threads free concurrency slots, tracks reschedule booking transitions (`prev_booking_id` / `prev_start_time`) so rescheduled actors advance cleanly to arrival, always records synthetic customer turns into `actor.metadata_json["recorded_turns"]`, deterministically replays recorded turns when `replay_recorded_turns=True`, drives all real backend lifecycle workers scoped to the sandbox tenant inside `virtual_clock_context`, and invokes `maybe_create_auto_checkpoint()` under isolated error handling.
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
├── repair_service.py      # Closed-loop limits, fingerprinting, pre_error incident creation, atomic claim lease, rewind-and-resume
├── lifecycle_runner.py    # Atomic DB lease, turn recording/replay, run_single_simulation_tick(), step_simulation(), runner loop
└── README.md              # Authoritative module documentation (Rule 10)
```

Related integration surfaces:
- `app/core/clock.py`: Tenant-scoped `tenant_now()`, `virtual_clock_context()`, `bind_request_sandbox_clock()`, and `reset_request_sandbox_clock()`.
- `app/models/simulation.py`: `SimulationSession`, `SimulationActor`, `SimulationEvent`, `SimulationCheckpoint`, and `SimulationRepairIncident` ORM models (migrations `o0e1f2a3b420`, `p1f2a3b4c521`, `q2a3b4c5d622`, & `r3b4c5d6e723` adding `simulate_provider_actions`).
- `app/schemas/simulation.py`: Pydantic v2 request/response schemas aligned 1:1 with `frontend/src/lib/simulation-api.ts`.
- `app/api/routers/simulation.py`: 16 endpoints under `/api/admin/simulation/*` (7 Phase 1 + 4 Phase 2 checkpoint/rewind + 5 Phase 3 watcher/incident endpoints).
- `scripts/clone_sandbox_tenant.py`: CLI wrapper around `clone_tenant_to_sandbox`.
- `scripts/closed_loop_watcher.py` & `scripts/start_closed_loop_watcher.ps1`: Local Windows fail-closed repair watcher using isolated ephemeral git worktrees and `codex exec` + `codex exec review`.

---

## 3. Setup, Configuration & Dependencies

Configured in `app/core/config.py` and `.env.example`:
- `SIMULATION_RUNNER_ENABLED` (default `true`): Enables the background `start_simulation_runner_loop` in `app/main.py::app_lifespan` (always skipped under `PYTEST_CURRENT_TEST`).
- `SIMULATION_RUNNER_POLL_SECONDS` (default `2.0`, range `0.5`–`30.0`): Wall-clock polling interval for active `running` sandbox sessions.
- `SIMULATION_MAX_STEP_SIM_SECONDS` (default `300`, range `30`–`900`): Maximum simulated seconds advanced per background tick (caps virtual jump at 5 simulated minutes by default).
- `SIMULATION_WATCHER_TOKEN` (default `""`, fail-closed if empty): Shared secret header (`X-Simulation-Watcher-Token`) authenticating the local Windows repair watcher exclusively on sandbox tenants and strictly limited to the 5 watcher/incident endpoints (`/watcher/heartbeat`, `GET /incidents`, `POST /incidents/claim-next`, `PATCH /incidents/{id}`, `POST /incidents/{id}/rewind-and-resume`).
- `OPENAI_API_KEY`: Required at runtime for real LLM persona replies and SMS AI orchestration; missing keys fail closed and surface in `simulation_events`.
- Per-session Phase 2, Phase 3 & Phase A settings (`SimulationSession`): `auto_checkpoint_interval_sim_minutes` (default `30`, `0` disables), `max_checkpoints` (default `20`), `replay_recorded_turns` (default `False`), `autonomous_closed_loop` (default `False`), `closed_loop_max_minutes` (`5..240`, default `60`), `closed_loop_max_cycles` (`1..20`, default `5`), `simulate_provider_actions` (default `True`, toggled via `PATCH /api/admin/simulation/config` and `POST /api/admin/simulation/start`).

CLI usage to provision a sandbox tenant from a live tenant:
```powershell
.\.venv\Scripts\python.exe scripts/clone_sandbox_tenant.py --source tori --target tori-sim --name "Tori (Simulation Sandbox)"
```

CLI usage to launch the local Windows closed-loop repair watcher (auto-loads `SIMULATION_WATCHER_TOKEN` and any unset overrides from `%USERPROFILE%\.fastapi_bookings_watcher.env` without echoing secrets, defaults `SIMULATION_BASE_URL` to `https://tori-sim.passistant.biz` and `ORACLE_DEPLOY_CMD` to the Alembic-free `cmd.exe` `git archive | ssh ... docker compose up -d --build` command, and passes extra CLI flags such as `--once`, `--dry-run`, or `--check-env` through to `scripts/closed_loop_watcher.py`):
```powershell
.\scripts\start_closed_loop_watcher.ps1
# Single-cycle dry-run smoke check:
.\scripts\start_closed_loop_watcher.ps1 --once --dry-run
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
6. **Autonomous Closed-Loop Repair Lifecycle**:
   - `_poll_running_sessions_once()` checks `enforce_closed_loop_limits()` *before* advancing `virtual_now`.
   - On any tick stage error while `autonomous_closed_loop=True` — including newly emitted tenant-scoped `SmsConversationEvent(type="ai_orchestration_failed")` rows detected immediately after the `sms_ai_jobs` stage (enriching `error_details_json` and `error_summary` with sanitized `executed_tools` and `turn_count` while keeping `error_fingerprint` normalized on `ai_orchestration_failed ({reason})` for stable deduplication, and leaving legitimate human handoffs such as `ai_handoff_required` and `booking_escalation_required` untouched) — rolls back the failed stage, checks hard limits and fingerprint cooldown, captures `kind="pre_error"` checkpoint *before* calling `_record_error()`, flushes `trigger_event.id`, inserts `SimulationRepairIncident(status="pending")`, pauses the session, increments `closed_loop_cycles_used`, commits once, and immediately aborts the tick (skipping remaining stages and `maybe_create_auto_checkpoint`).
   - Local watcher (`scripts/closed_loop_watcher.py`) sends heartbeats every 20s (extending active incident leases), claims incidents atomically via `POST /incidents/claim-next`, fetches `origin/main` with a 180s timeout and 1 retry on transient failure (`_fetch_origin_main`), runs `codex exec -m <model> -c model_reasoning_effort="medium"` (900s timeout, with concise repo-layout pointers in the repair prompt) + `pytest` + `verify_living_docs.py` + `codex exec review --uncommitted -m <model> -c model_reasoning_effort="medium"` (default `DEFAULT_CODEX_MODEL = "gpt-5.6-luna"`, `DEFAULT_CODEX_REASONING_EFFORT = "medium"`, overridable via `CODEX_MODEL` / `CODEX_REASONING_EFFORT`) inside an isolated ephemeral git worktree (`git -c core.longpaths=true worktree add --quiet --detach`, 300s timeout, with tail-preserving `failure_reason` truncation), enforces a strict backend-only path allowlist, commits & pushes `HEAD:refs/heads/main`, deploys backend containers without `alembic upgrade head`, verifies both `GET /ready` (200) and `POST /watcher/heartbeat` (200), marks the incident `fixed` + `verified`, and calls `POST /incidents/{id}/rewind-and-resume`.

---

## 5. Data Safety & Isolation

- **Strict Sandbox Guard**: `reset_sandbox_tenant`, `create_checkpoint`, `rewind_to_checkpoint`, `delete_checkpoint`, and `rewind_and_resume_after_fix` raise `PermissionError` and all mutating `/api/admin/simulation/*` endpoints return `403 Forbidden` if `tenant.is_sandbox` is `False`. Watcher token auth (`X-Simulation-Watcher-Token`) is restricted strictly to the 5 watcher/incident endpoints, fails closed with `401` if `SIMULATION_WATCHER_TOKEN` is empty or mismatched, and returns `403` on non-sandbox tenants (including `GET /incidents`). Admin JWT requests to `GET /api/admin/simulation/state`, `GET /checkpoints`, and `GET /incidents` return empty/safe `200` payloads on live tenants so browser polling produces zero 403 console errors.
- **Snapshot Payload Redaction**: `GET /api/admin/simulation/checkpoints` and `POST /api/admin/simulation/checkpoints` return metadata only (`SimulationCheckpointResponse`) and never serialize `snapshot_json`.
- **Zero Production Worker Collision**: Global real-time background workers (`outbox_worker.py`, `ai_orchestrator.py`, `booking_notification_service.py`, `arrival_service.py`, `appointment_workflow_service.py`) support `exclude_sandbox=True` so production loops never race with sandbox virtual clocks.
- **Zero Live-Clock Contamination**: `app/core/clock.py` caches non-sandbox tenants for 30s with zero DB overhead and resets request ContextVars on every HTTP middleware teardown in `app/main.py`.
- **Fictional Phone Range**: Synthetic clients use only ACMA-reserved Australian drama numbers (`+61491570001`–`+61491570999`).

---

## 6. Known Issues, Edge Cases & Outstanding Work

- **ACMA Pool Cap**: Each simulation run epoch supports up to 999 unique synthetic phone numbers (`+61491570001`–`+61491570999`); resetting the sandbox clears prior actors and starts a fresh epoch while preserving saved checkpoints.
- **Snapshot Size Cap**: Compressed snapshots exceeding `16 MiB` (`MAX_SNAPSHOT_COMPRESSED_BYTES`) fail closed (`413` on manual checkpoint; `auto_checkpoint` error event on auto-checkpoint) rather than bloating database rows.
- **Live OpenAI Dependency**: Non-replayed simulation turns require a valid `OPENAI_API_KEY`; without one, persona spawning and AI replies fail closed and log `level="error"` events.
- **Autonomous Watcher Scope**: `scripts/closed_loop_watcher.py` intentionally restricts autonomous edits to backend code (`app/**`, `tests/**`, touched module `README.md`) and omits `alembic upgrade head` from autonomous deploys; frontend defects and schema migrations remain human-approved and human-deployed.

---

## 7. Verification & Testing Commands

```powershell
# 1. Verify single Alembic head including Phase 3 simulation_repair_incidents
.\.venv\Scripts\python.exe -m alembic heads

# 2. Run Phase 1 + Phase 2 + Phase 3 Lifecycle Simulation Harness, Phase B overlap juggling, and soak bugfix regression test suites
.\.venv\Scripts\python.exe -m pytest tests/test_phase_b_overlap_juggling.py tests/test_simulation_closed_loop.py tests/test_simulation_checkpoints_phase2.py tests/test_simulation_harness_phase1.py tests/test_soak_lifecycle_bugfixes.py -v

# 3. Verify Rule 10 living documentation compliance and watcher syntax
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path app/services/simulation/README.md
.\.venv\Scripts\python.exe -m py_compile scripts/closed_loop_watcher.py
```
