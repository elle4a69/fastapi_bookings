# Current State & Call Graph Baseline

## 1. Repository & Migration Baseline

- **Branch**: `main`
- **Baseline Commit**: `4a9682c4128f3fc559708bb02b50c957f690bdae`
- **Alembic Head**: `r3b4c5d6e723` (`outbox_safety_remediation`, `webhook_safety_remediation`)
- **Empty-DB Bootstrap (`alembic/env.py:65-85`)**: When `destination == "head"` and no user tables exist, `alembic/env.py` creates tables via `Base.metadata.create_all(bind=connection)` (with `CREATE EXTENSION IF NOT EXISTS vector` on PostgreSQL), executes legacy object revisions (`j1k2m3n4p5q6`, `i5f6a7b8c905`, `j6a7b8c9d006`, `k7b8c9d0e107`), and stamps `head`. Therefore, ORM models and Alembic migrations must stay strictly synchronized.

## 2. Worker Topology & Test Harness Gaps

### Production Docker Topology (`docker-compose.prod.yml`)
| Service | Command / Image | Role & Observations |
| :--- | :--- | :--- |
| `web` (`:24-75`) | `uvicorn app.main:app --host 0.0.0.0 --port 7080 --workers 4` | HTTP API + SSE. **Issue**: `app/main.py:229-240` spawns `start_arrival_alert_worker_loop(interval_seconds=60.0)` inside **each** of the 4 Uvicorn workers, producing 4 duplicate alert loops. |
| `sms-worker` (`:80-113`) | `python -m app.worker sms` | Runs `start_sms_outbox_worker` (`app/services/outbox_worker.py:506-521`) -> `process_pending_sms_outbound_jobs` (`app/services/sms/outbox_worker.py:193-647`), which also runs subticks for Android gateway reconciliation (`:565`), AI jobs (`:572`), `process_arrival_lifecycle_tick` (`:584`), bulk campaigns (`:595`), `process_due_booking_reminders` (`:614`), and `process_appointment_workflow_tick` (`:636`). |
| `arrival-stream-worker` (`:116-139`) | `python -m app.worker arrival-stream` | Runs `start_arrival_stream_outbox_worker` (`app/services/outbox_worker.py:491-504`) owning `only_type="arrival.stream"`. |
| `sms-usage-worker` (`:142-163`) | `python -m app.worker sms-usage` | Runs `run_sms_usage_worker` (`app/worker.py:97-99`). |
| `curator-worker` (`:168-195`) | `python -m app.services.knowledge.curator_worker` | Knowledge curation daemon (`CURATOR_WORKER_ENABLED=true`). |
| `postgres` (`:200-219`) | `pgvector/pgvector:pg16` | Primary relational + vector store on internal network `fastapi_bookings_internal`. |
| `redis` (`:224-241`) | `redis:7-alpine` | Ephemeral cache, rate limiter, and `ArrivalEventBroker` Pub/Sub. |
| **Missing: `generic` outbox container** | `python -m app.worker generic` | Defined in `app/worker.py:80,101` (`start_outbox_worker` in `app/services/outbox_worker.py:467-488`), but **no service in `docker-compose.prod.yml` runs it**. Domain `OutboxEvent` rows (e.g., `booking.created`, `booking.cancelled`, `WebhookDelivery`) have no active production consumer in Compose. |

### Test Harness Gap (`tests/conftest.py`)
- `tests/conftest.py:21-24` forces `DATABASE_URL` to a per-process SQLite file (`application.db`), and `tests/conftest.py:128-137` builds schema via `Base.metadata.create_all(bind=test_engine)` rather than `alembic upgrade head`.
- SQLite ignores `with_for_update()`, `NOWAIT`, `SKIP LOCKED`, PostgreSQL `Enum` types, and PostgreSQL partial unique indexes (`uq_active_bookings` uses `postgresql_where=text("status != 'CANCELLED'::bookingstatus")` in `app/models/booking.py:35`), leaving row-lock ordering and Alembic migration parity unverified by default pytest runs.

## 3. Booking-Writer Comparison Table (9 Writers)

| # | Writer / Entrypoint | `Provider` Lock (`FOR UPDATE`) | `Resource` Lock | State Machine (`is_valid_transition`) | `BookingSlotAllocation` | `OutboxEvent` / Side Effects |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| 1 | `app/api/routers/bookings.py` (`create_booking` `:195`, `update_booking` `:460`, `update_booking_admin_status` `:634`, `confirm_booking` `:764`, `start_booking` `:814`, `cancel_booking` `:845`, `complete_booking` `:896`, `noshow_booking` `:928`, `reschedule_booking` `:967`) | Yes on `create_booking` (`:248`), `update_booking` (`:519-520`, sorted), `update_booking_admin_status` (`:660`). **Missing** on `confirm`, `start`, `cancel`, `complete`, `noshow`, `reschedule`. | **No** (`resource_service.py:108-158` has no `with_for_update`). | Checked in `update`, `confirm`, `start`, `cancel`, `complete`, `noshow`. **Bypassed** in `update_booking_admin_status` (`:665-666`) and custom check in `reschedule_booking` (`:982`). | Created on create; rescheduled on update/reschedule; released on cancel/admin-status cancel/no-show. **Not released** on `complete_booking` (`:896-924`) or `noshow_booking` (`:928-963`). | `OutboxEvent` on create, confirm, start, cancel, complete, noshow, reschedule. **Missing** `OutboxEvent` on `update_booking` and `update_booking_admin_status`. `enqueue_booking_confirmation_sms` called post-commit (`:613`, `:797`). |
| 2 | `app/api/routers/public_bookings.py` (`create_public_booking` `:38`) | Yes (`:115`). | **No** (`scheduling_service.allocate_resources` `:247`). | Sets `BookingStatus.PENDING` (`:230`). | Yes (`:241-243`). | `OutboxEvent("booking.created")` (`:259`), `recalculate_provider_itinerary` (`:263`), `calendar_refresh` SSE, Google Calendar background sync. |
| 3 | `app/api/routers/booking_forms.py` (`create_widget_booking` `:511`) | Yes (`:550`). | **No** (`:585`). | Sets `BookingStatus.PENDING` (`:575`). | Yes (`:581-583`). | `OutboxEvent("booking.created")` (`:586-596`), `recalculate_provider_itinerary` (`:597`), `calendar_refresh` SSE, Google Calendar background sync. |
| 4 | `app/api/routers/checkout.py` (`checkout_commit` `:540`) | **No** (no `Provider` `with_for_update`). | **No** (`:661`). | Sets `BookingStatus.CONFIRMED` (`:654`). | **Missing** (no `slot_allocation_service.create_allocations_for_booking`). | Creates `Invoice` + `InvoiceLine` (`:664-690`), **missing** `OutboxEvent("booking.created")`, **missing** itinerary recalc & `calendar_refresh`. |
| 5 | `app/api/routers/client_portal.py` (`client_reschedule_booking` `:214`, `client_cancel_booking` `:356`) | Yes (`:239`, `:381`) + `db.refresh(booking, with_for_update=True)` (`:242`, `:384`). | **No** (`:304`, `:399`). | Reschedule checks lowercase status tuple (`:247`); cancel checks `is_valid_transition` (`:388`). | Yes (`:300`, `:398`). | `OutboxEvent("booking.rescheduled")` (`:308`), `OutboxEvent("booking.cancelled")` (`:402`), itinerary recalc, `calendar_refresh`, Google Calendar sync. **Does not** close `SmsArrivalSession` or `AppointmentWorkflowCase`. |
| 6 | `app/api/routers/public_arrival.py` (`post_public_arrival_reschedule` `:501`, `post_public_arrival_cancel` `:659`) | Reschedule delegates to `reschedule_booking_atomically` (`:552`); cancel locks `Provider` (`:693-696`). | **No** (`:707`). | Cancel checks `is_valid_transition` (`:698`). | Cancel releases (`:706`); reschedule delegates (`:552`). | Cancel closes `SmsArrivalSession` (`:715`), emits `OutboxEvent("booking.cancelled")` (`:733`), recalcs itinerary (`:709`), publishes `calendar_refresh`. Reschedule increments `reschedule_count` (`:579`), extends session expiry (`:580`), enqueues confirmation SMS (`:594`). |
| 7 | `app/services/booking/appointment_workflow_service.py` (`reschedule_booking_atomically` `:2671`, `execute_user_case_action` `:2938`, `resolve_workflow_case` `:3527`) | Yes (`:2717`, `:2973`). | **No** (`:2776`, `:2988`). | Reschedule checks `TERMINAL_BOOKING_STATUSES` (`:2709`); cancel checks `is_valid_transition` (`:2980`). | Yes (`:2772`, `:2987`, `:3553`). | Reconciles `SmsArrivalSession` (`:2825`, `:3021`), `AppointmentWorkflowCase` (`:2829`, `:3030`), `OutboxEvent` (`:2798`, `:2994`), itinerary recalc. |
| 8 | `app/services/booking/conversational_booking_service.py` (`confirm_sms_booking_proposal` `:619`) | Yes (locks proposal `:638`, provider `:726`). | **No** (`:895`). | Sets `BookingStatus.CONFIRMED` (`:877`). | Yes (`:887-892`). | `OutboxEvent("booking.created")` (`:906`), itinerary recalc (`:911`), updates `SmsBookingProposal` (`:917-921`), adds `SmsConversationEvent` (`:927`). |
| 9 | `app/services/sms/booking_facade.py` (`create_booking` `:266`, `cancel_booking` `:354`, `amend_booking` `:395`) | **No** (no `with_for_update` anywhere). | **No** (`:334`, `:377`, `:434`). | **No** (assigns raw strings `"confirmed"`/`:326`, `"cancelled"`/`:373`). | **Missing** (never creates, reschedules, or releases `BookingSlotAllocation`). | `OutboxEvent` (`:349`, `:390`, `:440+`), **missing** itinerary recalc, **missing** conflict check on `create_booking`/`amend_booking`. |

## 4. SMS, Arrival & Outbox Dispatch Call Graph

```text
[Booking Confirmed / Reminder Tick]
  ├─► app/services/sms/booking_notification_service.py
  │     ├─ enqueue_booking_confirmation_sms (:448) -> NotificationLog (dedupe_key) + _ensure_arrival_short_link_for_booking (:522)
  │     │    └─► enqueue_outbound_message_transactional (:556)
  │     └─ process_due_booking_reminders (:600) [called by sms-worker every ~30s]
  │          └─► enqueue_outbound_message_transactional (:755)
  │
[Inbound SMS Webhook]
  └─► app/services/sms/inbound_service.py:process_inbound_webhook (:137)
        ├─► app/services/sms/arrival_service.py:handle_inbound_sms_arrival_tunnel (:2191)
        │     ├─► app/services/sms/arrival_decision.py:classify_arrival_phrase (:23)
        │     ├─► app/services/sms/arrival_decision.py:select_guarded_sms_arrival (:41)
        │     │     └─ try_arrival_decision_guard + NOWAIT locks on SmsConversation/Client/SmsAccount/Settings/Booking (:47-88)
        │     ├─ Ambiguous/missing -> enqueue_outbound_message_transactional (:2235) + _post_assistant_message (:2242)
        │     └─ Matched -> _mark_customer_arrived_for_conversation (:2267, :2273)
        │                    └─► _mark_scoped_customer_arrived (:694) -> resolve_case_on_arrival (:725)
        ├─ Hard-stop if active arrival/workflow (:512-540)
        └─ Fixed autoresponder -> enqueue_outbound_message_transactional (:598) or SmsAiJob (:629+)

[Transactional Outbound Queue]
  └─► app/services/sms/outbound_service.py:enqueue_outbound_message_transactional (:340)
        ├─ Locks SmsConversation (key_share=True on PG :383) + lock_sms_quota (:387)
        ├─ Deduplicates via client_request_id (:390) & customer_turn_ref (:403)
        └─ Inserts SmsMessage + SmsOutboundJob -> dispatched by:
              app/services/sms/outbox_worker.py:process_pending_sms_outbound_jobs (:193)
                └─ SKIP LOCKED claim (:233) + lease token (:241-254) + subticks (:560-643)

[Domain Event & Webhook Outbox]
  ├─► app/services/outbox_service.py:create_outbox_event (:13)
  │     └─ Inserts OutboxEvent (app/models/outbox.py:24) + WebhookDelivery snapshots (:42-53)
  └─► app/services/outbox_worker.py
        ├─ start_arrival_stream_outbox_worker (:491) [owned by arrival-stream-worker container]
        └─ start_outbox_worker (:467) -> process_pending_outbox_events (:523) [UNDEPLOYED in docker-compose.prod.yml]

[Public Arrival Capability Endpoints]
  └─► app/api/routers/public_arrival.py
        ├─ POST /arrive (:236) -> arrival_service.mark_customer_arrived (:639) -> _mark_scoped_customer_arrived (:694)
        ├─ POST /reschedule (:501) -> appointment_workflow_service.reschedule_booking_atomically (:2671)
        └─ POST /cancel (:659) -> Provider lock (:693) + close_arrival_session (:715) + OutboxEvent (:733)
```

## 5. Baseline Test Evidence (SQLite Harness)

### 19-Suite Section 15.1 Baseline Run
- **Result**: `15 failed, 133 passed, 1 skipped in 50.17s` (executed on SQLite via `tests/conftest.py`).
- **Pre-Existing Baseline Test-Drift Root Causes**:
  1. **Public booking auth fixture drift (`12` failures)**: `test_concurrency.py` (8), `test_booking_policies_remediation.py` (3), and `test_multi_location_availability.py` (1) fail because `POST /api/public/bookings` now requires phone verification (`get_phone_verified_booking_client`) and returns `401 Unauthorized` against older unverified fixtures.
  2. **Arrival guest name assertion drift (`1` failure)**: `test_public_arrival_v2.py` (1) expects `'SYNTHETIC Guest A'` where current output returns `'name not recorded'`.
  3. **Outbox & worker CLI drift (`2` failures)**: `test_generic_outbox_safety.py` (2) expects `EVENT_TYPE_UNSUPPORTED` where `ARRIVAL_ALERT_TENANT_CONTEXT_MISSING` is returned, and asserts the legacy `app/worker.py` CLI usage string (`{generic|sms}`), which now includes `arrival-stream|sms-usage`.

### Phase 0 Baseline Reproduction Suite (`tests/test_phase0_baseline_reproductions.py`)
- **Result**: `6 xfailed`, exit code `0`.
- **Covered Remediations**: `R-01` (fragmented booking writers), `R-05` (unlocked `Resource` allocation), `R-06` (missing `bookings.version` and lifecycle timestamps), `R-08` (`booking_facade.py` bypassing locks/state machine/slot allocations), `R-09` (missing `generic` outbox worker in `docker-compose.prod.yml`), and `R-16` (`arrival_decision.py` guard/contract).

