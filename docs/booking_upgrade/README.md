# Booking Engine & Lifecycle Upgrade (`docs/booking_upgrade/`)

## 1. Purpose & Scope

This module documents the architecture, baseline state, requirements traceability, open owner policy decisions, and phased implementation plans for the **FastAPI Bookings Master Upgrade**.

**In Scope:**
- Consolidating all booking creation, rescheduling, status-transition, and cancellation writers onto a canonical `BookingCommandService` with deterministic lock ordering (`Provider -> Resource(s) -> Booking`), optimistic concurrency (`version`), and unified state-machine enforcement (`app/core/state_machine.py`).
- Reconciling `BookingSlotAllocation`, `BookingResourceAllocation`, `AppointmentWorkflowCase`, `SmsArrivalSession`, `OutboxEvent`, and itinerary recalculation inside a single database transaction.
- Hardening worker topology (`app/worker.py`, `docker-compose.prod.yml`, `app/main.py` lifespan loops), outbox dispatch, SMS/arrival pipelines, and PostgreSQL concurrency verification.
- Tracking remediation items `R-01` through `R-18`, acceptance tests `T-01` through `T-60`, and Spec Sections 2–13 across Phases 1–8.

**Out of Scope:**
- Modifying Chatwoot as a booking source of truth (FastAPI Bookings remains authoritative).
- Unapproved payment/refund provider integrations or live customer SMS dispatch during testing.
- Broadening legacy reference ports beyond the approved Business Assistant allowlist.

## 2. Architecture & Key Files

| Document | Responsibility |
| :--- | :--- |
| [README.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/README.md) | Rule 10 living-documentation entrypoint for the booking upgrade programme. |
| [CURRENT_STATE_AND_CALL_GRAPH.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/CURRENT_STATE_AND_CALL_GRAPH.md) | Verified baseline (`main` @ `4a9682c4128f3fc559708bb02b50c957f690bdae`, Alembic `r3b4c5d6e723`), worker topology, 9 booking writers, and SMS/arrival/outbox call graphs. |
| [RTM_AND_REMEDIATION_REGISTER.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/RTM_AND_REMEDIATION_REGISTER.md) | Traceability matrix mapping Spec Sections 2–13, `R-01`–`R-18`, and `T-01`–`T-60` to code, target phases (1–8), and verification methods. |
| [POLICY_DECISION_LOG.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/POLICY_DECISION_LOG.md) | Register of the 10 owner policy decisions (Spec Section 18.1): `9 APPROVED` (`PD-01`, `PD-03`, `PD-04`–`PD-10`) and `PD-02 OPEN — AWAITING OWNER CONFIRMATION`. |
| [PHASE1_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE1_IMPLEMENTATION_PLAN.md) | Engineer-ready blueprint for Phase 1: additive Alembic migration, `BookingCommandService`, writer migration sequence, allowlist, and rollback plan. |
| [PHASE2_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE2_IMPLEMENTATION_PLAN.md) | Engineer-ready blueprint for Phase 2: Alembic `t5d6e7f8a925`, `communication_arbiter.py`, transactional confirmation SMS (`R-08`), delivery-aware alert closure (`R-12`), and outbox parity (`R-18`). |
| [PHASE2_PLAN_AUDIT.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE2_PLAN_AUDIT.md) | Level 1 & Level 2 plan audit verdicts and incorporated findings for Phase 2. |
| [PHASE3_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE3_IMPLEMENTATION_PLAN.md) | Engineer-ready blueprint for Phase 3: Alembic `u6e7f8a9b026`, tenant-local date resolution (`R-05`), persisted `ignore_buffers` (`R-06`), read-only `schedule_projection_service.py` (`R-10`), `WEB_ARRIVAL_ALERT_LOOP_ENABLED` + `generic-outbox-worker` (`R-14`), and savepoint-safe `NO_SHOW`-excluding itinerary recalculation (`R-16`). |
| [PHASE3_PLAN_AUDIT.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE3_PLAN_AUDIT.md) | Level 1 & Level 2 plan audit verdicts and incorporated findings for Phase 3. |
| [PHASE4_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE4_IMPLEMENTATION_PLAN.md) | Engineer-ready blueprint for Phase 4: Alembic `v7f8a9b0c127`, versioned `BookingOperationsPolicy`, multi-booking `DisruptionCase` engine, read-only preview, swap-safe commit, and `/api/admin/booking-operations/*` router. |
| [PHASE4_PLAN_AUDIT.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE4_PLAN_AUDIT.md) | Level 1 & Level 2 plan audit verdicts and incorporated findings for Phase 4. |
| [PHASE5_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE5_IMPLEMENTATION_PLAN.md) | Engineer-ready blueprint for Phase 5: Alembic `w8a9b0c1d228`, `ClientCommitment` ledger, autonomous/operator negotiation, `R-15` no-show escalation, and `R-17` arrival row-lock parity. |
| [PHASE5_PLAN_AUDIT.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE5_PLAN_AUDIT.md) | Level 1 & Level 2 plan audit verdicts and incorporated findings for Phase 5. |
| [PHASE6_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE6_IMPLEMENTATION_PLAN.md) | Engineer-ready blueprint for Phase 6: Alembic `x9b0c1d2e329`, `BookingLifecycleCorrection`, `R-07` `_effective_room_end` & alert suppression, and `OperatorScheduledAction` (`R-13`, `R-14`). |
| [PHASE6_PLAN_AUDIT.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE6_PLAN_AUDIT.md) | Level 1 & Level 2 plan audit verdicts and incorporated findings for Phase 6. |
| [PHASE7_IMPLEMENTATION_PLAN.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE7_IMPLEMENTATION_PLAN.md) | Engineer-ready blueprint for Phase 7: Native Operator Settings (21-field policy), Disruptions & Scheduled Actions UI, and 5 Business Assistant `booking_operations` tools. |
| [PHASE7_PLAN_AUDIT.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE7_PLAN_AUDIT.md) | Level 1 & Level 2 plan audit verdicts and incorporated findings for Phase 7. |
| [PHASE0_PLAN_AUDIT.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/PHASE0_PLAN_AUDIT.md) | Level 1 & Level 2 plan audit verdicts, Phase 0 deliverable inspection, and pre-coding policy gates. |
| [FINAL_HARD_GATE_AUDIT.md](file:///f:/Projects/fastapi_bookings/docs/booking_upgrade/FINAL_HARD_GATE_AUDIT.md) | Independent Final 13-Gate Hard-Gate Audit report (`0 FAIL`, `7 PASS`, `6 PASS WITH LIMITATIONS`), verification evidence, and follow-up items. |

## 3. Setup, Configuration & Dependencies

- **Python Runtime**: `.venv\Scripts\python.exe` (FastAPI, SQLAlchemy, Alembic, Pytest).
- **Database Engines**:
  - Production (`docker-compose.prod.yml`): PostgreSQL 16 + `pgvector` (`pgvector/pgvector:pg16`) and Redis 7 (`redis:7-alpine`).
  - Local Test Harness (`tests/conftest.py`): Isolated per-process SQLite database (`sqlite:///.../application.db`).
- **Alembic Baseline**: Head revision `x9b0c1d2e329` (`booking_lifecycle_corrections` and `operator_scheduled_actions` off `w8a9b0c1d228`). Empty-database bootstrap in `alembic/env.py` uses `Base.metadata.create_all()` plus legacy object revisions (`j1k2m3n4p5q6`, `i5f6a7b8c905`, `j6a7b8c9d006`, `k7b8c9d0e107`).
- **Key Environment Variables**: `DATABASE_URL`, `ASYNC_DATABASE_URL`, `REDIS_URL`, `SECRET_KEY`, `OUTBOX_MAX_RETRIES`, `OUTBOX_POLL_INTERVAL`, `OUTBOX_SHUTDOWN_GRACE_SECONDS`, `CURATOR_WORKER_ENABLED`, `WEB_ARRIVAL_ALERT_LOOP_ENABLED` (default `False`).

## 4. Core Workflows & Contracts

1. **Booking Lifecycle Mutation Contract (Target Phase 1)**:
   - Every booking write enters through `BookingCommandService` (`app/services/booking/booking_command_service.py`).
   - Deterministic lock order: `Provider` (`FOR UPDATE`, ascending `id`) -> `Resource` rows (`FOR UPDATE`, ascending `id`) -> `Booking` (`FOR UPDATE`).
   - Optimistic concurrency: optional/required `expected_version` check against `bookings.version`, returning HTTP `409 Conflict` on mismatch.
   - State transitions validated exclusively via `app/core/state_machine.py:is_valid_transition`.
   - Atomic transaction reconciles `BookingSlotAllocation`, `BookingResourceAllocation`, `AppointmentWorkflowCase`, `SmsArrivalSession`, `OutboxEvent`, and provider itinerary before `commit()`.
2. **Outbound & Arrival Dispatch**:
   - Domain events (`booking.*`) enqueue `OutboxEvent` and `WebhookDelivery` snapshots via `app/services/outbox_service.py:create_outbox_event`.
   - SMS notifications enqueue `SmsMessage` + `SmsOutboundJob` via `app/services/sms/outbound_service.py:enqueue_outbound_message_transactional` (atomically inside booking transactions with `commit=False, raise_on_error=True` for confirmation SMS), are gated at dispatch time by `app/services/sms/communication_arbiter.py:evaluate_outbound_dispatch`, and are dispatched by `sms-worker` with `next_attempt_at` / `lease_expires_at` parity and `reconcile_workflow_confirmation_notice` alert closure.

## 5. Data Safety & Isolation

- **Multi-Tenant Isolation**: Every booking, provider, resource, slot allocation, arrival session, and outbox query must filter by `tenant_id` (and `provider_id` where role-scoped).
- **Concurrency & Idempotency**:
  - Slot double-booking is prevented by `Provider` row lock plus `BookingSlotAllocation` unique constraint (`uq_provider_slot_allocation`) and `bookings` partial unique index (`uq_active_bookings`).
  - Idempotency keys (`uq_tenant_booking_idempotency`, `uq_outbox_events_idempotency_key`, `SmsMessage.client_request_id`) prevent duplicate mutations on retries.
- **PII & Secrets**: Worker logs scrub PII via `app/services/curation/pii_scrubber.py:scrub_pii`. Outbox error codes are structural uppercase tokens (`ck_outbox_events_error_code`).

## 6. Known Issues, Edge Cases & Outstanding Work

- **9 Fragmented Booking Writers (Migrated in Phase 1B)**: All 9 booking writers (`app/services/sms/booking_facade.py`, `app/api/routers/bookings.py`, `app/api/routers/public_bookings.py`, `app/api/routers/booking_forms.py`, `app/api/routers/client_portal.py`, `app/api/routers/public_arrival.py`, `app/services/booking/appointment_workflow_service.py`, `app/services/booking/conversational_booking_service.py`, and `app/api/routers/checkout.py`) have been migrated to delegate core booking mutations to `BookingCommandService`, resolving `R-09` (no-show slot release and workflow/arrival reconciliation) and `checkout_commit` slot/outbox parity.
- **Shared Resource Race (Resolved - `R-05`)**: `app/services/resource_service.py:lock_resources_for_service` locks `Resource` rows ascending (`FOR UPDATE`) inside `BookingCommandService`, verified under PostgreSQL 16 contention (`T-02`).
- **Worker Topology Gaps (Resolved in Phase 3 - `R-14`)**: `docker-compose.prod.yml` now includes `generic-outbox-worker` (`python -m app.worker generic`), and `app/main.py` gates `start_arrival_alert_worker_loop` behind `settings.WEB_ARRIVAL_ALERT_LOOP_ENABLED` (default `False`).
- **PostgreSQL Parity Suite (`R-17`, `R-18`)**: Default `tests/conftest.py` uses SQLite when `PHASE8_PG_DATABASE_URL` is unset; opt-in PostgreSQL 16 verification (`tests/test_phase8_postgres_concurrency_and_e2e.py`) exercises real `FOR UPDATE`, rollback, lease fencing, and full-day E2E against Alembic `head` (`x9b0c1d2e329`).
- **Open Policy Decisions**: `9` of `10` owner decisions (`PD-01`, `PD-03`, `PD-04`–`PD-10`) in `POLICY_DECISION_LOG.md` are `APPROVED`; `PD-02` (mandatory vs optional `expected_version` enforcement) remains `OPEN — AWAITING OWNER CONFIRMATION`.

## 7. Verification & Testing Commands

```powershell
# Verify Rule 10 living documentation compliance for this module
.\.venv\Scripts\python.exe scripts/verify_living_docs.py --path docs/booking_upgrade/README.md
# Run Phase 7 operator tools & regression suite
.\.venv\Scripts\python.exe -m pytest tests/test_phase7_operator_tools.py -v

# Verify Alembic head and migration tree
.\.venv\Scripts\python.exe -m alembic heads

# Run core booking & concurrency tests
.\.venv\Scripts\python.exe -m pytest tests/test_concurrency.py tests/test_bookings.py -v

# Run SMS & arrival lifecycle tests
.\.venv\Scripts\python.exe -m pytest tests/test_sms_booking_notifications.py tests/test_public_arrival.py -v

# Run Phase 5 negotiation & commitment ledger tests
.\.venv\Scripts\python.exe -m pytest tests/test_phase5_client_negotiation.py tests/test_phase4_disruption_engine.py -v

# Run Phase 6 lifecycle corrections & durable scheduled actions tests
.\.venv\Scripts\python.exe -m pytest tests/test_phase6_lifecycle_and_scheduled_actions.py -v

# Run Phase 8 PostgreSQL concurrency, rollback, lease-fencing & full-day E2E suite (requires PHASE8_PG_DATABASE_URL)
$env:PHASE8_PG_DATABASE_URL="postgresql://postgres:postgres@127.0.0.1:5434/fastapi_bookings_test_phase8"
.\.venv\Scripts\python.exe -m pytest tests/test_phase8_postgres_concurrency_and_e2e.py -v
```
